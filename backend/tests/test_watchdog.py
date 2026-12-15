"""v2.7：单机看门狗——秒级感知、组件自愈、超时重启。"""

from __future__ import annotations

import asyncio
import time

from app.services.watchdog import EXIT_CODE, Watchdog


class FakeScheduler:
    def __init__(self) -> None:
        self.recovered = 0

    async def recover(self) -> None:
        self.recovered += 1


class FakeStorage:
    def __init__(self, hang: bool = False) -> None:
        self.flushed = 0
        self.hang = hang

    async def flush(self) -> None:
        self.flushed += 1
        if self.hang:
            await asyncio.sleep(10)


class FakeLag:
    def __init__(self, max_ms: float = 0.0) -> None:
        self.max_ms = max_ms

    def stats(self) -> dict[str, float]:
        return {"avg_ms": self.max_ms, "max_ms": self.max_ms, "samples": 1}


class FakeState:
    def __init__(self, storage: FakeStorage | None = None, max_ms: float = 0.0) -> None:
        self.scheduler = FakeScheduler()
        self.storage = storage or FakeStorage()
        self.loop_lag = FakeLag(max_ms)


def _watchdog(state, now: list[float], exits: list[int], **kwargs) -> Watchdog:
    """构造看门狗。

    原有用例验证“一次超时即自愈”的时序，因此默认 miss_threshold=1 保持原语义；
    连续缺失阈值（=2）的行为由 test_sustained_missing_required_before_heal 覆盖。
    """
    kwargs.setdefault("miss_threshold", 1)
    return Watchdog(
        state,
        heartbeat_timeout_s=5.0,
        grace_s=10.0,
        exit_func=exits.append,
        clock=lambda: now[0],
        **kwargs,
    )


async def test_heartbeat_timeout_triggers_exit() -> None:
    state = FakeState()
    now = [0.0]
    exits: list[int] = []
    wd = _watchdog(state, now, exits)
    wd.register("scheduler")

    now[0] = 6.0
    assert await wd.check_once() is False  # 先组件级自愈
    assert state.scheduler.recovered == 1
    assert exits == []

    now[0] = 20.0
    assert await wd.check_once() is True
    assert exits == [EXIT_CODE]
    assert state.storage.flushed == 1


async def test_healthy_heartbeat_no_exit() -> None:
    state = FakeState()
    now = [0.0]
    exits: list[int] = []
    wd = _watchdog(state, now, exits)
    wd.register("scheduler")

    now[0] = 1.0
    assert await wd.check_once() is False
    wd.beat("scheduler")
    now[0] = 2.0
    assert await wd.check_once() is False
    assert exits == []


async def test_self_heal_then_recover_cancels_exit() -> None:
    state = FakeState()
    now = [0.0]
    exits: list[int] = []
    wd = _watchdog(state, now, exits)
    wd.register("storage")

    now[0] = 6.0
    await wd.check_once()  # 进入不健康，触发自愈

    wd.beat("storage")  # 自愈生效
    now[0] = 8.0
    assert await wd.check_once() is False

    now[0] = 30.0
    wd.beat("storage")
    assert await wd.check_once() is False
    assert exits == []


async def test_loop_lag_triggers_restart() -> None:
    state = FakeState(max_ms=9000.0)
    now = [0.0]
    exits: list[int] = []
    wd = _watchdog(state, now, exits, loop_lag_limit_ms=5000.0)
    wd.register("scheduler")
    wd.beat("scheduler")

    now[0] = 1.0
    assert await wd.check_once() is False
    now[0] = 20.0
    assert await wd.check_once() is True
    assert exits == [EXIT_CODE]


async def test_flush_timeout_does_not_block_exit() -> None:
    state = FakeState(storage=FakeStorage(hang=True))
    now = [0.0]
    exits: list[int] = []
    wd = _watchdog(state, now, exits, flush_timeout_s=0.05)
    wd.register("scheduler")

    now[0] = 6.0
    await wd.check_once()
    now[0] = 20.0
    started = time.monotonic()
    assert await wd.check_once() is True
    assert time.monotonic() - started < 1.0
    assert exits == [EXIT_CODE]


def test_unregistered_component_not_checked() -> None:
    """未启动的组件不注册心跳，不能误触发重启。"""
    state = FakeState()
    now = [0.0]
    exits: list[int] = []
    wd = _watchdog(state, now, exits)
    wd.register("storage")

    now[0] = 100.0
    wd.beat("storage")
    assert wd.heartbeat_missing() == []


def test_notify_skipped_without_socket(monkeypatch) -> None:
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    wd = Watchdog(FakeState(), exit_func=lambda code: None)
    wd.notify("READY=1")  # 不抛异常即可


async def test_sustained_missing_required_before_heal() -> None:
    """T1：连续缺失 1 次只记录，连续 2 次才进入自愈。"""
    state = FakeState()
    now = [0.0]
    exits: list[int] = []
    wd = _watchdog(state, now, exits, miss_threshold=2)
    wd.register("maintenance")

    now[0] = 6.0  # 第 1 次缺失
    assert await wd.check_once() is False
    assert state.scheduler.recovered == 0
    assert wd.unhealthy_since is None

    now[0] = 11.0  # 第 2 次缺失 -> 触发组件级自愈
    assert await wd.check_once() is False
    assert state.scheduler.recovered == 1
    assert wd.unhealthy_since == 11.0
    assert exits == []


async def test_miss_counter_resets_on_beat() -> None:
    """T1：心跳恢复后连续缺失计数清零。"""
    state = FakeState()
    now = [0.0]
    exits: list[int] = []
    wd = _watchdog(state, now, exits, miss_threshold=2)
    wd.register("maintenance")

    now[0] = 6.0
    await wd.check_once()  # 计数 1
    wd.beat("maintenance")
    now[0] = 7.0
    assert await wd.check_once() is False  # 恢复，计数清零
    assert state.scheduler.recovered == 0

    now[0] = 13.0
    await wd.check_once()  # 计数 1，仍不触发自愈
    assert state.scheduler.recovered == 0
    now[0] = 14.0
    await wd.check_once()  # 连续第 2 次 -> 自愈
    assert state.scheduler.recovered == 1


async def test_loop_lag_requires_consecutive_samples() -> None:
    """T1：事件循环阻塞同样要求连续 2 次采样才自愈，避免单次抖动杀进程。"""
    state = FakeState(max_ms=9000.0)
    now = [0.0]
    exits: list[int] = []
    wd = _watchdog(state, now, exits, miss_threshold=2, loop_lag_limit_ms=5000.0)
    wd.register("scheduler")
    wd.beat("scheduler")

    now[0] = 1.0
    assert await wd.check_once() is False
    assert state.scheduler.recovered == 0

    now[0] = 6.0
    assert await wd.check_once() is False
    assert state.scheduler.recovered == 1
    assert exits == []

