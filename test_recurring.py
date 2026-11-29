"""重复预约的离线验证：伪时钟、伪接口、临时 SQLite，禁止外部请求。"""
import importlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from werkzeug.test import Client

from api import APIConfig, ShuttleAPI, UserToken
from api.shuttle import BusinessError
from task_manager import Task, TaskManager, bus_now, next_ride

NOW = datetime(2026, 10, 15, 12)
INFO = dict(origin_address='中关村校区', end_address='良乡校区', origin_time='08:00', type=0)


class RecurringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='busgrab-recurring-test-')
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(patch.stopall)
        patch('requests.sessions.Session.request', side_effect=AssertionError('Real HTTP forbidden')).start()
        patch('task_manager.bus_now', return_value=NOW).start()
        self.start_patch = patch('task_manager.threading.Thread.start')
        self.start = self.start_patch.start()
        self.db = str(Path(self.tmp.name) / 'tasks.db')
        self.loader = Mock(return_value={'API_TOKEN': 'fresh-test-token'})
        self.manager = TaskManager(self.db, self.loader)

    def create(self, **overrides):
        data = dict(bus_info=INFO, weekdays=[0, 4], start_date='2026-10-15', end_date='2026-10-30',
                    target_count=2, require_adjacent=True, seat_priorities={'3': 1})
        data.update(overrides)
        return self.manager.create_schedule(**data)

    def tick(self, time):
        self.manager._schedule_tick(datetime.fromisoformat(time))

    def child(self):
        return next(iter(self.manager.tasks.values()))

    def query(self, side_effect):
        api = Mock()
        api.__enter__ = Mock(return_value=api)
        api.__exit__ = Mock(return_value=False)
        api.search_buses.side_effect = side_effect
        return api

    def test_future_schedule_saves_without_query_or_child(self):
        with patch('task_manager.BusAPI') as api:
            sid = self.create()
            self.tick('2026-10-15T12:00')
        api.assert_not_called()
        self.assertEqual(self.manager.tasks, {})
        rule = self.manager.schedules[sid]
        self.assertEqual(rule['next_date'], '2026-10-16')
        self.assertNotIn('API_TOKEN', json.dumps(self.manager.store.load_schedules()))
        restored = TaskManager(self.db, self.loader)
        self.assertEqual(restored.get_schedules()[0], rule)

    def test_weekly_date_selection_and_inclusive_end(self):
        rule = dict(start_date='2026-10-15', end_date='2026-10-30', weekdays=[0, 4])
        self.assertEqual(next_ride(rule, NOW.date()), '2026-10-16')
        self.assertEqual(next_ride(rule, datetime(2026,10,30).date()), '2026-10-30')
        self.assertIsNone(next_ride(rule, datetime(2026,10,31).date()))

    def test_deduplicated_rule_starts_one_scheduler(self):
        self.assertEqual(self.create(), self.create())
        self.assertEqual(len(self.manager.schedules), 1)
        self.start.assert_called_once()

    def test_single_occurrence_and_restart_do_not_duplicate(self):
        sid = self.create()
        self.tick('2026-10-16T06:54:59')
        self.assertFalse(self.manager.tasks)
        self.tick('2026-10-16T06:55:00')
        child = self.child()
        self.assertEqual(child.bus_id, '')
        self.assertEqual(child.schedule_id, sid)
        self.assertEqual(child.start_time, datetime(2026,10,16,7))
        self.assertTrue(child.require_adjacent)
        self.assertEqual(child.seat_priorities, {'3':1})
        self.tick('2026-10-16T07:00:00')
        restored = TaskManager(self.db, self.loader)
        restored._schedule_tick(datetime(2026,10,16,7))
        self.assertEqual(list(restored.tasks), [child.task_id])
        self.assertEqual(restored.schedules[sid]['next_date'], '2026-10-19')

    def test_cross_midnight_materializes_on_previous_day(self):
        sid = self.create(bus_info=dict(INFO,origin_time='00:30'))
        self.tick('2026-10-15T23:25:00')
        self.assertEqual(self.child().bus_info['date'], '2026-10-16')
        self.assertEqual(self.child().start_time, datetime(2026,10,15,23,30))

    def test_offline_missed_date_is_skipped_before_future_date(self):
        sid=self.create()
        self.tick('2026-10-19T08:00:00')
        self.assertFalse(self.manager.tasks)
        self.assertEqual(self.manager.schedules[sid]['next_date'], '2026-10-23')

    def test_end_date_is_last_child_and_never_runs_after_end(self):
        sid=self.create(end_date='2026-10-16')
        self.tick('2026-10-16T06:55:00')
        self.assertEqual(self.manager.schedules[sid]['status'],'completed')
        self.tick('2026-10-23T06:55:00')
        self.assertEqual(len(self.manager.tasks),1)

    def test_expired_rule_finishes_without_task(self):
        sid=self.create(end_date='2026-10-16')
        self.tick('2026-10-17T12:00')
        self.assertEqual(self.manager.schedules[sid]['status'],'completed')
        self.assertFalse(self.manager.tasks)

    def test_stop_cancels_waiting_child_and_survives_restart(self):
        sid=self.create()
        self.tick('2026-10-16T06:55')
        self.manager.stop_schedule(sid)
        self.assertTrue(self.child().stop_flag)
        self.assertEqual(self.manager.delete_expired_tasks(), (0, 0))
        restored=TaskManager(self.db,self.loader)
        task=next(iter(restored.tasks.values()))
        self.assertTrue(task.stop_flag)
        restored._run_task(task)
        self.assertEqual(task.status,'cancelled')
        with patch.object(task.thread, 'is_alive', return_value=True):
            self.assertEqual(restored.delete_expired_tasks(), (0, 0))
        self.assertEqual(restored.delete_expired_tasks(), (0, 1))
        self.assertEqual(self.manager.store.load_schedules(), [])
        self.tick('2026-10-19T06:55')
        self.assertEqual(len(self.manager.tasks),1)

    def test_inflight_request_not_replayed_even_with_resolving_status(self):
        self.create()
        self.tick('2026-10-16T06:55')
        child=self.child()
        child.attempted_seats=[3]
        self.manager.store.save(child)
        restored=TaskManager(self.db,self.loader)
        self.assertEqual(restored.tasks[child.task_id].status,'needs_attention')

    def test_atomic_child_and_rule_rollback_on_duplicate_id(self):
        sid=self.create()
        self.tick('2026-10-16T06:55')
        before=self.manager.store.load_schedules()
        changed=dict(self.manager.schedules[sid], message='should rollback')
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.manager.store.save_schedule(changed,self.child())
        self.assertEqual(self.manager.store.load_schedules(),before)

    def test_existing_manual_occurrence_is_not_bought_again(self):
        self.create()
        task=Task('manual','old-id',dict(INFO,date='2026-10-16'),2,{ },require_adjacent=True)
        task.status='success'
        self.manager.tasks[task.task_id]=task
        self.tick('2026-10-16T06:55')
        self.assertEqual(list(self.manager.tasks),['manual'])

    def test_resolve_requeries_date_and_uses_fresh_id_and_credentials(self):
        self.create()
        self.tick('2026-10-16T06:55')
        child=self.child()
        api=self.query([[],[dict(INFO,id='new-date-specific-id')]])
        with patch('task_manager.BusAPI',return_value=api) as factory, patch('task_manager.time.sleep'):
            self.assertTrue(self.manager._resolve_bus(child))
        self.assertEqual(child.bus_id,'new-date-specific-id')
        self.assertEqual(api.search_buses.call_count,2)
        api.search_buses.assert_called_with('中关村校区','良乡校区','2026-10-16')
        self.assertEqual(factory.call_args.args[0],self.loader.return_value)

    def test_empty_query_eventually_expires_without_reservation(self):
        self.create()
        self.tick('2026-10-16T06:55')
        api=self.query([[]])
        with patch('task_manager.BusAPI',return_value=api), patch('task_manager.time.sleep'), \
                patch('task_manager.bus_now',side_effect=[datetime(2026,10,16,7),datetime(2026,10,16,8)]):
            self.manager._run_task(self.child())
        api.reserve_seat.assert_not_called()
        api.send_notification.assert_called_once()
        self.assertEqual(self.child().status,'failed')

    def test_query_failure_retries_read_only(self):
        self.create();self.tick('2026-10-16T06:55')
        api=self.query([RuntimeError('offline'),[dict(INFO,id='new-id')]])
        with patch('task_manager.BusAPI',return_value=api),patch('task_manager.time.sleep'):
            self.assertTrue(self.manager._resolve_bus(self.child()))
        self.assertEqual(api.search_buses.call_count,2)
        api.reserve_seat.assert_not_called()

    def test_ambiguous_run_and_wrong_route_never_reserve(self):
        self.create(bus_info={k:v for k,v in INFO.items() if k!='type'})
        self.tick('2026-10-16T06:55')
        api=self.query([[dict(INFO,id='a'),dict(INFO,id='b')]])
        with patch('task_manager.BusAPI',return_value=api):
            self.manager._run_task(self.child())
        self.assertEqual(self.child().status,'failed')
        api.reserve_seat.assert_not_called()

    def test_wrong_time_is_not_used_and_stop_is_respected(self):
        sid=self.create();self.tick('2026-10-16T06:55')
        api=self.query([[dict(INFO,id='a',origin_time='08:10')]])
        def stop(_): self.child().stop_flag=True
        with patch('task_manager.BusAPI',return_value=api),patch('task_manager.time.sleep',side_effect=stop):
            self.assertFalse(self.manager._resolve_bus(self.child()))
        self.assertEqual(self.child().bus_id,'')
        self.assertEqual(self.child().status,'cancelled')

    def test_running_marker_saved_before_request_and_expired_worker_skips(self):
        self.create();self.tick('2026-10-16T06:55')
        task=self.child()
        task.status='running'
        self.manager._persist(task)
        def reserve(*args):
            self.assertEqual(self.manager.store.load()[0]['status'],'running')
            return {'success':True}
        api=Mock();api.reserve_seat.side_effect=reserve
        with patch('task_manager.BusAPI',return_value=api):
            self.manager._reserve_race_worker(task,3,'2026-10-16',0, __import__('threading').Event())
        api.reserve_seat.assert_called_once()
        with patch('task_manager.bus_now',return_value=datetime(2026,10,16,8)):
            result=self.manager._reserve_race_worker(task,4,'2026-10-16',0,__import__('threading').Event())
        self.assertEqual(result[0],'skipped')
        api.reserve_seat.assert_called_once()

    def test_invalid_rules_rejected(self):
        for extra in ({'weekdays':[]},{'weekdays':[True]},{'weekdays':[7]}, {'weekdays':'1'},
                      {'end_date':'2026-10-14'}, {'start_date':'2026-11-01'}, {'target_count':True},
                      {'require_adjacent':'yes'}, {'target_count':1}, {'auto_cancel_excess':'false'},
                      {'bus_info':dict(INFO,origin_time='8:00')}, {'bus_info':dict(INFO,type=2)}, {'bus_info':dict(INFO,type=1)},
                      {'bus_info':dict(INFO,origin_address='')}, {'bus_info':dict(INFO,origin_time='25:00')}):
            with self.subTest(extra=extra),self.assertRaises((ValueError,TypeError)):
                self.create(**extra)
        self.assertFalse(self.manager.schedules)

    def test_resolved_occurrence_runs_existing_pair_pipeline(self):
        self.create(); self.tick('2026-10-16T06:55')
        api=self.query([[dict(INFO,id='date-specific-bus')]])
        orders=[]
        api.get_orders.side_effect=lambda *args: list(orders)
        api.get_seats.return_value={'seats':[{'id':3,'status':'available'},{'id':4,'status':'available'}]}
        def reserve(bus_id, seat, day):
            self.assertEqual(bus_id,'date-specific-bus')
            self.assertEqual(day,'2026-10-16')
            self.assertEqual(self.manager.store.load()[0]['status'],'running')
            orders.append(dict(id=str(seat),seat_number=str(seat),ride_date=day,origin_time='08:00',order_status='created'))
            return {'success':True}
        api.reserve_seat.side_effect=reserve
        self.start_patch.stop()  # 此检查需要真实线程池，调度线程仍保持未启动。
        with patch('task_manager.BusAPI',return_value=api),patch.object(self.manager,'_wait_until',return_value=True):
            self.manager._run_task(self.child())
        self.assertEqual(self.child().status,'success')
        self.assertEqual(self.child().adjacent_pair,[3,4])

    def test_stop_rule_survives_crash_before_child_flag_is_written(self):
        sid=self.create();self.tick('2026-10-16T06:55')
        rule=dict(self.manager.schedules[sid],status='stopped')
        self.manager.store.save_schedule(rule)
        restored=TaskManager(self.db,self.loader)
        child=next(iter(restored.tasks.values()))
        self.assertTrue(child.stop_flag)
        with patch('task_manager.BusAPI') as api:
            restored._run_task(child)
        api.assert_not_called()
        self.assertEqual(child.status,'cancelled')

    def test_manual_creation_reuses_active_recurring_occurrence(self):
        self.create();self.tick('2026-10-16T06:55')
        task_id=self.manager.create_task('new-id',dict(INFO,date='2026-10-16'),2,{},require_adjacent=True)
        self.assertEqual(task_id,self.child().task_id)
        self.assertEqual(len(self.manager.tasks),1)

    def test_future_waiting_with_attempted_seats_is_not_resumed(self):
        self.create();self.tick('2026-10-16T06:55')
        child=self.child();child.status='waiting';child.attempted_seats=[3]
        self.manager.store.save(child)
        restored=TaskManager(self.db,self.loader)
        self.assertEqual(restored.tasks[child.task_id].status,'needs_attention')

    def test_tasks_sorted_newest_first(self):
        a=Task('old','bus',INFO,1,{ });b=Task('new','bus',INFO,1,{ })
        a.created_at=NOW;b.created_at=NOW+timedelta(seconds=1)
        self.manager.tasks={'old':a,'new':b}
        self.assertEqual([t['task_id'] for t in self.manager.get_all_tasks()],['new','old'])


class PaginationTests(unittest.TestCase):
    def test_second_page_late_runs_returned(self):
        api=ShuttleAPI(APIConfig(host='example.com'))
        self.addCleanup(api.close)
        first=[{'id':str(i)} for i in range(20)]
        with patch.object(api,'_make_request',side_effect=[json.dumps({'data':first}),json.dumps({'data':[{'id':'late'}]})]) as request:
            rows=api.get_shuttle_list('2026-10-16','a->b','fake-user',UserToken('a'*32,'1234567890123'))
        self.assertEqual(len(rows),21)
        self.assertEqual(rows[-1]['id'],'late')
        self.assertIn('page=2',request.call_args.args[1])

    def test_repeated_page_fails_instead_of_infinite_loop_or_partial_result(self):
        api=ShuttleAPI(APIConfig(host='example.com'));self.addCleanup(api.close)
        body=json.dumps({'data':[{'id':str(i)} for i in range(20)]})
        with patch.object(api,'_make_request',return_value=body) as request, self.assertRaises(BusinessError):
            api.get_shuttle_list('2026-10-16','a->b','fake-user',UserToken('a'*32,'1234567890123'))
        self.assertEqual(request.call_count,2)


class ScheduleApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory(prefix='busgrab-recurring-web-')
        with patch.dict(os.environ,{'BUSGRAB_DATA_DIR':cls.tmp.name}),patch.object(TaskManager,'_restore_tasks'):
            cls.module=importlib.import_module('app')
        cls.module.app.config['TESTING']=True

    @classmethod
    def tearDownClass(cls): cls.tmp.cleanup()

    def setUp(self):
        self.addCleanup(patch.stopall)
        self.client=Client(self.module.app,self.module.app.response_class)
        self.manager=Mock();self.manager.create_schedule.return_value='rule-id'
        patch.object(self.module,'task_manager',self.manager).start()
        patch.object(self.module,'load_config',return_value={'API_HOST':'example.com','API_TOKEN':'fake','USER_ID':'fake'}).start()
        patch('requests.sessions.Session.request',side_effect=AssertionError('Real HTTP forbidden')).start()

    def test_create_requires_no_bus_id_and_passes_rule(self):
        data=dict(bus_info=INFO,weekdays=[0,4],start_date='2026-10-16',end_date='2026-12-31',target_count=2,require_adjacent=True)
        result=self.client.post('/api/schedules',json=data).get_json()
        self.assertEqual(result,{'success':True,'schedule_id':'rule-id'})
        self.assertEqual(self.manager.create_schedule.call_args.kwargs['weekdays'],[0,4])
        self.manager.create_task.assert_not_called()

    def test_same_priority_and_count_boundary_applies_to_schedules(self):
        for extra in ({'target_count':True},{'target_count':11},{'seat_priorities':{'1':1}},{'seat_ids':[3]},{'auto_cancel_excess':'false'}):
            result=self.client.post('/api/schedules',json=dict(bus_info=INFO,**extra)).get_json()
            self.assertFalse(result['success'])
        self.manager.create_schedule.assert_not_called()

    def test_list_stop_and_invalid_rule_errors(self):
        self.manager.get_schedules.return_value=[]
        self.assertEqual(self.client.get('/api/schedules').get_json()['data'],[])
        self.assertTrue(self.client.post('/api/schedules/rule-id/stop').get_json()['success'])
        self.manager.stop_schedule.assert_called_once_with('rule-id')
        self.manager.create_schedule.side_effect=ValueError('invalid rule')
        self.assertFalse(self.client.post('/api/schedules',json={'bus_info':INFO}).get_json()['success'])


if __name__=='__main__': unittest.main()
