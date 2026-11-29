# coding=utf-8
"""
    @Author：零 若
    @file： task_manager.py
    @date：2025/10/29 21:09
    @Python  : 3.10.18
    别放弃，即使前方荆棘成林！
"""

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from api_client import BusAPI
from seat_layout import adjacent_pairs
from telemetry import timed


def bus_now():
    # 班车时间固定为北京时间，独立于宿主机时区。
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)


def next_ride(rule, first_date):
    candidate = max(first_date, datetime.strptime(rule['start_date'], '%Y-%m-%d').date())
    end = datetime.strptime(rule['end_date'], '%Y-%m-%d').date()
    for offset in range(7):
        day = candidate + timedelta(days=offset)
        if day <= end and day.weekday() in rule['weekdays']:
            return day.isoformat()
    return None


ACTIVE_STATUSES = {'pending', 'waiting', 'resolving', 'running', 'reconciling', 'trimming', 'awaiting_confirmation'}
TERMINAL_STATUSES = {'success', 'partial', 'failed', 'cancelled', 'needs_attention'}


class Task:
    def __init__(self, task_id, bus_id, bus_info, target_count, config,
                 seat_priorities=None, auto_cancel_excess=False, require_adjacent=False):
        self.task_id = task_id
        self.bus_id = bus_id
        self.bus_info = bus_info
        self.require_adjacent = require_adjacent
        self.current_pair = []
        self.adjacent_pair = []
        self.target_count = target_count
        self.config = config
        self.status = 'pending'  # pending, waiting, running, success, failed, cancelled
        self.message = ''
        self.created_at = bus_now()
        self.start_time = None
        self.thread = None
        self.stop_flag = False
        self.reserved_seats = []
        self.seat_priorities = seat_priorities or {}  # 座位优先级配置
        self.lock = threading.Lock()  # 用于保护 reserved_seats
        self.parallel_workers = 5  # 并行工作线程数
        self.uncertain_seats = []
        self.overbooked = False
        self.auto_cancel_excess = bool(auto_cancel_excess)
        self.attempted_seats = []
        self.new_orders = []
        self.kept_orders = []
        self.excess_orders = []
        self.cancelled_orders = []
        self.cancellation_unknown = []
        self.reconciliation_error = ''
        self.reservation_error = ''
        self.schedule_id = None
        self.timings = {'summary': {}, 'events': []}
        self.server_clock = None
        self.use_server_clock = False

    def observe_server_clock(self, date_header, headers_ms):
        if self.server_clock is not None or not date_header or not 0 <= headers_ms <= 2000:
            return
        try:
            server = parsedate_to_datetime(date_header).astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
        except (TypeError, ValueError, OverflowError):
            return
        # HTTP Date is second-resolution; midpoint estimate has >= 500 ms uncertainty.
        self.server_clock = (server + timedelta(seconds=0.5, milliseconds=headers_ms / 2), time.monotonic())

    def clock_now(self):
        local = bus_now()
        if self.server_clock is None:
            return local
        server = self.server_clock[0] + timedelta(seconds=time.monotonic() - self.server_clock[1])
        offset = (local - server).total_seconds()
        if not self.use_server_clock and abs(offset) > 2:
            self.use_server_clock = True
            self.record_timing('clock_calibration', local_offset_ms=round(offset * 1000, 3), uncertainty_ms=1500)
        return server if self.use_server_clock else local

    def record_timing(self, stage, elapsed_ms=0, **fields):
        now = datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)
        local = now
        if self.use_server_clock:
            now = self.server_clock[0] + timedelta(seconds=time.monotonic() - self.server_clock[1])
        event = dict(stage=stage, at=now.isoformat(timespec='milliseconds'),
                     elapsed_ms=round(elapsed_ms, 3), **fields)
        if self.use_server_clock:
            event['local_at'] = local.isoformat(timespec='milliseconds')
        if self.start_time:
            event['offset_ms'] = round((now - self.start_time).total_seconds() * 1000 - elapsed_ms, 3)
        with self.lock:
            summary = self.timings['summary'].setdefault(stage, {
                'count': 0, 'total_ms': 0, 'max_ms': 0, 'first_offset_ms': event.get('offset_ms')})
            summary['count'] += 1
            summary['total_ms'] = round(summary['total_ms'] + elapsed_ms, 3)
            summary['max_ms'] = round(max(summary['max_ms'], elapsed_ms), 3)
            self.timings['events'].append(event)
            # shortcut: retain the latest 256 details and lifetime aggregates; export if longer traces are needed.
            del self.timings['events'][:-256]

    def timing_snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.timings))

    def to_record(self):
        return {
            'task_id': self.task_id, 'bus_id': self.bus_id, 'bus_info': self.bus_info,
            'require_adjacent': self.require_adjacent,
            'current_pair': self.current_pair, 'adjacent_pair': self.adjacent_pair,
            'target_count': self.target_count, 'seat_priorities': self.seat_priorities,
            'auto_cancel_excess': self.auto_cancel_excess, 'status': self.status,
            'message': self.message, 'created_at': self.created_at.isoformat(),
            'start_time': self.start_time.isoformat() if self.start_time else None,
            'reserved_seats': self.reserved_seats, 'uncertain_seats': self.uncertain_seats,
            'overbooked': self.overbooked, 'attempted_seats': self.attempted_seats,
            'new_orders': self.new_orders, 'kept_orders': self.kept_orders,
            'excess_orders': self.excess_orders, 'cancelled_orders': self.cancelled_orders,
            'cancellation_unknown': self.cancellation_unknown,
            'schedule_id': self.schedule_id, 'stop_flag': self.stop_flag,
            'reconciliation_error': self.reconciliation_error, 'reservation_error': self.reservation_error,
            'timings': self.timing_snapshot()
        }

    @classmethod
    def from_record(cls, data, config):
        task = cls(
            data['task_id'], data['bus_id'], data.get('bus_info', {}),
            data.get('target_count', 1), config, data.get('seat_priorities', {}),
            data.get('auto_cancel_excess', False), data.get('require_adjacent', False)
        )
        for name in ('status', 'message', 'reserved_seats', 'uncertain_seats', 'overbooked',
                     'attempted_seats', 'new_orders', 'kept_orders', 'excess_orders',
                     'cancelled_orders', 'cancellation_unknown', 'reconciliation_error',
                     'current_pair', 'adjacent_pair', 'schedule_id', 'stop_flag', 'timings', 'reservation_error'):
            if name in data:
                setattr(task, name, data[name])
        task.created_at = datetime.fromisoformat(data['created_at'])
        task.start_time = datetime.fromisoformat(data['start_time']) if data.get('start_time') else None
        return task


class TaskStore:
    """最小 SQLite 快照存储；不保存 API 或通知凭证。"""

    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS tasks (task_id TEXT PRIMARY KEY, data TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS schedules (schedule_id TEXT PRIMARY KEY, data TEXT NOT NULL)')

    def save(self, task):
        payload = json.dumps(task.to_record(), ensure_ascii=False)
        with sqlite3.connect(self.path) as db:
            db.execute('INSERT OR REPLACE INTO tasks(task_id, data) VALUES (?, ?)', (task.task_id, payload))

    def delete_many(self, task_ids, schedule_ids=()):
        with sqlite3.connect(self.path) as db:
            db.executemany('DELETE FROM tasks WHERE task_id = ?', ((task_id,) for task_id in task_ids))
            db.executemany('DELETE FROM schedules WHERE schedule_id = ?', ((sid,) for sid in schedule_ids))

    def load(self):
        with sqlite3.connect(self.path) as db:
            return [json.loads(row[0]) for row in db.execute('SELECT data FROM tasks')]

    def save_schedule(self, rule, task=None):
        # 同一事务推进日期并写入子任务，重启不会重复创建该次预约。
        with sqlite3.connect(self.path) as db:
            db.execute('INSERT OR REPLACE INTO schedules VALUES (?, ?)',
                       (rule['schedule_id'], json.dumps(rule, ensure_ascii=False)))
            if task:
                db.execute('INSERT INTO tasks VALUES (?, ?)',
                           (task.task_id, json.dumps(task.to_record(), ensure_ascii=False)))

    def load_schedules(self):
        with sqlite3.connect(self.path) as db:
            return [json.loads(row[0]) for row in db.execute('SELECT data FROM schedules')]


class TaskManager:
    def __init__(self, db_path='data/tasks.db', config_loader=None):
        self.tasks = {}
        self.lock = threading.Lock()
        self.store = TaskStore(db_path)
        self.config_loader = config_loader
        self.schedules = {r['schedule_id']: r for r in self.store.load_schedules()}
        self.scheduler_thread = None
        self._restore_tasks()
        if any(r['status'] == 'active' for r in self.schedules.values()):
            self._ensure_scheduler()

    def _persist(self, task):
        with timed(task, 'persist'):
            self.store.save(task)

    def _restore_tasks(self):
        config = self.config_loader() if self.config_loader else {}
        for data in self.store.load():
            task = Task.from_record(data, config)
            if data.get('auto_mode') is False and task.status in {'pending', 'waiting'}:
                task.status = 'cancelled'
                task.message = '旧版指定座位任务已停止：系统现在仅支持自动抢票，请重新创建任务'
                self._persist(task)
            if task.schedule_id and self.schedules.get(task.schedule_id, {}).get('status') == 'stopped':
                task.stop_flag = True
            safe_resume = (task.schedule_id and not task.attempted_seats
                           and task.status in {'pending', 'waiting', 'resolving'})
            if safe_resume or (not task.attempted_seats and task.status in {'pending', 'waiting'} and task.start_time and task.start_time > bus_now()):
                self.tasks[task.task_id] = task
                task.thread = threading.Thread(target=self._run_task, args=(task,), daemon=True)
                task.thread.start()
            else:
                if task.status in ACTIVE_STATUSES:
                    task.status = 'needs_attention'
                    task.message = '程序重启时任务正在执行，请先核对服务端订单，系统不会自动重放请求'
                    self._persist(task)
                self.tasks[task.task_id] = task

    def _ensure_scheduler(self):
        with self.lock:
            if self.scheduler_thread is None:
                self.scheduler_thread = threading.Thread(target=self._schedule_loop, daemon=True)
                self.scheduler_thread.start()

    def _schedule_loop(self):
        while True:
            try:
                self._schedule_tick()
            except Exception:
                logging.exception('重复预约调度失败，将在下一轮重试')
            time.sleep(15)

    def create_schedule(self, bus_info, weekdays, start_date, end_date, target_count,
                        seat_priorities=None, auto_cancel_excess=False, require_adjacent=False):
        if not isinstance(bus_info, dict):
            raise ValueError('班车信息无效')
        for field in ('origin_address', 'end_address', 'origin_time'):
            if not isinstance(bus_info.get(field), str) or not bus_info[field].strip():
                raise ValueError('请填写路线和发车时间')
        if bus_info['origin_address'] == bus_info['end_address']:
            raise ValueError('出发地与目的地不能相同')
        departure_time = datetime.strptime(bus_info['origin_time'], '%H:%M')
        if departure_time.strftime('%H:%M') != bus_info['origin_time']:
            raise ValueError('发车时间必须为 HH:MM')
        if not isinstance(weekdays, list) or not weekdays or any(type(d) is not int or d not in range(7) for d in weekdays):
            raise ValueError('请选择每周重复的星期（0 为周一，6 为周日）')
        start = datetime.strptime(start_date, '%Y-%m-%d').date()
        end = datetime.strptime(end_date, '%Y-%m-%d').date()
        if start.isoformat() != start_date or end.isoformat() != end_date or end < start or end < bus_now().date():
            raise ValueError('截止日期须不早于开始日期和今天')
        if type(target_count) is not int or not 1 <= target_count <= 10:
            raise ValueError('目标数量必须是 1 到 10 之间的整数')
        if type(require_adjacent) is not bool or (require_adjacent and target_count != 2):
            raise ValueError('双人连座的目标数量必须为 2')
        if type(auto_cancel_excess) is not bool:
            raise ValueError('自动取消选项必须为布尔值')
        rule = dict(schedule_id=str(uuid.uuid4()), bus_info={
            k: bus_info[k] for k in ('origin_address', 'end_address', 'origin_time')},
            weekdays=sorted(set(weekdays)), start_date=start_date, end_date=end_date,
            target_count=target_count, require_adjacent=require_adjacent,
            auto_cancel_excess=auto_cancel_excess, seat_priorities=seat_priorities or {},
            status='active', created_at=bus_now().isoformat(), message='等待下次预约')
        if bus_info.get('type') is not None and (type(bus_info['type']) is not int or bus_info['type'] != 0):
            raise ValueError('仅支持普通班车；彩虹班车需在微信公众号预约')
        rule['bus_info']['type'] = 0
        rule['next_date'] = next_ride(rule, max(start, bus_now().date()))
        if rule['next_date'] and datetime.strptime(rule['next_date'] + ' ' + bus_info['origin_time'], '%Y-%m-%d %H:%M') <= bus_now():
            rule['next_date'] = next_ride(rule, bus_now().date() + timedelta(days=1))
        if not rule['next_date']:
            raise ValueError('日期范围内没有尚未发车的所选星期')
        with self.lock:
            for existing in self.schedules.values():
                fields = ('bus_info', 'weekdays', 'start_date', 'end_date', 'target_count',
                          'require_adjacent', 'auto_cancel_excess', 'seat_priorities')
                if existing['status'] == 'active' and all(existing[k] == rule[k] for k in fields):
                    return existing['schedule_id']
            self.store.save_schedule(rule)
            self.schedules[rule['schedule_id']] = rule
        self._ensure_scheduler()
        return rule['schedule_id']

    def get_schedules(self):
        with self.lock:
            return json.loads(json.dumps(sorted(self.schedules.values(), key=lambda r: r['created_at'], reverse=True)))

    def stop_schedule(self, schedule_id):
        with self.lock:
            rule = self.schedules.get(schedule_id)
            if not rule:
                raise ValueError('重复预约不存在')
            rule['status'], rule['message'] = 'stopped', '已停止，不再创建后续任务'
            self.store.save_schedule(rule)
            children = [t.task_id for t in self.tasks.values() if t.schedule_id == schedule_id
                        and t.status in {'pending', 'waiting', 'resolving', 'running'}]
        for task_id in children:
            self.cancel_task(task_id)

    def _schedule_tick(self, now=None):
        now = now or bus_now()
        with self.lock:
            for original in self.schedules.values():
                if original['status'] != 'active':
                    continue
                rule = dict(original)
                day = next_ride(rule, max(datetime.strptime(rule['next_date'], '%Y-%m-%d').date(), now.date()))
                if day and datetime.strptime(day + ' ' + rule['bus_info']['origin_time'], '%Y-%m-%d %H:%M') <= now:
                    day = next_ride(rule, now.date() + timedelta(days=1))
                rule['next_date'] = day
                task = None
                if not day:
                    rule['status'], rule['message'] = 'completed', '重复预约已到期'
                else:
                    departure = datetime.strptime(day + ' ' + rule['bus_info']['origin_time'], '%Y-%m-%d %H:%M')
                    if now >= departure - timedelta(hours=1, minutes=5):
                        task_id = str(uuid.uuid5(uuid.NAMESPACE_URL, rule['schedule_id'] + ':' + day))
                        config = self.config_loader() if self.config_loader else {}
                        task = Task(task_id, '', dict(rule['bus_info'], date=day), rule['target_count'], config,
                                    rule['seat_priorities'], rule['auto_cancel_excess'], rule['require_adjacent'])
                        task.schedule_id = rule['schedule_id']
                        task.start_time = departure - timedelta(hours=1)
                        task.status, task.message = 'resolving', '等待查询当天班次'
                        # 与手工任务或其他重复规则的同日期、路线、时间预约共享一次执行。
                        existing = next((t for t in self.tasks.values() if
                            t.bus_info.get('date') == day and all(t.bus_info.get(k) == task.bus_info.get(k)
                            for k in ('origin_address', 'end_address', 'origin_time')) and
                            t.bus_info.get('type', 0) in (None, task.bus_info['type']) and
                            t.target_count == task.target_count and t.require_adjacent == task.require_adjacent), None)
                        if existing:
                            task = None
                            rule['message'] = '本次已有任务，未重复创建'
                        else:
                            rule['message'] = '本次任务已创建'
                        rule['next_date'] = next_ride(rule, datetime.strptime(day, '%Y-%m-%d').date() + timedelta(days=1))
                        if not rule['next_date']:
                            rule['status'] = 'completed'
                if rule != original or task:
                    self.store.save_schedule(rule, task)
                    original.update(rule)
                if task:
                    self.tasks[task.task_id] = task
                    task.thread = threading.Thread(target=self._run_task, args=(task,), daemon=True)
                    task.thread.start()

    def _resolve_bus(self, task):
        departure = datetime.strptime(task.bus_info['date'] + ' ' + task.bus_info['origin_time'], '%Y-%m-%d %H:%M')
        while not task.stop_flag and bus_now() < departure:
            task.status = 'resolving'
            # 长期预约每次解析和执行都使用当前凭证。
            if self.config_loader:
                task.config = self.config_loader()
            try:
                with BusAPI(task.config) as query:
                    with timed(task, 'resolve_bus'):
                        buses = query.search_buses(task.bus_info['origin_address'], task.bus_info['end_address'], task.bus_info['date'])
                matches = [b for b in buses if b.get('origin_time') == task.bus_info['origin_time']
                           and b.get('origin_address') == task.bus_info['origin_address']
                           and b.get('end_address') == task.bus_info['end_address']
                           and ('type' not in task.bus_info or b.get('type') == task.bus_info['type'])]
                if len(matches) > 1:
                    raise ValueError('同路线同时间有多个普通班次，本次停止，请人工确认班次')
                if matches and matches[0].get('id'):
                    task.bus_id = matches[0]['id']
                    self._persist(task)
                    return True
                task.message = '当天班次尚未发布，30 秒后重查；发车时仍未找到则跳过'
            except ValueError:
                raise
            except Exception as e:
                task.message = f'班次查询失败，30 秒后重试: {e}'
            self._persist(task)
            # 可及时响应停止预约，不长时间阻塞取消。
            for _ in range(30):
                if task.stop_flag:
                    break
                time.sleep(1)
        task.status = 'cancelled' if task.stop_flag else 'failed'
        task.message = '预约已停止' if task.stop_flag else '已到发车时间，未查到唯一班次，本次跳过'
        return False

    def create_task(self, bus_id, bus_info, target_count, config,
                    seat_priorities=None, auto_cancel_excess=False, require_adjacent=False):
        """创建自动抢票任务。"""
        if type(target_count) is not int or not 1 <= target_count <= 10:
            raise ValueError('目标数量必须是 1 到 10 之间的整数')
        if type(require_adjacent) is not bool or (require_adjacent and target_count != 2):
            raise ValueError('双人连座的目标数量必须为 2')
        task_id = str(uuid.uuid4())
        task = Task(task_id, bus_id, bus_info, target_count, config,
                    seat_priorities, auto_cancel_excess, require_adjacent)

        # 计算开抢时间（发车前1小时）
        try:
            origin_time_str = bus_info.get('origin_time', '')  # 格式：HH:MM
            date_str = bus_info.get('date', '')  # 格式：YYYY-MM-DD

            if not date_str:
                # 如果没有日期，使用当前日期
                date_str = bus_now().strftime('%Y-%m-%d')

            if not origin_time_str:
                raise ValueError('未找到发车时间')

            # 组合日期和时间
            full_datetime_str = f"{date_str} {origin_time_str}"

            # 解析为 datetime 对象
            origin_datetime = datetime.strptime(full_datetime_str, '%Y-%m-%d %H:%M')

            # 计算开抢时间（发车前1小时）
            task.start_time = origin_datetime - timedelta(hours=1)

            # 如果开抢时间已过，立即开始
            if task.start_time <= bus_now():
                task.message = '立即开始抢票'
            else:
                time_diff = task.start_time - bus_now()
                hours = int(time_diff.total_seconds() // 3600)
                minutes = int((time_diff.total_seconds() % 3600) // 60)

                if hours > 0:
                    task.message = f'等待开抢（还需 {hours}小时{minutes}分钟）'
                else:
                    task.message = f'等待开抢（还需 {minutes}分钟）'

        except Exception as e:
            # 如果时间解析失败，立即开始
            task.start_time = bus_now()
            task.message = f'时间解析失败，立即开始: {str(e)}'

        with self.lock:
            for existing in self.tasks.values():
                if (existing.status in ACTIVE_STATUSES
                        and (str(existing.bus_id) == str(bus_id) or
                             (existing.schedule_id and all(existing.bus_info.get(k) == bus_info.get(k)
                              for k in ('origin_address', 'end_address', 'origin_time'))))
                        and existing.bus_info.get('date', '') == bus_info.get('date', '')
                        and existing.target_count == target_count
                        and existing.require_adjacent == require_adjacent):
                    return existing.task_id
            self.tasks[task_id] = task
        self._persist(task)

        # 启动任务线程
        thread = threading.Thread(target=self._run_task, args=(task,))
        thread.daemon = True
        task.thread = thread
        thread.start()

        return task_id

    def _run_task(self, task):
        """运行任务"""
        api = None
        try:
            if task.schedule_id and not self._resolve_bus(task):
                if task.status == 'failed':
                    api = BusAPI(task.config)
                    api.send_notification('❌ 预约抢票未执行', task.message)
                return
            # 获取日期信息
            date = task.bus_info.get('date')
            if not date:
                # 尝试从 origin_time 提取日期
                origin_time = task.bus_info.get('origin_time', '')
                if ' ' in origin_time:
                    date = origin_time.split()[0]
                else:
                    date = bus_now().strftime('%Y-%m-%d')

            self._parallel_auto_reserve(task, date)

        except Exception as e:
            task.status = 'needs_attention' if task.attempted_seats else 'failed'
            task.message = f'抢票异常，请核对订单: {e}' if task.attempted_seats else f'抢票失败: {e}'
            if api is None:
                api = BusAPI(task.config)
            if api:
                api.send_notification('❌ 抢票失败', task.message)
        finally:
            self._persist(task)
            if api:
                api.close()

    def _wait_until(self, task, target_time, persist=True):
        """等待到目标时间；越接近目标，休眠粒度越细。"""
        if persist:
            task.status = 'waiting'
            self._persist(task)

        previous = None
        while not task.stop_flag:
            now, monotonic_now = task.clock_now(), time.monotonic()
            if previous is not None:
                jump = (now - previous[0]).total_seconds() - (monotonic_now - previous[1])
                if abs(jump) > 0.1:
                    task.record_timing('clock_jump', delta_ms=round(jump * 1000, 3))
            previous = now, monotonic_now
            # Recheck wall time: a frozen monotonic deadline retains any NTP/VM clock error.
            remaining = (target_time - now).total_seconds()
            if remaining <= 0:
                task.record_timing('wake', target=target_time.isoformat(),
                                   late_ms=round((now - target_time).total_seconds() * 1000, 3),
                                   server_clock=task.use_server_clock)
                return True

            minutes, seconds = divmod(int(remaining), 60)
            task.message = f'等待开抢（{minutes}分{seconds}秒后开始）'
            delay = 1 if remaining > 5 else 0.2 if remaining > 1 else 0.02 if remaining > 0.2 else 0.002
            time.sleep(min(delay, remaining))

        return False

    @staticmethod
    def _ride_expired(task):
        return bool(task.schedule_id and task.clock_now() >= datetime.strptime(
            task.bus_info['date'] + ' ' + task.bus_info['origin_time'], '%Y-%m-%d %H:%M'))

    def _reserve_race_worker(self, task, seat_id, date, delay, done_event, api=None):
        """延迟发送一个候选请求，并在达到目标后刹停尚未发送的请求。"""
        task.record_timing('worker_start', seat=seat_id, delay_ms=delay * 1000)
        if done_event.wait(delay) or task.stop_flag or self._ride_expired(task):
            return 'skipped', seat_id, '', None

        owns_api = api is None
        if owns_api:
            api = BusAPI(task.config)
        try:
            with task.lock:
                if seat_id not in task.attempted_seats:
                    task.attempted_seats.append(seat_id)
            with timed(task, 'reserve', seat=seat_id):
                result = api.reserve_seat(task.bus_id, seat_id, date)
            task.record_timing('reserve_result', seat=seat_id, success=bool(result.get('success')),
                               error_type=result.get('error_type'))
            if result.get('error_type') in {'ACCOUNT_LIMIT', 'DAILY_LIMIT'}:
                with task.lock:
                    task.reservation_error = result.get('error') or (
                        '已达到每日预约额度限制' if result['error_type'] == 'DAILY_LIMIT'
                        else '学生一个班次只能预约一个座位')
                done_event.set()
            if not task.require_adjacent and result.get('error_type') in {'NETWORK_UNKNOWN', 'UNKNOWN', 'AUTH_ERROR'}:
                done_event.set()
            if result.get('success'):
                with task.lock:
                    task.reserved_seats.append(seat_id)
                    if len(task.reserved_seats) >= task.target_count:
                        done_event.set()
                return 'success', seat_id, '预订成功', None

            return 'failed', seat_id, result.get('error', '未知错误'), result.get('error_type', 'UNKNOWN')
        except Exception as e:
            if not task.require_adjacent:
                done_event.set()
            return 'failed', seat_id, str(e), 'NETWORK_UNKNOWN'
        finally:
            if owns_api:
                api.close()

    def _parallel_auto_reserve(self, task, date):
        """
        自动抢票：预加载候选座位，随后以最多五个微错峰请求竞速。
        """
        api = BusAPI(task.config)
        wave_count = 0
        max_rounds = 1000
        tried_seats = set()
        candidates = []
        orders_before = None
        executor = None
        worker_apis = []

        def priority(seat_id):
            return task.seat_priorities.get(str(seat_id), 2)

        def load_candidates():
            with timed(task, 'load_candidates'):
                seats_info = api.get_seats(task.bus_id, date)
            seats = [
                seat['id'] for seat in seats_info.get('seats', [])
                if seat.get('status') == 'available' and seat['id'] not in tried_seats
            ]
            if task.require_adjacent:
                return self._rank_pairs(task, seats)
            return sorted(seats, key=priority)

        try:
            if not self._wait_until(task, task.start_time - timedelta(seconds=10)):
                task.status, task.message = 'cancelled', '预约已停止'
                return
            if self.config_loader:
                task.config = self.config_loader()
                api.close()
                api = BusAPI(task.config)
            try:
                with timed(task, 'orders_before'):
                    orders_before = {str(order.get('id')) for order in api.get_orders('', date)}
            except Exception as e:
                task.reconciliation_error = f'抢票前订单快照失败: {e}'

            task.message = '正在预加载候选座位...'
            try:
                candidates = load_candidates()
            except Exception:
                # 开票时再查询一次，避免一次预加载失败直接终止任务。
                candidates = []

            with timed(task, 'client_setup'):
                width = 2 if task.require_adjacent else task.parallel_workers
                # Each slot is used once per wave; all results drain before any slot is reused.
                worker_apis = [api] + [BusAPI(task.config) for _ in range(width - 1)]
                executor = ThreadPoolExecutor(max_workers=width)
            task.status = 'running'
            # Arm recovery before the final wait so disk I/O does not delay opening.
            self._persist(task)
            if not self._wait_until(task, task.start_time, persist=False):
                task.status = 'cancelled'
                task.message = '任务已取消'
                return

            task.status = 'running'

            if task.require_adjacent:
                wave_count = self._reserve_adjacent(task, api, date, candidates, executor, worker_apis)
                self._reconcile_task(task, api, date, orders_before, wave_count)
                if task.stop_flag and task.status == 'failed':
                    task.status = 'cancelled'
                    task.message = '任务已取消，未发现本轮新增订单'
                    self._persist(task)
                return

            while len(task.reserved_seats) < task.target_count and wave_count < max_rounds and not task.stop_flag and not self._ride_expired(task):
                if not candidates:
                    candidates = load_candidates()
                    if not candidates:
                        wave_count += 1
                        task.message = f'暂无可用座位，第 {wave_count} 轮轮询...'
                        time.sleep(0.2)
                        if wave_count % 10 == 0:
                            tried_seats.clear()
                        continue

                wave_count += 1
                remaining = task.target_count - len(task.reserved_seats)
                wave_size = min(task.parallel_workers, len(candidates))
                immediate = min(max(2, remaining), wave_size)
                wave, candidates = candidates[:wave_size], candidates[wave_size:]
                delays = [0] * immediate + [0.05 * index for index in range(1, wave_size - immediate + 1)]
                done_event = threading.Event()
                retry_after_open = set()
                auth_error = None

                task.message = (
                    f'第 {wave_count} 轮：竞速尝试 {wave_size} 个座位 '
                    f'(已抢 {len(task.reserved_seats)}/{task.target_count})'
                )
                task.record_timing('wave', number=wave_count, width=wave_size)

                futures = [
                    executor.submit(self._reserve_race_worker, task, seat_id, date, delay, done_event, worker_apis[index])
                    for index, (seat_id, delay) in enumerate(zip(wave, delays))
                ]

                for future in as_completed(futures):
                    status, seat_id, message, error_type = future.result()
                    if status == 'success':
                        tried_seats.add(seat_id)
                    elif error_type == 'NOT_OPEN':
                        retry_after_open.add(seat_id)
                    elif error_type == 'AUTH_ERROR':
                        auth_error = message
                    elif error_type in {'NETWORK_UNKNOWN', 'UNKNOWN'}:
                        tried_seats.add(seat_id)
                        with task.lock:
                            task.uncertain_seats.append(seat_id)
                    elif status == 'failed':
                        tried_seats.add(seat_id)

                if auth_error:
                    raise RuntimeError(auth_error)

                if task.reservation_error or task.uncertain_seats or len(task.reserved_seats) >= task.target_count:
                    break

                if retry_after_open:
                    candidates = [seat_id for seat_id in wave if seat_id in retry_after_open] + candidates
                    time.sleep(0.05)
                elif wave_count % 2 == 0:
                    candidates = []

            if task.stop_flag:
                if task.attempted_seats:
                    self._reconcile_task(task, api, date, orders_before, wave_count)
                    if task.status == 'failed':
                        task.status = 'cancelled'
                        task.message = '任务已取消，未发现本轮新增订单'
                else:
                    task.status = 'cancelled'
                    task.message = '任务已取消'
            else:
                self._reconcile_task(task, api, date, orders_before, wave_count)

        finally:
            if executor:
                executor.shutdown(wait=True)
            for worker_api in worker_apis[1:]:
                worker_api.close()
            api.close()

    @staticmethod
    def _rank_pairs(task, seats):
        def key(pair):
            priorities = [task.seat_priorities.get(str(seat), 2) for seat in pair]
            return max(priorities), sum(priorities), pair
        return sorted(adjacent_pairs(seats), key=key)

    def _reserve_adjacent(self, task, api, date, candidates, executor, worker_apis):
        """只提交同一对座位；已有成功或未知结果时不切换到另一对。"""
        wave_count = 0
        rejected = set()
        pending = []
        while wave_count < 1000 and not task.stop_flag and not self._ride_expired(task):
            if not pending:
                if not candidates:
                    with timed(task, 'load_candidates'):
                        seats_info = api.get_seats(task.bus_id, date)
                    available = [seat['id'] for seat in seats_info.get('seats', [])
                                 if seat.get('status') == 'available' and seat['id'] not in rejected]
                    candidates = self._rank_pairs(task, available)
                if not candidates:
                    wave_count += 1
                    task.message = f'暂无可用双人连座，第 {wave_count} 轮等待...'
                    time.sleep(0.2)
                    if wave_count % 10 == 0:
                        rejected.clear()
                    continue
                task.current_pair = list(candidates.pop(0))
                pending = list(task.current_pair)

            wave_count += 1
            task.message = f'第 {wave_count} 轮：尝试双人连座 {task.current_pair}'
            task.record_timing('wave', number=wave_count, width=len(pending))
            done_event = threading.Event()
            futures = [executor.submit(self._reserve_race_worker, task, seat, date, 0, done_event, worker_apis[index])
                       for index, seat in enumerate(pending)]
            results = [future.result() for future in futures]
            pending = []
            for status, seat, message, error_type in results:
                if error_type in {'NETWORK_UNKNOWN', 'UNKNOWN'}:
                    task.uncertain_seats.append(seat)
                elif error_type == 'NOT_OPEN':
                    pending.append(seat)
                elif status == 'failed':
                    rejected.add(seat)

            # 未知结果先进入订单对账，不能把“未查到”当作“未下单”。
            if task.reservation_error or task.uncertain_seats or any(result[3] == 'AUTH_ERROR' for result in results):
                return wave_count
            if set(task.current_pair).issubset(task.reserved_seats):
                return wave_count
            if rejected.intersection(task.current_pair):
                if task.reserved_seats:
                    return wave_count
                pending = []
                candidates = []
            elif pending:
                time.sleep(0.05)
            else:
                return wave_count
        return wave_count

    @staticmethod
    def _goal_met(task):
        seats = {int(order['seat_number']) for order in task.kept_orders}
        return bool(adjacent_pairs(seats)) if task.require_adjacent else len(task.kept_orders) >= task.target_count

    @staticmethod
    def _order_summary(order):
        """仅保留任务展示和取消所需字段，避免持久化完整用户订单。"""
        return {
            key: order.get(key) for key in
            ('id', 'orderid', 'ride_date', 'origin_time', 'seat_number', 'order_status', 'create_time', 'vehicle_name')
        }

    def _matches_task(self, task, order, date):
        if str(order.get('order_status')) not in {'created', 'paid'} or str(order.get('ride_date')) != str(date):
            return False
        attempted = {str(seat) for seat in task.attempted_seats}
        if str(order.get('seat_number')) not in attempted:
            return False
        expected_time = str(task.bus_info.get('origin_time', ''))[:5]
        actual_time = str(order.get('origin_time', ''))[:5]
        if expected_time and expected_time != actual_time:
            return False
        origin, end = task.bus_info.get('origin_address'), task.bus_info.get('end_address')
        return not (origin and end and order.get('vehicle_name')) or order['vehicle_name'] == f'{origin}-{end}'

    def _reconcile_task(self, task, api, date, orders_before, wave_count):
        task.status = 'reconciling'
        task.message = '抢票请求已结束，正在核对服务端订单...'
        self._persist(task)
        if orders_before is None:
            task.status = 'needs_attention'
            task.message = task.reconciliation_error or '无法取得抢票前快照，已停止自动处理'
            api.send_notification('⚠️ 订单需要人工核对', task.message)
            return

        try:
            with timed(task, 'orders_after'):
                current = api.get_orders('', date)
        except Exception as e:
            task.reconciliation_error = f'抢票后订单查询失败: {e}'
            task.status = 'needs_attention'
            task.message = task.reconciliation_error
            api.send_notification('⚠️ 订单需要人工核对', task.message)
            return

        new_orders = [
            self._order_summary(order) for order in current
            if str(order.get('id')) not in orders_before and self._matches_task(task, order, date)
        ]
        task.new_orders = new_orders
        confirmed = {str(order.get('seat_number')) for order in new_orders}
        task.uncertain_seats = list(dict.fromkeys(
            seat for seat in task.uncertain_seats + task.reserved_seats if str(seat) not in confirmed
        ))
        task.reserved_seats = [order.get('seat_number') for order in new_orders]

        def order_key(order):
            seat = str(order.get('seat_number'))
            return (task.seat_priorities.get(seat, 2), str(order.get('create_time') or ''), str(order.get('id')))

        ordered = sorted(new_orders, key=order_key)
        task.adjacent_pair = []
        if task.require_adjacent:
            pairs = self._rank_pairs(task, [int(order['seat_number']) for order in ordered])
            if pairs:
                task.adjacent_pair = list(pairs[0])
                task.kept_orders = [next(order for order in ordered if int(order['seat_number']) == seat)
                                    for seat in task.adjacent_pair]
                kept_ids = {str(order['id']) for order in task.kept_orders}
                task.excess_orders = [order for order in ordered if str(order['id']) not in kept_ids]
            else:
                # 孤座交给用户处理，不能按“超额”自动取消。
                task.kept_orders = ordered
                task.excess_orders = []
        else:
            task.kept_orders = ordered[:task.target_count]
            task.excess_orders = ordered[task.target_count:]
        task.overbooked = bool(task.excess_orders)

        if task.uncertain_seats:
            task.status = 'needs_attention'
            task.message = f'存在结果未知的座位 {task.uncertain_seats}，请核对订单；系统不会重复提交'
        elif any(order.get('order_status') == 'paid' for order in task.excess_orders):
            task.status = 'needs_attention'
            task.message = '本轮存在已支付的超额订单，已保留；请人工处理，系统不会自动取消'
        elif task.excess_orders and task.auto_cancel_excess:
            self._trim_excess(task, api)
        elif task.excess_orders:
            task.status = 'awaiting_confirmation'
            task.message = f'已确认 {len(new_orders)} 张，本轮超额 {len(task.excess_orders)} 张，等待确认取消'
        elif self._goal_met(task):
            task.status = 'success'
            payment = '订单状态为已支付' if all(order.get('order_status') == 'paid' for order in task.kept_orders) else '请尽快支付'
            task.message = (f'🎉 双人连座已核对成功：{task.adjacent_pair}，{payment}'
                            if task.require_adjacent else f'🎉 已核对成功，共 {len(new_orders)} 张，{payment}')
        elif new_orders:
            task.status = 'partial'
            task.message = (f'已确认 {len(new_orders)} 张，但未达成双人连座；已保留订单，请人工处理'
                            if task.require_adjacent else
                            f'已确认 {len(new_orders)}/{task.target_count} 张，抢票未完全达成（尝试 {wave_count} 轮）')
        else:
            task.status = 'failed'
            task.message = f'未发现本轮新增订单（尝试 {wave_count} 轮）'
        if task.reservation_error and task.status in {'partial', 'failed'}:
            task.message += f'；服务端限制：{task.reservation_error}'
        self._persist(task)
        api.send_notification('抢票结果已核对', task.message)

    def _trim_excess(self, task, api):
        task.status = 'trimming'
        task.message = f'正在串行取消 {len(task.excess_orders)} 张本轮超额订单...'
        self._persist(task)
        remaining = []
        for order in list(task.excess_orders):
            if task.stop_flag or order.get('order_status') != 'created':
                remaining.append(order)
                continue
            order_id = str(order.get('id') or '')
            try:
                current = {str(item.get('id')): item for item in api.get_orders('', order.get('ride_date') or '')}
            except Exception:
                task.cancellation_unknown.append(order)
                remaining.append(order)
                continue
            if order_id not in current or current[order_id].get('order_status') != 'created':
                task.cancellation_unknown.append(order)
                remaining.append(order)
                continue
            result = api.cancel_order(order_id)
            if result.get('success'):
                task.cancelled_orders.append(order)
                continue
            if result.get('error_type') == 'NETWORK_UNKNOWN':
                try:
                    all_orders = api.get_orders('', order.get('ride_date') or '')
                    found = next((item for item in all_orders if str(item.get('id')) == order_id), None)
                except Exception:
                    found = {'order_status': 'unknown'}
                if found is None:
                    task.cancelled_orders.append(order)
                    continue
                task.cancellation_unknown.append(order)
            remaining.append(order)
        task.excess_orders = remaining
        if task.cancellation_unknown or remaining:
            task.status = 'needs_attention'
            task.message = f'已取消 {len(task.cancelled_orders)} 张，仍有 {len(remaining)} 张需要人工处理'
        else:
            task.status = 'success' if self._goal_met(task) else 'partial'
            task.message = f'已保留 {len(task.kept_orders)} 张并取消全部超额订单，请尽快支付'
        self._persist(task)

    def confirm_trim(self, task_id):
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise ValueError('任务不存在')
            if task.status != 'awaiting_confirmation' or not task.excess_orders:
                raise ValueError('当前任务没有待确认的超额订单')
            task.status = 'trimming'
            task.message = '已确认，正在后台取消超额订单...'
            self._persist(task)
            task.thread = threading.Thread(target=self._trim_in_background, args=(task,), daemon=True)
            task.thread.start()

    def _trim_in_background(self, task):
        api = BusAPI(task.config)
        try:
            self._trim_excess(task, api)
            api.send_notification('超额订单处理完成', task.message)
        except Exception as e:
            task.status = 'needs_attention'
            task.message = f'取消超额订单时发生异常: {e}'
            self._persist(task)
        finally:
            api.close()

    def get_all_tasks(self):
        """获取所有任务"""
        with self.lock:
            return [{
                'task_id': task.task_id,
                'schedule_id': task.schedule_id,
                'seat_priorities': task.seat_priorities,
                'bus_id': task.bus_id,
                'bus_info': {
                    'origin_address': task.bus_info.get('origin_address', ''),
                    'end_address': task.bus_info.get('end_address', ''),
                    'origin_time': task.bus_info.get('origin_time', ''),
                    'date': task.bus_info.get('date', ''),
                    'type': task.bus_info.get('type')
                },
                'status': task.status,
                'message': task.message,
                'created_at': task.created_at.strftime('%Y-%m-%d %H:%M:%S'),
                'start_time': task.start_time.strftime('%Y-%m-%d %H:%M:%S') if task.start_time else '',
                'reserved_seats': task.reserved_seats,
                'uncertain_seats': task.uncertain_seats,
                'overbooked': task.overbooked,
                'auto_cancel_excess': task.auto_cancel_excess,
                'new_orders': task.new_orders,
                'kept_orders': task.kept_orders,
                'excess_orders': task.excess_orders,
                'cancelled_orders': task.cancelled_orders,
                'cancellation_unknown': task.cancellation_unknown,
                'reconciliation_error': task.reconciliation_error,
                'reservation_error': task.reservation_error,
                'timings': task.timing_snapshot(),
                'target_count': task.target_count,
                'require_adjacent': task.require_adjacent,
                'current_pair': task.current_pair,
                'adjacent_pair': task.adjacent_pair
            } for task in sorted(self.tasks.values(), key=lambda t: t.created_at, reverse=True)]

    def delete_task(self, task_id):
        """删除任务"""
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise ValueError('任务不存在')
            if task.status in ACTIVE_STATUSES:
                raise ValueError('执行中的任务不能删除，请先取消并等待结束')
            self.store.delete_many([task_id])
            del self.tasks[task_id]

    def delete_expired_tasks(self):
        """清理过期任务和已结束的重复预约。"""
        now = bus_now()
        with self.lock:
            expired = []
            for task in self.tasks.values():
                if task.status not in TERMINAL_STATUSES or (task.thread and task.thread.is_alive()):
                    continue
                try:
                    departure = datetime.fromisoformat(f"{task.bus_info.get('date', '')} {task.bus_info.get('origin_time', '')}")
                except ValueError:
                    continue
                if departure.tzinfo is None and departure <= now:
                    expired.append(task.task_id)
            # 尚可恢复的子任务仍可能依赖停止标记，等它们结束再移除规则。
            stopping_schedules = {t.schedule_id for t in self.tasks.values() if t.schedule_id and (
                (t.status in {'pending', 'waiting', 'resolving'} and not t.attempted_seats)
                or (t.thread and t.thread.is_alive()))}
            ended_schedules = [sid for sid, rule in self.schedules.items()
                               if rule['status'] == 'completed'
                               or (rule['status'] == 'stopped' and sid not in stopping_schedules)]
            if expired or ended_schedules:
                self.store.delete_many(expired, ended_schedules)
                for task_id in expired:
                    del self.tasks[task_id]
                for schedule_id in ended_schedules:
                    del self.schedules[schedule_id]
            return len(expired), len(ended_schedules)

    def cancel_task(self, task_id):
        """取消任务"""
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise ValueError('任务不存在')
            if task.status in TERMINAL_STATUSES:
                return
            task.stop_flag = True
            task.message = '正在停止任务，已发出的请求仍会完成并需要核对'
            self._persist(task)
