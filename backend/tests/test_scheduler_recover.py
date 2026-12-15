"""T3：看门狗自愈（scheduler.recover）不得误杀正常采集任务。

只验证调度器内存态，不连数据库。
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from app.core.config import Settings
from app.scheduler.engine import CollectorScheduler


def _scheduler(**overrides) -> CollectorScheduler:
    settings = Settings(_env_file=None, **overrides)
    # recover 只操作内存态，不触碰 storage/session/cipher
    return CollectorScheduler(settings, None, None, None)  # type: ignore[arg-type]


class FakeCollector:
    def __init__(self) -> None:
        self.reset_calls = 0

    def reset_executor(self) -> None:
        self.reset_calls += 1


async def _cleanup(*tasks: asyncio.Task[None]) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_recover_keeps_healthy_tasks() -> None:
    """正常执行中的采集任务不得被取消。"""
    scheduler = _scheduler()
    healthy = asyncio.create_task(asyncio.sleep(10))
    scheduler._tasks = {1: healthy}
    scheduler._reset_events = {1: asyncio.Event()}
    now = asyncio.get_running_loop().time()
    scheduler._collect_started_at = {1: now}

    try:
        await scheduler.recover()
        await asyncio.sleep(0)
        assert not healthy.cancelled()
        assert not healthy.done()
    finally:
        await _cleanup(healthy)


async def test_recover_cancels_only_stuck_tasks() -> None:
    """超过阈值仍未结束的采集任务被取消，正常的保留。"""
    scheduler = _scheduler()
    threshold = scheduler.stuck_threshold_s()
    loop = asyncio.get_running_loop()
    stuck = asyncio.create_task(asyncio.sleep(10))
    healthy = asyncio.create_task(asyncio.sleep(10))
    scheduler._tasks = {1: stuck, 2: healthy}
    scheduler._collect_started_at = {1: loop.time() - threshold - 5.0, 2: loop.time()}
    scheduler._reset_events = {1: asyncio.Event(), 2: asyncio.Event()}

    try:
        await scheduler.recover()
        await asyncio.sleep(0)
        assert stuck.cancelled(), "超时任务应被取消"
        assert not healthy.cancelled(), "正常任务不应被取消"
    finally:
        await _cleanup(stuck, healthy)


async def test_recover_resets_executor_and_wakes() -> None:
    """自愈后重置执行器并唤醒实例，保证下一 tick 能重新采集。"""
    scheduler = _scheduler()
    collector = FakeCollector()
    scheduler._collectors = {1: (("sig",), collector)}  # type: ignore[assignment]
    scheduler._reset_events = {1: asyncio.Event(), 2: asyncio.Event()}
    scheduler._tasks = {}

    await scheduler.recover()

    assert collector.reset_calls == 1, "执行器必须重置"
    assert scheduler._reset_events[1].is_set(), "实例应被唤醒重新采集"
    assert scheduler._reset_events[2].is_set()


async def test_recover_restarts_cancelled_instance(monkeypatch) -> None:
    """被取消的任务必须立即重建，否则该实例会永久停止采集。"""
    scheduler = _scheduler()
    loop = asyncio.get_running_loop()
    stuck = asyncio.create_task(asyncio.sleep(10))
    scheduler._tasks = {1: stuck}
    scheduler._collect_started_at = {1: loop.time() - scheduler.stuck_threshold_s() - 1.0}
    scheduler._reset_events = {1: asyncio.Event()}
    scheduler._records = {1: object()}  # type: ignore[assignment]

    async def fake_run(inst) -> None:
        await asyncio.sleep(10)

    monkeypatch.setattr(scheduler, "_run_instance", fake_run)
    try:
        await scheduler.recover()
        await asyncio.sleep(0)
        rebuilt = scheduler._tasks.get(1)
        assert rebuilt is not None, "被取消的实例必须重建采集任务"
        assert rebuilt is not stuck
        assert not rebuilt.done()
    finally:
        await _cleanup(stuck, *list(scheduler._tasks.values()))


async def test_recover_logs_counts(caplog: pytest.LogCaptureFixture) -> None:
    """日志需体现保留/取消数量，便于现场判断是否误杀。"""
    scheduler = _scheduler()
    loop = asyncio.get_running_loop()
    stuck = asyncio.create_task(asyncio.sleep(10))
    healthy = asyncio.create_task(asyncio.sleep(10))
    scheduler._tasks = {1: stuck, 2: healthy}
    scheduler._collect_started_at = {
        1: loop.time() - scheduler.stuck_threshold_s() - 1.0,
        2: loop.time(),
    }
    scheduler._reset_events = {}

    try:
        with caplog.at_level(logging.WARNING, logger="app.scheduler.engine"):
            await scheduler.recover()
        text = caplog.text
        assert "保留 1 个" in text
        assert "取消 1 个" in text
    finally:
        await _cleanup(stuck, healthy)
