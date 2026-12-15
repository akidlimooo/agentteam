"""T2：维护循环拆任务 + 持续心跳。

不连数据库，全部使用 fake state：验证长任务期间心跳不断、单任务失败不影响其它任务、
启动后首轮不立即执行聚合/备份、同一任务并发触发只执行一次。
"""

from __future__ import annotations

import asyncio

from app.services.maintenance import MaintenanceRunner


class FakeWatchdog:
    def __init__(self) -> None:
        self.beats: list[float] = []

    def beat(self, name: str) -> None:
        assert name == "maintenance"
        self.beats.append(asyncio.get_running_loop().time())


class FakeState:
    def __init__(self) -> None:
        self.watchdog = FakeWatchdog()


async def _wait_until(predicate, timeout: float = 1.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("等待条件超时")


async def test_heartbeat_beats_during_long_job() -> None:
    """聚合任务长时间阻塞期间，心跳仍需按固定间隔上报。"""
    state = FakeState()
    started = asyncio.Event()
    release = asyncio.Event()

    async def long_job() -> None:
        started.set()
        await release.wait()

    runner = MaintenanceRunner(
        state,
        aggregate_job=long_job,
        backup_job=None,
        heartbeat_interval_s=0.01,
        aggregate_interval_s=60.0,
        backup_interval_s=60.0,
        maintenance_startup_delay_s=0.0,
        backup_startup_delay_s=60.0,
        aggregate_timeout_s=30.0,
    )
    runner.start()
    try:
        await asyncio.wait_for(started.wait(), timeout=1.0)
        first = len(state.watchdog.beats)
        await asyncio.sleep(0.15)
        assert len(state.watchdog.beats) - first >= 5, "长任务期间心跳中断"
    finally:
        release.set()
        await runner.stop()


async def test_job_failure_does_not_stop_loop() -> None:
    """单任务抛异常后，其它任务与心跳继续运行。"""
    state = FakeState()
    backup_calls: list[int] = []

    async def broken_job() -> None:
        raise RuntimeError("聚合失败")

    async def backup_job() -> None:
        backup_calls.append(1)

    runner = MaintenanceRunner(
        state,
        aggregate_job=broken_job,
        backup_job=backup_job,
        heartbeat_interval_s=0.01,
        aggregate_interval_s=0.01,
        backup_interval_s=0.01,
        maintenance_startup_delay_s=0.0,
        backup_startup_delay_s=0.0,
        aggregate_timeout_s=5.0,
    )
    runner.start()
    try:
        await _wait_until(lambda: len(backup_calls) >= 2 and len(state.watchdog.beats) >= 2)
    finally:
        await runner.stop()


async def test_job_timeout_does_not_stop_loop() -> None:
    """单任务超时只记录并跳过，不退出循环。"""
    state = FakeState()

    async def hanging_job() -> None:
        await asyncio.sleep(10)

    runner = MaintenanceRunner(
        state,
        aggregate_job=hanging_job,
        backup_job=None,
        heartbeat_interval_s=0.01,
        aggregate_interval_s=60.0,
        backup_interval_s=60.0,
        maintenance_startup_delay_s=0.0,
        backup_startup_delay_s=60.0,
        aggregate_timeout_s=0.02,
    )
    runner.start()
    try:
        await asyncio.sleep(0.12)
        assert len(state.watchdog.beats) >= 3
        assert runner.running
    finally:
        await runner.stop()


async def test_first_aggregate_deferred_after_startup() -> None:
    """启动后聚合任务在延迟窗口内不触发。"""
    state = FakeState()
    calls: list[float] = []

    async def aggregate_job() -> None:
        calls.append(asyncio.get_running_loop().time())

    runner = MaintenanceRunner(
        state,
        aggregate_job=aggregate_job,
        backup_job=None,
        heartbeat_interval_s=0.01,
        aggregate_interval_s=60.0,
        backup_interval_s=60.0,
        maintenance_startup_delay_s=0.08,
        backup_startup_delay_s=60.0,
        aggregate_timeout_s=5.0,
    )
    runner.start()
    started_at = asyncio.get_running_loop().time()
    try:
        await asyncio.sleep(0.04)
        assert calls == [], "启动延迟内不应执行聚合"
        await _wait_until(lambda: bool(calls))
        assert calls[0] - started_at >= 0.07
    finally:
        await runner.stop()


async def test_first_backup_deferred_after_startup() -> None:
    """启动后自动备份在延迟窗口内不触发。"""
    state = FakeState()
    calls: list[float] = []

    async def backup_job() -> None:
        calls.append(asyncio.get_running_loop().time())

    runner = MaintenanceRunner(
        state,
        aggregate_job=None,
        backup_job=backup_job,
        heartbeat_interval_s=0.01,
        aggregate_interval_s=60.0,
        backup_interval_s=60.0,
        maintenance_startup_delay_s=60.0,
        backup_startup_delay_s=0.08,
        aggregate_timeout_s=5.0,
    )
    runner.start()
    started_at = asyncio.get_running_loop().time()
    try:
        await asyncio.sleep(0.04)
        assert calls == [], "启动延迟内不应执行备份"
        await _wait_until(lambda: bool(calls))
        assert calls[0] - started_at >= 0.07
    finally:
        await runner.stop()


async def test_jobs_single_flight() -> None:
    """同一任务并发触发时只执行一次。"""
    state = FakeState()
    entered = asyncio.Event()
    release = asyncio.Event()
    calls: list[int] = []

    async def aggregate_job() -> None:
        calls.append(1)
        entered.set()
        await release.wait()

    runner = MaintenanceRunner(
        state,
        aggregate_job=aggregate_job,
        backup_job=None,
        heartbeat_interval_s=60.0,
        aggregate_interval_s=60.0,
        backup_interval_s=60.0,
        maintenance_startup_delay_s=60.0,
        backup_startup_delay_s=60.0,
        aggregate_timeout_s=10.0,
    )
    first = asyncio.create_task(runner.aggregate_once())
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    second = await runner.aggregate_once()
    release.set()
    assert await first is True
    assert second is False
    assert len(calls) == 1
