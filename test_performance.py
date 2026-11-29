import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import requests

from api import APIConfig, ShuttleAPI
from api.shuttle import HttpMethod, NetworkError, BusinessError
from api_client import BusAPI
from task_manager import Task, TaskManager
from telemetry import current_task, timed
from test_task_manager import FakeBusAPI, DATE, make_task, order


class PerformanceTests(unittest.TestCase):
    def test_business_rejection_reason_is_recorded_with_secrets_removed(self):
        task = make_task()
        config = dict(API_HOST='example.com', API_TOKEN='a' * 32, API_TIME='1234567890123', USER_ID='fake-user')
        with BusAPI(config) as api, timed(task, 'reserve'), \
                patch.object(api.api, 'create_order', side_effect=BusinessError(
                    'rejected fake-user ' + config['API_TOKEN'] + ' ' + config['API_TIME'] +
                    ' https://example.com/private?userid=fake-user')):
            result = api.reserve_seat('bus', 3, DATE)
        self.assertFalse(result['success'])
        event = next(e for e in task.timings['events'] if e['stage'] == 'business_error')
        self.assertIn('rejected', event['message'])
        for secret in (*config.values(), 'https://'):
            self.assertNotIn(secret, str(task.timings))

    def test_timings_bounded_aggregated_and_round_trip(self):
        task = make_task()
        for _ in range(300):
            task.record_timing('reserve', 2)
        self.assertEqual(len(task.timings['events']), 256)
        self.assertEqual(task.timings['summary']['reserve']['count'], 300)
        self.assertEqual(task.timings['summary']['reserve']['total_ms'], 600)
        restored = Task.from_record(task.to_record(), {})
        self.assertEqual(restored.timings, task.timings)
        snapshot = task.timing_snapshot()
        snapshot['events'].clear()
        self.assertEqual(len(task.timings['events']), 256)

    def test_trace_context_resets_after_exception(self):
        task = make_task()
        with self.assertRaises(ValueError):
            with timed(task, 'failure'):
                self.assertIs(current_task.get(), task)
                raise ValueError('test')
        self.assertIsNone(current_task.get())
        self.assertEqual(task.timings['summary']['failure']['count'], 1)

    def test_http_failure_timed_without_url_credentials_or_body(self):
        task = make_task()
        api = ShuttleAPI(APIConfig(host='example.com'))
        self.addCleanup(api.close)
        with patch.object(api._session, 'post', side_effect=requests.Timeout('private-error')), \
                self.assertRaises(NetworkError), timed(task, 'reserve'):
            api._make_request(HttpMethod.POST, 'http://example.com/vehicle/create-order?userid=secret',
                              {'apitoken': 'secret-token'}, 'userid=secret')
        event = next(e for e in task.timings['events'] if e['stage'] == 'http.create-order')
        self.assertIsNone(event['status'])
        self.assertNotIn('secret', str(task.timings))
        self.assertNotIn('private-error', str(task.timings))

    def test_server_clock_ignores_bad_or_slow_date(self):
        task = make_task()
        for header, latency in [('nonsense', 20), ('Fri, 16 Oct 2026 12:00:00 GMT', 3000),
                                ('Fri, 16 Oct 2026 12:00:00 GMT', -14000), (None, 20)]:
            task.observe_server_clock(header, latency)
            self.assertIsNone(task.server_clock)

    def test_server_clock_survives_repeated_wall_clock_jumps(self):
        task = make_task()
        base = datetime(2026, 10, 16, 20)
        with patch('task_manager.time.monotonic', return_value=100):
            task.observe_server_clock('Fri, 16 Oct 2026 12:00:00 GMT', 100)
            with patch('task_manager.bus_now', return_value=base + timedelta(seconds=14)):
                self.assertEqual(task.clock_now(), base + timedelta(seconds=.55))
            with patch('task_manager.bus_now', return_value=base - timedelta(seconds=14)), \
                    patch('task_manager.time.monotonic', return_value=101):
                self.assertEqual(task.clock_now(), base + timedelta(seconds=1.55))
        self.assertTrue(task.use_server_clock)
        self.assertEqual(task.timings['summary']['clock_calibration']['count'], 1)

    def test_healthy_local_clock_keeps_subsecond_precision(self):
        task = make_task()
        local = datetime(2026, 10, 16, 20, 0, 0, 123456)
        with patch('task_manager.time.monotonic', return_value=100):
            task.observe_server_clock('Fri, 16 Oct 2026 12:00:00 GMT', 100)
            with patch('task_manager.bus_now', return_value=local):
                self.assertEqual(task.clock_now(), local)
        self.assertFalse(task.use_server_clock)

    def test_retries_reuse_clients_and_running_marker_precedes_post(self):
        task = make_task(2, True)
        FakeBusAPI.reset(lambda seat, attempt: {'success': attempt > 2, 'error_type': 'NOT_OPEN'})
        clients = []

        class API(FakeBusAPI):
            def __init__(self, config):
                clients.append(self)

            def reserve_seat(self, *args):
                self_test.assertEqual(manager.store.load()[0]['status'], 'running')
                return super().reserve_seat(*args)

        self_test = self
        with tempfile.TemporaryDirectory() as tmp:
            manager = TaskManager(str(Path(tmp) / 'tasks.db'))
            with patch('task_manager.BusAPI', API), patch.object(manager, '_wait_until', return_value=True), \
                    patch('task_manager.time.sleep'), \
                    patch('requests.sessions.Session.request', side_effect=AssertionError('Real HTTP forbidden')):
                manager._parallel_auto_reserve(task, DATE)
        self.assertEqual(task.status, 'success')
        self.assertEqual(API.attempts, {3: 3, 4: 3})
        self.assertEqual(len(clients), 2)

    def test_ordinary_unknown_stops_new_waves_and_reconciles(self):
        task = make_task()
        FakeBusAPI.reset(lambda seat, attempt: {'success': False, 'error_type': 'NETWORK_UNKNOWN'})
        with tempfile.TemporaryDirectory() as tmp:
            manager = TaskManager(str(Path(tmp) / 'tasks.db'))
            with patch('task_manager.BusAPI', FakeBusAPI), patch.object(manager, '_wait_until', return_value=True), \
                    patch('requests.sessions.Session.request', side_effect=AssertionError('Real HTTP forbidden')):
                manager._parallel_auto_reserve(task, DATE)
        self.assertEqual(task.status, 'needs_attention')
        self.assertTrue(set(FakeBusAPI.calls).issubset({3, 4}))
        self.assertTrue(all(n == 1 for n in FakeBusAPI.attempts.values()))

    def test_account_limit_stops_pair_without_unknown_or_switching(self):
        task = make_task(2, True)
        FakeBusAPI.reset(lambda seat, attempt: {'success': False, 'error_type': 'ACCOUNT_LIMIT'})
        with tempfile.TemporaryDirectory() as tmp:
            manager = TaskManager(str(Path(tmp) / 'tasks.db'))
            with patch('task_manager.BusAPI', FakeBusAPI), patch.object(manager, '_wait_until', return_value=True):
                manager._parallel_auto_reserve(task, DATE)
        self.assertEqual(task.status, 'failed')
        self.assertFalse(task.uncertain_seats)
        self.assertTrue(set(FakeBusAPI.calls).issubset({3, 4}))
        self.assertIn('学生一个班次只能预约一个座位', task.message)
        self.assertEqual(Task.from_record(task.to_record(), {}).reservation_error, task.reservation_error)

    def test_account_limit_keeps_confirmed_single_without_retrying_pair(self):
        task = make_task(2, True)
        FakeBusAPI.reset(lambda seat, attempt: {'success': seat == 3, 'error_type': 'ACCOUNT_LIMIT' if seat != 3 else None},
                         barrier=threading.Barrier(2))
        with tempfile.TemporaryDirectory() as tmp:
            manager = TaskManager(str(Path(tmp) / 'tasks.db'))
            with patch('task_manager.BusAPI', FakeBusAPI), patch.object(manager, '_wait_until', return_value=True):
                manager._parallel_auto_reserve(task, DATE)
        self.assertEqual(task.status, 'partial')
        self.assertEqual(task.reserved_seats, ['3'])
        self.assertFalse(task.uncertain_seats)
        self.assertEqual(FakeBusAPI.attempts, {3: 1, 4: 1})

    def test_account_limit_stops_ordinary_multiple_ticket_goal(self):
        task = make_task(2)
        FakeBusAPI.reset(lambda seat, attempt: {'success': False, 'error_type': 'ACCOUNT_LIMIT'})
        with tempfile.TemporaryDirectory() as tmp:
            manager = TaskManager(str(Path(tmp) / 'tasks.db'))
            with patch('task_manager.BusAPI', FakeBusAPI), patch.object(manager, '_wait_until', return_value=True):
                manager._parallel_auto_reserve(task, DATE)
        self.assertEqual(task.status, 'failed')
        self.assertFalse(task.uncertain_seats)
        self.assertTrue(set(FakeBusAPI.calls).issubset({3, 4}))

    def test_daily_limit_stops_without_marking_unknown_or_more_waves(self):
        task = make_task()
        FakeBusAPI.reset(lambda seat, attempt: {'success': False, 'error_type': 'DAILY_LIMIT',
                                                'error': '业务错误: 学生每天只可以预约四次'})
        with tempfile.TemporaryDirectory() as tmp:
            manager = TaskManager(str(Path(tmp) / 'tasks.db'))
            with patch('task_manager.BusAPI', FakeBusAPI), patch.object(manager, '_wait_until', return_value=True):
                manager._parallel_auto_reserve(task, DATE)
        self.assertEqual(task.status, 'failed')
        self.assertFalse(task.uncertain_seats)
        self.assertTrue(set(FakeBusAPI.calls).issubset({3, 4}))
        self.assertIn('学生每天只可以预约四次', task.message)
        self.assertEqual(Task.from_record(task.to_record(), {}).reservation_error, task.reservation_error)

    def test_paid_success_is_reconciled_and_never_requests_payment(self):
        task = make_task()
        task.attempted_seats = task.reserved_seats = [3]
        FakeBusAPI.reset(orders=[dict(order(3), order_status='paid')])
        with tempfile.TemporaryDirectory() as tmp:
            manager = TaskManager(str(Path(tmp) / 'tasks.db'))
            manager._reconcile_task(task, FakeBusAPI({}), DATE, set(), 1)
        self.assertEqual(task.status, 'success')
        self.assertFalse(task.uncertain_seats)
        self.assertIn('已支付', task.message)
        self.assertNotIn('请尽快支付', task.message)

    def test_paid_excess_is_never_cancelled_even_with_auto_cancel(self):
        task = make_task()
        task.auto_cancel_excess = True
        task.attempted_seats = task.reserved_seats = [3, 4]
        FakeBusAPI.reset(orders=[dict(order(n), order_status='paid') for n in (3, 4)])
        with tempfile.TemporaryDirectory() as tmp:
            manager = TaskManager(str(Path(tmp) / 'tasks.db'))
            manager._reconcile_task(task, FakeBusAPI({}), DATE, set(), 1)
            self.assertEqual(task.status, 'needs_attention')
            manager._trim_excess(task, FakeBusAPI({}))
        self.assertEqual(FakeBusAPI.cancelled, [])

    def test_payment_between_snapshot_and_trim_prevents_cancel(self):
        task = make_task()
        task.excess_orders = [order(4)]
        FakeBusAPI.reset(orders=[dict(order(4), order_status='paid')])
        with tempfile.TemporaryDirectory() as tmp:
            manager = TaskManager(str(Path(tmp) / 'tasks.db'))
            manager._trim_excess(task, FakeBusAPI({}))
        self.assertEqual(FakeBusAPI.cancelled, [])
        self.assertEqual(task.status, 'needs_attention')

    def test_same_time_seat_in_opposite_direction_does_not_match(self):
        task = make_task()
        task.bus_info.update(origin_address='a', end_address='b')
        task.attempted_seats = [3]
        with tempfile.TemporaryDirectory() as tmp:
            manager = TaskManager(str(Path(tmp) / 'tasks.db'))
            self.assertFalse(manager._matches_task(task, dict(order(3), vehicle_name='b-a'), DATE))
            self.assertTrue(manager._matches_task(task, dict(order(3), vehicle_name='a-b'), DATE))


if __name__ == '__main__':
    unittest.main()
