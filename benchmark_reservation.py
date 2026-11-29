"""Offline timing comparison; simulated latency, no real HTTP or orders."""
import json
import faulthandler
import sys
import logging
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from task_manager import Task, TaskManager, bus_now


def benchmark(mode, repeats=3):
    runs = []
    for iteration in range(repeats):
        print(f"benchmark {mode} {iteration + 1}", file=sys.stderr, flush=True)
        wall_base, mono_base = bus_now(), time.monotonic()
        def now():
            return wall_base + timedelta(seconds=time.monotonic() - mono_base)
        posts, orders, clients = [], [], []
        lock = threading.Lock()
        day = now().date().isoformat()
        departure = (now() + timedelta(hours=2)).strftime('%H:%M')
        info = dict(date=day, origin_time=departure, origin_address='a', end_address='b', type=0)

        class API:
            def __init__(self, config):
                time.sleep(0.01)
                clients.append(self)

            def search_buses(self, *args):
                return [dict(info, id='offline-bus')]

            def get_seats(self, *args):
                time.sleep(1.2)
                return {'seats': [{'id': n, 'status': 'available'} for n in (3, 4, 5, 6)]}

            def reserve_seat(self, bus, seat, date):
                with lock:
                    posts.append(now())
                time.sleep(0.03)
                with lock:
                    orders.append(dict(id=str(seat), seat_number=str(seat), ride_date=day,
                                       origin_time=departure, order_status='created'))
                return {'success': True}

            def get_orders(self, *args):
                time.sleep(0.04)
                return list(orders)

            def send_notification(self, *args):
                pass

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        with tempfile.TemporaryDirectory() as tmp:
            manager = TaskManager(str(Path(tmp) / 'tasks.db'))
            task = Task('offline', 'offline-bus', info, 2 if mode == 'adjacent' else 1,
                        {}, require_adjacent=mode == 'adjacent')
            task.start_time = now() + timedelta(seconds=2)
            if mode == 'recurring':
                task.schedule_id = 'offline-rule'
            save = manager.store.save

            def slow_save(item):
                time.sleep(0.04)
                save(item)

            with patch('task_manager.BusAPI', API), patch('task_manager.bus_now', now), \
                    patch.object(manager.store, 'save', slow_save), \
                    patch('requests.sessions.Session.request', side_effect=AssertionError('Real HTTP forbidden')):
                manager._run_task(task)
            assert posts and task.status in ('success', 'awaiting_confirmation'), task.status
            runs.append(dict(first_post_late_ms=round((min(posts) - task.start_time).total_seconds() * 1000, 2),
                             clients=len(clients), posts=len(posts), status=task.status,
                             timings=getattr(task, 'timings', {})))
    return runs


if __name__ == '__main__':
    faulthandler.dump_traceback_later(60, exit=True)
    logging.disable(logging.CRITICAL)
    print(json.dumps({mode: benchmark(mode) for mode in ('ordinary', 'adjacent', 'recurring')}, ensure_ascii=False))
