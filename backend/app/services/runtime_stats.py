"""v2.7：进程内运行态统计，供 /api/health 展示执行器与日志队列状态。"""

from __future__ import annotations

import logging
import logging.handlers
from typing import Any

_executors: dict[str, Any] = {}
_last_stage_timings: dict[str, float] = {}


def register_executor(name: str, executor: Any) -> None:
    _executors[name] = executor


def unregister_executor(name: str) -> None:
    _executors.pop(name, None)


def executor_snapshot() -> list[dict[str, Any]]:
    """返回各采集执行器的活跃线程数与排队任务数。"""
    items: list[dict[str, Any]] = []
    for name, executor in list(_executors.items()):
        work_queue = getattr(executor, "_work_queue", None)
        threads = getattr(executor, "_threads", ()) or ()
        items.append(
            {
                "name": name,
                "active": sum(1 for thread in threads if thread.is_alive()),
                "queued": int(work_queue.qsize()) if work_queue is not None else 0,
            }
        )
    return items


def log_queue_size() -> dict[str, int]:
    """当前日志队列积压与容量；未启用异步日志时返回 0。"""
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.handlers.QueueHandler):
            queue = handler.queue
            return {"size": int(queue.qsize()), "max_size": int(queue.maxsize or 0)}
    return {"size": 0, "max_size": 0}


def set_last_stage_timings(timings: dict[str, float]) -> None:
    global _last_stage_timings
    _last_stage_timings = {key: round(float(value), 3) for key, value in timings.items()}


def last_stage_timings() -> dict[str, float]:
    return dict(_last_stage_timings)
