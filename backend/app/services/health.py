"""v2.6：运行时健康指标采集。

提供事件循环延迟采样、进程内存、连接池、写入缓冲、调度器与错误计数，
供 `/api/health` 扩展字段与系统日志健康看护使用。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import statistics
import sys
import time
from collections import deque
from typing import Any

from app.services import runtime_stats

logger = logging.getLogger(__name__)

LOOP_LAG_SAMPLE_INTERVAL_S = 0.5
LOOP_LAG_WINDOW = 60
ERROR_RECORD_WINDOW = 20


class ErrorCounter(logging.Handler):
    """统计进程内 error 及以上日志，保留最近若干条用于健康接口展示。"""

    def __init__(self, capacity: int = ERROR_RECORD_WINDOW) -> None:
        super().__init__(level=logging.ERROR)
        self.count = 0
        self.recent: deque[str] = deque(maxlen=capacity)

    def emit(self, record: logging.LogRecord) -> None:
        self.count += 1
        with contextlib.suppress(Exception):
            self.recent.appendleft(self.format(record)[:500])


class LoopLagSampler:
    """后台采样事件循环延迟：每 0.5s 唤醒一次，记录实际等待与期望间隔之差。"""

    def __init__(self, interval: float = LOOP_LAG_SAMPLE_INTERVAL_S) -> None:
        self.interval = interval
        self._lags: deque[float] = deque(maxlen=LOOP_LAG_WINDOW)
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self.error_counter = ErrorCounter()

    def start(self) -> None:
        if self._task is not None:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logging.getLogger().addHandler(self.error_counter)

    async def stop(self) -> None:
        self._running = False
        with contextlib.suppress(ValueError):
            logging.getLogger().removeHandler(self.error_counter)
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        loop = asyncio.get_running_loop()
        while self._running:
            started = loop.time()
            await asyncio.sleep(self.interval)
            self._lags.append(
                max((loop.time() - started - self.interval) * 1000, 0.0)
            )

    def stats(self) -> dict[str, float | int]:
        if not self._lags:
            return {"avg_ms": 0.0, "max_ms": 0.0, "samples": 0}
        return {
            "avg_ms": round(statistics.fmean(self._lags), 2),
            "max_ms": round(max(self._lags), 2),
            "samples": len(self._lags),
        }


def memory_rss_mb() -> float | None:
    """当前进程 RSS（MB）；取不到时返回 None（不影响健康接口）。"""
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/self/status", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("VmRSS:"):
                        return round(int(line.split()[1]) / 1024, 1)
        except OSError:
            return None
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _Counters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _Counters()
            counters.cb = ctypes.sizeof(_Counters)
            kernel32 = ctypes.WinDLL("kernel32.dll")
            psapi = ctypes.WinDLL("psapi.dll")
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_Counters),
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            if psapi.GetProcessMemoryInfo(
                kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
            ):
                return round(counters.WorkingSetSize / 1048576, 1)
        except Exception:  # noqa: BLE001 - 指标不可用不影响健康接口
            return None
    return None


def _asyncpg_pool_stats(pool: Any) -> dict[str, int]:
    if pool is None:
        return {"size": 0, "idle": 0, "max_size": 0}
    with contextlib.suppress(Exception):
        return {
            "size": int(pool.get_size()),
            "idle": int(pool.get_idle_size()),
            "max_size": int(pool.get_max_size()),
        }
    return {"size": 0, "idle": 0, "max_size": 0}


def _sqlalchemy_pool_stats(engine: Any) -> dict[str, int]:
    pool = getattr(engine, "pool", None)
    if pool is None:
        return {"checked_out": 0, "checked_in": 0, "overflow": 0}
    stats: dict[str, int] = {}
    with contextlib.suppress(Exception):
        stats["checked_out"] = int(pool.checkedout())
    with contextlib.suppress(Exception):
        stats["checked_in"] = int(pool.checkedin())
    with contextlib.suppress(Exception):
        stats["overflow"] = max(int(pool.overflow()), 0)
    return {
        "checked_out": stats.get("checked_out", 0),
        "checked_in": stats.get("checked_in", 0),
        "overflow": stats.get("overflow", 0),
    }


def collect_health(state: Any) -> dict[str, Any]:
    """汇总当前运行时健康指标，全部为可 JSON 序列化的基础类型。"""
    started_at = getattr(state, "started_at", None)
    uptime_s = round(time.time() - started_at, 1) if started_at else 0.0

    sampler = getattr(state, "loop_lag", None)
    lag = sampler.stats() if sampler is not None else {"avg_ms": 0.0, "max_ms": 0.0, "samples": 0}
    errors = {"count": 0, "recent": []}
    if sampler is not None:
        errors = {
            "count": int(sampler.error_counter.count),
            "recent": list(sampler.error_counter.recent)[:5],
        }

    storage = getattr(state, "storage", None)
    storage_stats = {
        "buffered_rows": int(getattr(storage, "buffered_rows", 0) or 0),
        "rows_written": int(getattr(storage, "rows_written", 0) or 0),
        "write_errors": int(getattr(storage, "write_errors", 0) or 0),
        "overflow_events": int(getattr(storage, "overflow_events", 0) or 0),
    }

    scheduler = getattr(state, "scheduler", None)
    scheduler_stats: dict[str, Any] = {
        "running_tasks": int(scheduler.running_tasks()) if scheduler is not None else 0,
        "queue_timeouts": int(getattr(scheduler, "queue_timeouts", 0) or 0),
        "last_queue_wait_ms": round(
            float(getattr(scheduler, "last_queue_wait_s", 0.0) or 0.0) * 1000, 1
        ),
        "max_queue_wait_ms": round(
            float(getattr(scheduler, "max_queue_wait_s", 0.0) or 0.0) * 1000, 1
        ),
        "last_status_flush_at": (
            scheduler.last_status_flush_at.isoformat()
            if scheduler is not None and getattr(scheduler, "last_status_flush_at", None)
            else None
        ),
    }

    return {
        "uptime_s": uptime_s,
        "event_loop_lag_ms": lag,
        "memory_rss_mb": memory_rss_mb(),
        "db_pool": {
            "asyncpg": _asyncpg_pool_stats(getattr(storage, "pool", None)),
            "sqlalchemy": _sqlalchemy_pool_stats(getattr(state, "engine", None)),
        },
        "storage": storage_stats,
        "scheduler": scheduler_stats,
        "collectors": {"executors": runtime_stats.executor_snapshot()},
        "log_queue": runtime_stats.log_queue_size(),
        "last_stage_timings": runtime_stats.last_stage_timings(),
        "errors": errors,
        "time": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
