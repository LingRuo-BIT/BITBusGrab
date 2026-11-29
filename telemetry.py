"""Task-scoped timings; record in memory so measurement does not block requests."""
import time
from contextlib import contextmanager
from contextvars import ContextVar


current_task = ContextVar('reservation_task', default=None)


@contextmanager
def timed(task, stage, **fields):
    token = current_task.set(task)
    started = time.perf_counter()
    try:
        yield
    finally:
        try:
            task.record_timing(stage, (time.perf_counter() - started) * 1000, **fields)
        finally:
            current_task.reset(token)
