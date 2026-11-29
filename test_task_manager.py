import importlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from werkzeug.test import Client

from api import APIConfig, ShuttleAPI
from api_client import _reservation_error_type
from seat_layout import SEAT_LAYOUT, adjacent_pairs
from task_manager import Task, TaskManager, bus_now

DATE = '2026-10-15'


def order(seat, order_id=None):
    return {'id': order_id or f'new-{seat}', 'seat_number': str(seat),
            'ride_date': DATE, 'origin_time': '08:00', 'order_status': 'created'}


def make_task(target_count=1, require_adjacent=False):
    task = Task('test', 'bus', {'date': DATE, 'origin_time': '08:00'},
                target_count, {}, require_adjacent=require_adjacent)
    task.start_time = bus_now()
    return task


class FakeBusAPI:
    lock = threading.Lock()

    @classmethod
    def reset(cls, behavior=None, barrier=None, seats=range(3, 11), orders=()):
        cls.calls, cls.attempts, cls.cancelled = [], {}, []
        cls.orders, cls.seats = list(orders), list(seats)
        cls.behavior = behavior or (lambda seat, attempt: {'success': True})
        cls.barrier = barrier

    def __init__(self, config):
        pass

    def get_seats(self, bus_id, date):
        return {'seats': [{'id': seat, 'status': 'available'} for seat in self.seats]}

    def reserve_seat(self, bus_id, seat, date):
        with self.lock:
            self.calls.append(seat)
            self.attempts[seat] = self.attempts.get(seat, 0) + 1
            attempt = self.attempts[seat]
        if self.barrier and seat in (3, 4):
            self.barrier.wait(timeout=2)
        result = type(self).behavior(seat, attempt)
        if result.get('success') or result.get('server_success'):
            with self.lock:
                self.orders.append(order(seat))
        return result

    def get_orders(self, status='created', ride_date=''):
        with self.lock:
            return [dict(item) for item in self.orders]

    def cancel_order(self, order_id):
        with self.lock:
            self.cancelled.append(order_id)
            type(self).orders = [item for item in self.orders if item['id'] != order_id]
        return {'success': True}

    def send_notification(self, title, message):
        pass

    def close(self):
        pass


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='busgrab-test-')
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / 'tasks.db')
        self.manager = TaskManager(self.db)
        self.addCleanup(patch.stopall)
        patch('requests.sessions.Session.request', side_effect=AssertionError('Real HTTP forbidden')).start()
        FakeBusAPI.reset()

    def run_auto(self, task):
        self.manager.tasks[task.task_id] = task
        with patch('task_manager.BusAPI', FakeBusAPI), \
                patch.object(self.manager, '_wait_until', return_value=True), \
                patch('task_manager.time.sleep'):
            self.manager._parallel_auto_reserve(task, DATE)

    def test_cleanup_persists_expired_task_and_ended_rule_deletions(self):
        now = datetime.fromisoformat(f'{DATE}T08:00')
        cases = {
            'due': (DATE, '08:00', 'success'),
            'past': ('2026-10-14', '23:59', 'failed'),
            'future': (DATE, '08:01', 'cancelled'),
            'running': (DATE, '07:00', 'running'),
            'confirmation': (DATE, '07:00', 'awaiting_confirmation'),
            'saving': (DATE, '07:00', 'success'),
            'unknown_time': (DATE, '', 'failed'),
        }
        for task_id, (date, time, status) in cases.items():
            task = Task(task_id, 'bus', {'date': date, 'origin_time': time}, 1, {})
            task.status = status
            if task_id == 'saving':
                task.thread = Mock()
                task.thread.is_alive.return_value = True
            self.manager.tasks[task_id] = task
            self.manager.store.save(task)
        rules = [{'schedule_id': status, 'status': status} for status in ('completed', 'stopped', 'active')]
        for rule in rules:
            self.manager.schedules[rule['schedule_id']] = rule
            self.manager.store.save_schedule(rule)
        with patch('task_manager.bus_now', return_value=now):
            self.assertEqual(self.manager.delete_expired_tasks(), (2, 2))
            self.assertEqual(self.manager.delete_expired_tasks(), (0, 0))
        remaining = set(cases) - {'due', 'past'}
        self.assertEqual(set(self.manager.tasks), remaining)
        self.assertEqual({row['task_id'] for row in self.manager.store.load()}, remaining)
        self.assertEqual(list(self.manager.schedules.values()), [rules[-1]])
        self.assertEqual(self.manager.store.load_schedules(), [rules[-1]])

    def test_ordinary_success_stops_delayed_requests(self):
        FakeBusAPI.reset(lambda seat, attempt: {'success': seat == 3, 'error_type': 'SEAT_TAKEN'})
        task = make_task()
        self.run_auto(task)
        self.assertEqual(task.status, 'success')
        self.assertTrue(set(FakeBusAPI.calls).issubset({3, 4}))

    def test_staggered_backup_succeeds_while_first_requests_are_still_pending(self):
        backup_sent = threading.Event()
        def behavior(seat, attempt):
            if seat in (3, 4):
                self.assertTrue(backup_sent.wait(timeout=2))
                return {'success': False, 'error_type': 'SEAT_TAKEN'}
            backup_sent.set()
            return {'success': True}
        FakeBusAPI.reset(behavior)
        task = make_task()
        self.run_auto(task)
        self.assertEqual(task.status, 'success')
        self.assertEqual(task.reserved_seats, ['5'])
        self.assertEqual(set(FakeBusAPI.calls), {3, 4, 5})

    def test_ordinary_task_refreshes_config_before_preloading(self):
        task = make_task()
        task.config = {'notification_methods': []}
        fresh = {'notification_methods': ['wechat_work']}
        self.manager.config_loader = Mock(return_value=fresh)
        self.run_auto(task)
        self.assertEqual(task.config, fresh)
        self.manager.config_loader.assert_called_once_with()

    def test_known_quota_rejection_does_not_block_excess_trimming(self):
        task = make_task()
        task.auto_cancel_excess = True
        task.reservation_error = '业务错误: 学生每天只可以预约四次'
        task.attempted_seats = [3, 4, 5]
        task.reserved_seats = [3, 4]
        FakeBusAPI.reset(orders=[order(3), order(4)])
        self.manager._reconcile_task(task, FakeBusAPI({}), DATE, set(), 1)
        self.assertEqual(task.status, 'success')
        self.assertEqual(FakeBusAPI.cancelled, ['new-4'])
        self.assertFalse(task.uncertain_seats)

    def test_all_inflight_successes_are_recorded(self):
        FakeBusAPI.reset(barrier=threading.Barrier(2))
        task = make_task()
        self.run_auto(task)
        self.assertEqual(set(map(int, task.reserved_seats)), {3, 4})
        self.assertTrue(task.overbooked)
        self.assertEqual(task.status, 'awaiting_confirmation')

    def test_not_open_reuses_candidate(self):
        def behavior(seat, attempt):
            if attempt == 1:
                return {'success': False, 'error_type': 'NOT_OPEN'}
            return {'success': seat == 3, 'error_type': 'SEAT_TAKEN'}
        FakeBusAPI.reset(behavior)
        task = make_task()
        self.run_auto(task)
        self.assertEqual(FakeBusAPI.attempts[3], 2)
        self.assertEqual(task.status, 'success')

    def test_pair_success_sends_only_two_seats(self):
        FakeBusAPI.reset(barrier=threading.Barrier(2))
        task = make_task(2, True)
        self.run_auto(task)
        self.assertEqual(sorted(FakeBusAPI.calls), [3, 4])
        self.assertEqual(task.adjacent_pair, [3, 4])
        self.assertEqual(task.status, 'success')

    def test_pair_ranking_avoids_low_priority_partner(self):
        task = make_task(2, True)
        task.seat_priorities = {'3': 1, '4': 3}
        self.run_auto(task)
        self.assertEqual(sorted(FakeBusAPI.calls), [5, 6])

    def test_both_taken_try_next_pair(self):
        FakeBusAPI.reset(lambda seat, attempt: {'success': seat not in (3, 4), 'error_type': 'SEAT_TAKEN'})
        task = make_task(2, True)
        self.run_auto(task)
        self.assertEqual(sorted(FakeBusAPI.calls), [3, 4, 5, 6])
        self.assertEqual(task.adjacent_pair, [5, 6])

    def test_partial_keeps_single_seat_without_switching_or_cancelling(self):
        FakeBusAPI.reset(lambda seat, attempt: {'success': seat == 3, 'error_type': 'SEAT_TAKEN'})
        task = make_task(2, True)
        task.auto_cancel_excess = True
        self.run_auto(task)
        self.assertEqual(sorted(FakeBusAPI.calls), [3, 4])
        self.assertEqual(task.status, 'partial')
        self.assertEqual(task.reserved_seats, ['3'])
        self.assertEqual(FakeBusAPI.cancelled, [])

    def test_only_not_open_partner_is_retried(self):
        FakeBusAPI.reset(lambda seat, attempt: {
            'success': seat == 3 or attempt > 1, 'error_type': 'NOT_OPEN'})
        task = make_task(2, True)
        self.run_auto(task)
        self.assertEqual(FakeBusAPI.attempts, {3: 1, 4: 2})
        self.assertEqual(task.status, 'success')

    def test_both_not_open_retry_same_pair(self):
        FakeBusAPI.reset(lambda seat, attempt: {'success': attempt > 1, 'error_type': 'NOT_OPEN'})
        task = make_task(2, True)
        self.run_auto(task)
        self.assertEqual(FakeBusAPI.attempts, {3: 2, 4: 2})
        self.assertEqual(task.status, 'success')

    def test_unknown_is_reconciled_without_reposting(self):
        for visible in (False, True):
            with self.subTest(server_order_visible=visible):
                FakeBusAPI.reset(lambda seat, attempt: {
                    'success': seat == 3, 'error_type': 'NETWORK_UNKNOWN',
                    'server_success': visible})
                task = make_task(2, True)
                self.run_auto(task)
                self.assertEqual(FakeBusAPI.attempts, {3: 1, 4: 1})
                self.assertEqual(task.status, 'success' if visible else 'needs_attention')

    def test_success_response_missing_from_orders_requires_attention(self):
        task = make_task(2, True)
        task.attempted_seats = [3, 4]
        task.reserved_seats = [3, 4]
        FakeBusAPI.reset(orders=[order(3)])
        self.manager._reconcile_task(task, FakeBusAPI({}), DATE, set(), 1)
        self.assertEqual(task.status, 'needs_attention')
        self.assertEqual(task.uncertain_seats, [4])

    def test_no_pairs_waits_and_can_be_cancelled_without_scattered_orders(self):
        FakeBusAPI.reset(seats=[3, 5])
        task = make_task(2, True)
        with patch('task_manager.BusAPI', FakeBusAPI), \
                patch.object(self.manager, '_wait_until', return_value=True), \
                patch('task_manager.time.sleep', side_effect=lambda _: setattr(task, 'stop_flag', True)):
            self.manager._parallel_auto_reserve(task, DATE)
        self.assertEqual(FakeBusAPI.calls, [])
        self.assertEqual(task.status, 'cancelled')

    def test_cancel_after_post_still_records_both_results(self):
        task = make_task(2, True)
        def behavior(seat, attempt):
            task.stop_flag = True
            return {'success': True}
        FakeBusAPI.reset(behavior, barrier=threading.Barrier(2))
        self.run_auto(task)
        self.assertEqual(task.status, 'success')
        self.assertEqual(task.adjacent_pair, [3, 4])

    def test_auth_error_stops_pair_attempts(self):
        FakeBusAPI.reset(lambda seat, attempt: {'success': False, 'error_type': 'AUTH_ERROR'})
        task = make_task(2, True)
        self.run_auto(task)
        self.assertEqual(sorted(FakeBusAPI.calls), [3, 4])
        self.assertEqual(task.status, 'failed')

    def test_scattered_orders_are_not_pair_success_or_auto_cancelled(self):
        FakeBusAPI.reset(orders=[order(3), order(5)])
        task = make_task(2, True)
        task.attempted_seats = [3, 5]
        task.auto_cancel_excess = True
        self.manager._reconcile_task(task, FakeBusAPI({}), DATE, set(), 1)
        self.assertEqual(task.status, 'partial')
        self.assertEqual(task.adjacent_pair, [])
        self.assertEqual(FakeBusAPI.cancelled, [])

    def test_excess_keeps_complete_pair_and_never_cancels_old_order(self):
        old = order(5, 'old-5')
        FakeBusAPI.reset(orders=[old, order(3), order(4), order(5)])
        task = make_task(2, True)
        task.attempted_seats = [3, 4, 5]
        task.seat_priorities = {'3': 1, '4': 3, '5': 1}
        task.auto_cancel_excess = True
        self.manager._reconcile_task(task, FakeBusAPI({}), DATE, {'old-5'}, 1)
        self.assertEqual(task.adjacent_pair, [3, 4])
        self.assertEqual(FakeBusAPI.cancelled, ['new-5'])
        self.assertEqual(task.status, 'success')

    def test_no_attempts_cannot_match_other_new_orders(self):
        self.assertFalse(self.manager._matches_task(make_task(), order(3), DATE))

    def test_missing_baseline_prevents_automatic_cancellation(self):
        task = make_task(2, True)
        task.auto_cancel_excess = True
        self.manager._reconcile_task(task, FakeBusAPI({}), DATE, None, 1)
        self.assertEqual(task.status, 'needs_attention')
        self.assertEqual(FakeBusAPI.cancelled, [])

    def test_pair_fields_survive_storage_without_credentials(self):
        task = make_task(2, True)
        task.current_pair = task.adjacent_pair = [3, 4]
        task.config = {'API_TOKEN': 'secret'}
        self.manager.store.save(task)
        record = self.manager.store.load()[0]
        self.assertNotIn('secret', json.dumps(record))
        restored = Task.from_record(record, {})
        self.assertTrue(restored.require_adjacent)
        self.assertEqual(restored.adjacent_pair, [3, 4])

    def test_legacy_waiting_specified_seats_task_is_not_restarted(self):
        task = make_task()
        task.status = 'waiting'
        task.start_time = bus_now() + timedelta(hours=1)
        data = task.to_record()
        data.update(auto_mode=False, seat_ids=[3, 4])
        with sqlite3.connect(self.db) as db:
            db.execute('INSERT INTO tasks VALUES (?, ?)', (task.task_id, json.dumps(data)))
        with patch('task_manager.threading.Thread.start') as start:
            restored = TaskManager(self.db)
        start.assert_not_called()
        self.assertEqual(restored.tasks[task.task_id].status, 'cancelled')

    def test_legacy_auto_waiting_task_is_restored(self):
        task = make_task()
        task.status = 'waiting'
        task.start_time = bus_now() + timedelta(hours=1)
        data = task.to_record()
        data.update(auto_mode=True, seat_ids=[])
        with sqlite3.connect(self.db) as db:
            db.execute('INSERT INTO tasks VALUES (?, ?)', (task.task_id, json.dumps(data)))
        with patch('task_manager.threading.Thread.start') as start:
            restored = TaskManager(self.db)
        start.assert_called_once()
        self.assertEqual(restored.tasks[task.task_id].status, 'waiting')

    def test_running_pair_is_not_replayed_after_restart(self):
        task = make_task(2, True)
        task.status = 'running'
        self.manager.store.save(task)
        with patch('task_manager.threading.Thread.start') as start:
            restored = TaskManager(self.db)
        start.assert_not_called()
        self.assertEqual(restored.tasks[task.task_id].status, 'needs_attention')

    def test_task_deduplication_distinguishes_pair_requirement(self):
        kwargs = dict(bus_id='bus', bus_info={'date': DATE, 'origin_time': '08:00'}, target_count=2, config={})
        with patch('task_manager.threading.Thread.start'):
            first = self.manager.create_task(**kwargs, require_adjacent=True)
            again = self.manager.create_task(**kwargs, require_adjacent=True)
            ordinary = self.manager.create_task(**kwargs)
        self.assertEqual(first, again)
        self.assertNotEqual(first, ordinary)
        with self.assertRaises(ValueError):
            self.manager.create_task('bus', {}, 1, {}, require_adjacent=True)


class ApiBoundaryTests(unittest.TestCase):
    def test_business_errors_are_classified(self):
        self.assertEqual(_reservation_error_type('暂时未开启预约，请稍后再来'), 'NOT_OPEN')
        self.assertEqual(_reservation_error_type('此座位已被预约，请另行选座'), 'SEAT_TAKEN')
        self.assertEqual(_reservation_error_type('学生一个班次只能预约一个座位'), 'ACCOUNT_LIMIT')
        self.assertEqual(_reservation_error_type('学生每天只可以预约两次'), 'DAILY_LIMIT')
        for message in ('Order creation failed: 学生每天只可以预约四次', '每天只能预约4次',
                        '学生每天只可以预约十二次'):
            self.assertEqual(_reservation_error_type(message), 'DAILY_LIMIT')
        self.assertEqual(_reservation_error_type('学生同一班次只能预约2个座位'), 'ACCOUNT_LIMIT')
        self.assertEqual(_reservation_error_type('每天只可以预约，但响应不完整'), 'UNKNOWN')
        self.assertEqual(_reservation_error_type('其他错误'), 'UNKNOWN')

    def test_http_retry_only_allows_get(self):
        api = ShuttleAPI(APIConfig(host='example.com'))
        try:
            self.assertEqual(set(api._session.get_adapter('http://').max_retries.allowed_methods), {'GET'})
        finally:
            api.close()

    def test_layout_excludes_aisle_row_boundary_disabled_and_missing_seats(self):
        self.assertEqual(adjacent_pairs([3, 4, 5, 6, 7]), [(3, 4), (5, 6)])
        self.assertEqual(adjacent_pairs([1, 2, 27, 28, 29, 30, 47, 48, 49, 50, 51]),
                         [(27, 28), (29, 30), (47, 48), (50, 51)])
        self.assertEqual(adjacent_pairs([3, 5, 6]), [(5, 6)])
        self.assertEqual(adjacent_pairs([52, 53]), [])


class WebApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='busgrab-web-test-')
        # 模块导入只创建临时库；不恢复生产任务或读取凭证。
        with patch.dict(os.environ, {'BUSGRAB_DATA_DIR': cls.tmp.name}), \
                patch.object(TaskManager, '_restore_tasks'):
            cls.module = importlib.import_module('app')
        cls.module.app.config['TESTING'] = True

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.client = Client(self.module.app, self.module.app.response_class)
        self.manager = Mock()
        self.manager.create_task.return_value = 'new-task'
        self.addCleanup(patch.stopall)
        patch.object(self.module, 'task_manager', self.manager).start()
        patch.object(self.module, 'load_config', return_value={
            'API_HOST': 'example.com', 'API_TOKEN': 'fake', 'USER_ID': 'fake'}).start()
        patch('requests.sessions.Session.request', side_effect=AssertionError('Real HTTP forbidden')).start()

    def test_bulk_cleanup_endpoint_returns_deleted_count(self):
        self.manager.delete_expired_tasks.return_value = (0, 2)
        result = self.client.delete('/api/tasks/expired').get_json()
        self.assertEqual(result, {'success': True, 'deleted': 0, 'deleted_schedules': 2})
        self.manager.delete_expired_tasks.assert_called_once_with()
        self.manager.delete_task.assert_not_called()
        self.assertIn('清除过期任务', self.client.get('/').get_data(as_text=True))

    def test_reserve_accepts_automatic_pair(self):
        result = self.client.post('/api/reserve', json={
            'bus_id': 'bus', 'target_count': 2, 'require_adjacent': True}).get_json()
        self.assertTrue(result['success'])
        kwargs = self.manager.create_task.call_args.kwargs
        self.assertTrue(kwargs['require_adjacent'])
        self.assertNotIn('seat_ids', kwargs)
        self.assertNotIn('auto_mode', kwargs)

    def test_invalid_inputs_and_removed_mode_cannot_create_tasks(self):
        for extra in ({'auto_mode': False}, {'seat_ids': [3, 4]}, {'require_adjacent': 'true'},
                      {'require_adjacent': True, 'target_count': 1}, {'target_count': 1.5},
                      {'target_count': True}, {'target_count': 11}, {'seat_priorities': {'3': 'high'}}):
            with self.subTest(extra=extra):
                result = self.client.post('/api/reserve', json={'bus_id': 'bus', **extra}).get_json()
                self.assertFalse(result['success'])
        self.assertFalse(self.client.post('/api/reserve', json=[]).get_json()['success'])
        self.manager.create_task.assert_not_called()

    def test_seat_api_lists_pairs_using_shared_layout(self):
        FakeBusAPI.reset(seats=[3, 4, 5])
        fake = FakeBusAPI({})
        with patch.object(self.module, 'BusAPI') as api:
            api.return_value.__enter__.return_value = fake
            result = self.client.get(f'/api/seats/bus?date={DATE}').get_json()
        self.assertEqual(result['data']['adjacent_pairs'], [[3, 4]])

    def test_config_round_trip_includes_saved_values_without_caching(self):
        config = dict(API_HOST='example.com', API_TOKEN='a' * 32, API_TIME='1234567890123', USER_ID='test-user',
                      notification_methods=['email', 'wechat_work'],
                      email_config={'sender_password': 'test-password', 'smtp_server': 'smtp.example.com'},
                      wechat_config={'webhook_url': 'https://example.com/?key=test-webhook'})
        with tempfile.TemporaryDirectory() as tmp:
            config_file = Path(tmp) / 'config.json'
            config_file.write_text(json.dumps(config))
            with patch.object(self.module, 'CONFIG_FILE', str(config_file)), \
                    patch.object(self.module, 'load_config', side_effect=lambda: json.loads(config_file.read_text())):
                posted = json.loads(json.dumps(config))
                posted.update(API_TOKEN='', API_TIME='', USER_ID='', notification_methods=[])
                posted['email_config']['sender_password'] = ''
                posted['wechat_config']['webhook_url'] = ''
                self.assertTrue(self.client.post('/api/config', json=posted).get_json()['success'])
                response = self.client.get('/api/config')
                saved = response.get_json()['data']
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        for field in ('API_TOKEN', 'API_TIME', 'USER_ID'):
            self.assertEqual(saved[field], config[field])
        for section in ('email_config', 'wechat_config'):
            for key, value in config[section].items():
                self.assertEqual(saved[section][key], value)
        self.assertEqual(saved['notification_methods'], [])
        redacted = self.module.public_config(config)
        self.assertFalse(redacted['API_TOKEN'])
        self.assertFalse(redacted['wechat_config']['webhook_url'])
        self.assertEqual(config['API_TOKEN'], 'a' * 32)

    def test_page_uses_shared_layout_and_has_no_selection_controls(self):
        page = self.client.get('/').get_data(as_text=True)
        import re
        layout = re.search(r'<script id="seatLayout" type="application/json">(.*?)</script>', page).group(1)
        self.assertEqual(json.loads(layout), SEAT_LAYOUT)
        self.assertIn('id="requireAdjacent"', page)
        self.assertIn('/static/favicon.svg', page)
        with self.client.get('/static/favicon.svg') as icon:
            self.assertEqual(icon.status_code, 200)
        self.assertNotIn('id="autoMode"', page)
        self.assertNotIn('id="selectedSeats"', page)


if __name__ == '__main__':
    unittest.main()
