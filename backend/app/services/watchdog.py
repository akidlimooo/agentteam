"""v2.7：单机进程级自愈看门狗。

每 5 秒检查一次：后台循环心跳是否超时、事件循环是否长时间阻塞。
发现异常先做组件级自愈（取消挂死采集、重建执行器）；宽限期后仍未恢复，
限时落盘后以退出码 3 结束进程，交由 systemd 拉起。

3.0：超时阈值提高到 150s（>= 2 倍最长心跳周期），并要求连续缺失 2 次才认定不健康，
避免“维护循环 60s 报一次心跳、看门狗 30s 判超时”导致的必然循环重启。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

CHECK_INTERVAL_S = 5.0
HEARTBEAT_TIMEOUT_S = 150.0
MISS_THRESHOLD = 2
SELF_HEAL_GRACE_S = 10.0
FLUSH_TIMEOUT_S = 5.0
LOOP_LAG_LIMIT_MS = 5000.0
EXIT_CODE = 3


def validate_heartbeat_periods(periods: dict[str, float], timeout_s: float) -> None:
    """校验看门狗超时阈值与各心跳周期的契约。

    要求 ``timeout_s >= 2 * max(periods)``：任一组件相邻两次心跳之间至少有一次检查机会，
    否则正常运行的组件也会被判超时。
    """
    if not periods:
        return
    longest_name, longest = max(periods.items(), key=lambda item: item[1])
    if timeout_s < 2 * longest:
        raise ValueError(
            f"看门狗心跳超时 {timeout_s}s 过短：至少需要 {2 * longest:.0f}s"
            f"（{longest_name} 周期 {longest:.0f}s 的 2 倍）"
        )


class Watchdog:
    def __init__(
        self,
        state: Any,
        *,
        interval_s: float = CHECK_INTERVAL_S,
        heartbeat_timeout_s: float = HEARTBEAT_TIMEOUT_S,
        miss_threshold: int = MISS_THRESHOLD,
        grace_s: float = SELF_HEAL_GRACE_S,
        flush_timeout_s: float = FLUSH_TIMEOUT_S,
        loop_lag_limit_ms: float = LOOP_LAG_LIMIT_MS,
        exit_func: Callable[[int], None] = os._exit,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.state = state
        self.interval_s = interval_s
        self.heartbeat_timeout_s = heartbeat_timeout_s
        self.miss_threshold = max(1, int(miss_threshold))
        self.grace_s = grace_s
        self.flush_timeout_s = flush_timeout_s
        self.loop_lag_limit_ms = loop_lag_limit_ms
        self._exit = exit_func
        self._clock = clock
        self._beats: dict[str, float] = {}
        self._miss_count = 0
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self.unhealthy_since: float | None = None

    # ---- 心跳 ----
    def register(self, name: str) -> None:
        self._beats[name] = self._clock()

    def beat(self, name: str) -> None:
        self._beats[name] = self._clock()

    def heartbeat_missing(self) -> list[str]:
        now = self._clock()
        return [
            name
            for name, last in self._beats.items()
            if now - last > self.heartbeat_timeout_s
        ]

    def loop_lag_ms(self) -> float:
        sampler = getattr(self.state, "loop_lag", None)
        if sampler is None:
            return 0.0
        with contextlib.suppress(Exception):
            return float(sampler.stats().get("max_ms", 0.0))
        return 0.0

    # ---- 检查与恢复 ----
    async def check_once(self) -> bool:
        """返回 True 表示已触发进程退出（测试便于断言）。"""
        missing = self.heartbeat_missing()
        lag = self.loop_lag_ms()
        if not missing and lag <= self.loop_lag_limit_ms:
            self._miss_count = 0
            self.unhealthy_since = None
            return False

        reason = f"心跳超时 {missing}" if missing else f"事件循环阻塞 {lag:.0f}ms"
        # 3.0：连续 N 次异常才认定不健康，单次抖动只记录
        self._miss_count += 1
        if self._miss_count < self.miss_threshold:
            logger.warning(
                "看门狗：疑似异常（连续 %d/%d 次）：%s", self._miss_count, self.miss_threshold, reason
            )
            return False

        now = self._clock()
        if self.unhealthy_since is None:
            self.unhealthy_since = now
            logger.error("看门狗：%s，开始组件级自愈", reason)
            await self._self_heal()
            return False
        if now - self.unhealthy_since < self.grace_s:
            return False

        logger.error("看门狗：组件级自愈 %.0f 秒未恢复，重启进程", now - self.unhealthy_since)
        await self._flush()
        self._exit(EXIT_CODE)
        return True

    async def _self_heal(self) -> None:
        scheduler = getattr(self.state, "scheduler", None)
        recover = getattr(scheduler, "recover", None)
        if recover is None:
            return
        with contextlib.suppress(Exception):
            result = recover()
            if asyncio.iscoroutine(result):
                await result

    async def _flush(self) -> None:
        storage = getattr(self.state, "storage", None)
        flush = getattr(storage, "flush", None)
        if flush is None:
            return
        with contextlib.suppress(Exception):
            await asyncio.wait_for(flush(), timeout=self.flush_timeout_s)

    # ---- systemd 集成 ----
    def notify(self, message: str) -> None:
        address = os.environ.get("NOTIFY_SOCKET")
        if not address:
            return
        if address.startswith("@"):
            address = "\0" + address[1:]
        with contextlib.suppress(OSError, ValueError):
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.sendto(message.encode(), address)

    async def run(self) -> None:
        self._running = True
        self.notify("READY=1")
        try:
            while self._running:
                await asyncio.sleep(self.interval_s)
                self.notify("WATCHDOG=1")
                await self.check_once()
        except asyncio.CancelledError:
            raise

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None
