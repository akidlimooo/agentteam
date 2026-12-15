"""v2.7：健康看护——把指标越阈值的站内告警改写为系统日志。

每 30s 读取健康指标与实例采集状态：
- 同一规则连续命中达到阈值次数后，记一条 WARNING（不重复刷屏）；
- 恢复正常连续若干次后，记一条 INFO；
- 只写日志（Linux 下 journalctl 可查），不建表、不落库、不提供接口。
"""

from __future__ import annotations

import logging
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy import text

from app.services.health import collect_health

logger = logging.getLogger(__name__)

WATCH_INTERVAL_S = 30.0

LOOP_LAG_MS = 1000.0
LOOP_LAG_STREAK = 3
MEMORY_RSS_MB = 4096.0
MEMORY_GROWTH_RATIO = 0.3
MEMORY_WINDOW_S = 600.0
POOL_USAGE_RATIO = 0.9
POOL_STREAK = 3
BUFFER_ROWS = 50000.0
BUFFER_STREAK = 2
COLLECT_STALL_FACTOR = 3.0
RECOVER_STREAK = 3
WRITE_ERROR_WINDOW_S = 300.0


class HealthWatch:
    def __init__(
        self,
        state: Any,
        metrics_provider: Callable[[], dict[str, Any]] | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.state = state
        self._provider = metrics_provider or (lambda: collect_health(state))
        self._clock = clock
        self._streaks: dict[str, int] = {}
        self._recover: dict[str, int] = {}
        self._active: dict[str, dict[str, Any]] = {}
        self._memory_history: deque[tuple[float, float]] = deque(maxlen=120)
        self._write_error_history: deque[tuple[float, int]] = deque(maxlen=600)

    async def run_once(self) -> list[str]:
        metrics = self._provider()
        async with self.state.session_factory() as session:
            stall = await self._collect_stall(session)
        current = self._evaluate(metrics, stall)
        self._flush(current)
        return list(current)

    async def _collect_stall(self, session: Any) -> dict[str, Any]:
        row = (
            await session.execute(
                text(
                    """
                    SELECT count(*) AS total,
                           max(s.last_success_at) AS last_success,
                           max(s.current_interval_s) AS interval
                    FROM instances i
                    LEFT JOIN instance_status s ON s.instance_id = i.id
                    WHERE i.enabled = TRUE
                    """
                )
            )
        ).mappings().first()
        total = int(row["total"] or 0) if row else 0
        if total == 0:
            return {"stalled": False, "total": 0}
        interval = int(row["interval"] or 5)
        limit_s = interval * COLLECT_STALL_FACTOR
        last_success = row["last_success"] if row else None
        now = datetime.now(timezone.utc)
        started_at = getattr(self.state, "started_at", None)
        process_age = now.timestamp() - float(started_at) if started_at else None
        # 成功时间早于进程启动，等同于“本进程尚未成功采集”：仍需预热窗口
        success_in_process = bool(
            last_success is not None
            and (process_age is None or last_success.timestamp() >= float(started_at))
        )
        if not success_in_process:
            if process_age is not None and process_age < limit_s + 60:
                return {"stalled": False, "total": total, "warming_up": True}
            return {"stalled": True, "total": total, "age_s": None, "limit_s": limit_s}
        age_s = (now - last_success).total_seconds()
        return {
            "stalled": age_s > limit_s,
            "total": total,
            "age_s": round(age_s, 1),
            "limit_s": limit_s,
        }

    def _evaluate(
        self, metrics: dict[str, Any], stall: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        now = self._clock()
        current: dict[str, dict[str, Any]] = {}

        lag = float(metrics.get("event_loop_lag_ms", {}).get("max_ms", 0.0) or 0.0)
        if lag > LOOP_LAG_MS:
            current["event_loop_lag_high"] = {
                "level": "critical",
                "title": "事件循环延迟过高",
                "message": f"事件循环延迟 {lag:.0f}ms 超过阈值 {LOOP_LAG_MS:.0f}ms，接口可能出现超时",
                "streak": LOOP_LAG_STREAK,
            }

        rss = metrics.get("memory_rss_mb")
        if rss:
            self._memory_history.append((now, float(rss)))
            while self._memory_history and now - self._memory_history[0][0] > MEMORY_WINDOW_S:
                self._memory_history.popleft()
            if float(rss) > MEMORY_RSS_MB:
                current["memory_rss_high"] = {
                    "level": "critical",
                    "title": "进程内存占用过高",
                    "message": f"进程 RSS {float(rss):.0f}MB 超过阈值 {MEMORY_RSS_MB:.0f}MB",
                    "streak": 1,
                }
            elif len(self._memory_history) >= 2:
                baseline = self._memory_history[0][1]
                if baseline > 0:
                    ratio = (float(rss) - baseline) / baseline
                    if ratio > MEMORY_GROWTH_RATIO:
                        # 文案按真实样本跨度输出，避免固定“10 分钟”误导判断
                        span_s = max(self._memory_history[-1][0] - self._memory_history[0][0], 0.0)
                        window = (
                            f"最近 {span_s / 60:.0f} 分钟内"
                            if span_s >= 60
                            else f"最近 {span_s:.0f} 秒内"
                        )
                        current["memory_growth_fast"] = {
                            "level": "warning",
                            "title": "进程内存增长过快",
                            "message": f"{window} RSS 从 {baseline:.0f}MB 增长到 "
                            f"{float(rss):.0f}MB（{ratio:.0%}）",
                            "streak": 1,
                        }

        pool = metrics.get("db_pool", {}).get("asyncpg", {}) or {}
        size = float(pool.get("size", 0) or 0)
        max_size = float(pool.get("max_size", 0) or 0)
        usage = size / max_size if max_size > 0 else 0.0
        if usage >= POOL_USAGE_RATIO:
            current["db_pool_saturated"] = {
                "level": "critical",
                "title": "数据库连接池接近打满",
                "message": f"写入连接池已使用 {size:.0f}/{max_size:.0f}（{usage:.0%}），"
                "继续增长将导致请求排队",
                "streak": POOL_STREAK,
            }

        buffered = int(metrics.get("storage", {}).get("buffered_rows", 0) or 0)
        if buffered > BUFFER_ROWS:
            current["storage_buffer_backlog"] = {
                "level": "warning",
                "title": "写入缓冲积压",
                "message": f"待写入缓冲 {buffered} 行，超过阈值 {BUFFER_ROWS:.0f} 行",
                "streak": BUFFER_STREAK,
            }

        if stall.get("stalled"):
            current["collection_stalled"] = {
                "level": "critical",
                "title": "采集整体停滞",
                "message": (
                    "全部实例最近成功采集时间超过 "
                    f"{stall.get('limit_s')}s（无成功采集或采集失败持续）"
                ),
                "streak": 1,
            }

        write_errors = int(metrics.get("storage", {}).get("write_errors", 0) or 0)
        self._write_error_history.append((now, write_errors))
        while (
            self._write_error_history
            and now - self._write_error_history[0][0] > WRITE_ERROR_WINDOW_S
        ):
            self._write_error_history.popleft()
        if (
            len(self._write_error_history) >= 2
            and write_errors > self._write_error_history[0][1]
        ):
            current["storage_write_errors"] = {
                "level": "warning",
                "title": "时序写入出现错误",
                "message": f"最近 {WRITE_ERROR_WINDOW_S:.0f}s 内写入错误从 "
                f"{self._write_error_history[0][1]} 增长到 {write_errors}",
                "streak": 1,
            }
        return current

    def _flush(self, current: dict[str, dict[str, Any]]) -> None:
        """命中规则按连续次数门槛记 WARNING；恢复后记 INFO，均只记一次。"""
        for code, signal in current.items():
            self._streaks[code] = self._streaks.get(code, 0) + 1
            if (
                code not in self._active
                and self._streaks[code] >= int(signal.get("streak", 1))
            ):
                self._active[code] = signal
                self._recover.pop(code, None)
                logger.warning(
                    "健康检查异常 [%s] %s：%s",
                    signal["level"],
                    signal["title"],
                    signal["message"],
                )
        for code in list(self._streaks):
            if code not in current:
                self._streaks[code] = 0

        for code, signal in list(self._active.items()):
            if code in current:
                self._recover.pop(code, None)
                continue
            self._recover[code] = self._recover.get(code, 0) + 1
            if self._recover[code] >= RECOVER_STREAK:
                logger.info(
                    "健康检查恢复 [%s] %s", signal["level"], signal["title"]
                )
                self._active.pop(code, None)
                self._recover.pop(code, None)
