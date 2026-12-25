"""采集调度器：每实例一个 asyncio 任务，按对齐的采样间隔采集并写入缓冲。

设计要点（对应开发计划 M0-3 / M1-5）：
- 每实例独立协程，全局 Semaphore 限制并发查询数，单实例慢不拖累全局；
- 采集状态在内存累计、周期性批量落库（避免 200 实例×5s 时状态写入成为瓶颈）；
- 失败记录错误并退避（连续失败 >= 阈值时降频到 failure_backoff_s）；
- 支持手动立即采集与热更新（新增/删除/启停实例后 reload）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.collectors.base import (
    BaseCollector,
    InstanceConn,
    classify_connection_error,
    driver_detail,
)
from app.collectors.registry import build_collector
from app.core.config import Settings
from app.core.crypto import CredentialCipher
from app.core.timeutil import align_to_interval
from app.services.config_repo import InstanceRecord, InstanceRepository, SettingsRepository
from app.services.storage import StorageService

logger = logging.getLogger(__name__)

# 1.3：预期内失败分类（只打一行摘要，不输出整段堆栈）
EXPECTED_FAILURE_KINDS = frozenset(
    {"auth", "permission", "network", "version_unsupported", "unsupported", "config"}
)

CollectorFactory = Callable[[str, InstanceConn, float], BaseCollector]
STATUS_FLUSH_INTERVAL = 2.0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class CollectorScheduler:
    def __init__(
        self,
        settings: Settings,
        storage: StorageService,
        session_factory: async_sessionmaker[AsyncSession],
        cipher: CredentialCipher,
        collector_factory: CollectorFactory = build_collector,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.session_factory = session_factory
        self.cipher = cipher
        self.collector_factory = collector_factory

        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._records: dict[int, InstanceRecord] = {}
        self._reset_events: dict[int, asyncio.Event] = {}
        # 3.0：记录每个实例当前采集的开始时刻，自愈时只取消真正卡死的任务
        self._collect_started_at: dict[int, float] = {}
        self._failures: dict[int, int] = {}
        self._status_pending: dict[int, dict[str, Any]] = {}
        self._last_ts: dict[int, datetime] = {}
        # v2.4：按实例缓存采集器/连接，跨 tick 复用；配置变更或失败时关闭重建
        self._collectors: dict[int, tuple[tuple[Any, ...], BaseCollector]] = {}
        self._running = False
        self._semaphore = asyncio.Semaphore(settings.schedule_concurrency)
        self._interval_cache: tuple[float, int] | None = None
        self._status_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        # v2.6：运行期观测指标（供健康检查/站内告警使用）
        self.last_queue_wait_s = 0.0
        self.max_queue_wait_s = 0.0
        self.queue_timeouts = 0
        self.last_status_flush_at: datetime | None = None

    # ---- 配置读取（带 10s 缓存，避免每实例每 tick 查库） ----
    async def base_interval(self) -> int:
        now = asyncio.get_running_loop().time()
        if self._interval_cache and now - self._interval_cache[0] < 10:
            return self._interval_cache[1]
        async with self.session_factory() as session:
            interval = await SettingsRepository(session).get_int(
                "sample_interval_s", self.settings.default_sample_interval_s
            )
        interval = max(interval, self.settings.min_sample_interval_s)
        self._interval_cache = (now, interval)
        return interval

    def invalidate_config(self) -> None:
        self._interval_cache = None

    # ---- 生命周期 ----
    async def start(self) -> None:
        self._running = True
        # 先预热采样间隔缓存，避免上百个实例协程启动时同时查库造成启动抖动
        await self.base_interval()
        await self.reload()
        self._status_task = asyncio.create_task(self._status_loop())

    async def stop(self) -> None:
        self._running = False
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._reset_events.clear()
        self._collect_started_at.clear()
        for inst_id in list(self._collectors):
            await self._close_collector(inst_id)
        if self._status_task is not None:
            self._status_task.cancel()
            try:
                await self._status_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._status_task = None
        await self._flush_statuses()

    async def reload(self) -> int:
        async with self._lock:
            async with self.session_factory() as session:
                repo = InstanceRepository(session, self.cipher, self.settings)
                instances = await repo.list_instances(enabled_only=True)
                statuses = await repo.status_rows()
            desired = {inst.id: inst for inst in instances}
            for inst_id in list(set(self._tasks) | set(self._collectors)):
                if inst_id not in desired:
                    task = self._tasks.pop(inst_id, None)
                    if task is not None:
                        task.cancel()
                    self._records.pop(inst_id, None)
                    self._reset_events.pop(inst_id, None)
                    self._collect_started_at.pop(inst_id, None)
                    self._failures.pop(inst_id, None)
                    self._status_pending.pop(inst_id, None)
                    await self._close_collector(inst_id)
            for inst_id, inst in desired.items():
                task = self._tasks.get(inst_id)
                previous = self._records.get(inst_id)
                self._records[inst_id] = inst
                changed = task is not None and previous is not None and previous != inst
                if changed:
                    # 实例配置（地址/账号/密码等）已更新：重启协程，避免继续使用旧凭据
                    task.cancel()
                    self._tasks.pop(inst_id)
                    self._failures[inst_id] = 0
                    self._status_pending.pop(inst_id, None)
                    await self._close_collector(inst_id)
                    task = None
                if task is None or task.done():
                    if task is None and not changed:
                        row = statuses.get(inst_id)
                        self._failures[inst_id] = int(row["consecutive_failures"] or 0) if row else 0
                    self._tasks[inst_id] = asyncio.create_task(self._run_instance(inst))
                    self._reset_events[inst_id] = asyncio.Event()
            return len(self._tasks)

    def effective_interval(self, inst: InstanceRecord, default: int) -> int:
        """实例级采样间隔优先；未配置时回退全局默认，并受最小间隔约束。"""
        if inst.sample_interval_s:
            return max(int(inst.sample_interval_s), self.settings.min_sample_interval_s)
        return default

    async def _run_instance(self, inst: InstanceRecord) -> None:
        while self._running and inst.enabled:
            try:
                await self._tick(inst)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001 - 协程异常不能导致采集任务静默退出
                logger.exception(
                    "实例 %s 采集协程异常，1 秒后继续: %s", inst.name, exc
                )
                await asyncio.sleep(1.0)
            watchdog = getattr(self, "watchdog", None)
            if watchdog is not None:
                watchdog.beat("scheduler")

    async def _tick(self, inst: InstanceRecord) -> None:
        interval = self.effective_interval(inst, await self.base_interval())
        failures = self._failures.get(inst.id, 0)
        effective = (
            self.settings.failure_backoff_s
            if failures >= self.settings.failure_threshold
            else interval
        )
        now = _utc_now()
        next_tick = align_to_interval(now, effective)
        if next_tick <= now:
            next_tick = next_tick + timedelta(seconds=effective)
        wait = max((next_tick - now).total_seconds(), 0.0)
        # v2.4：错峰启动，避免同一秒集中采集；偏移不跨过下一个采样点
        wait += self.stagger_offset(inst.id, effective)
        event = self._reset_events.setdefault(inst.id, asyncio.Event())
        try:
            await asyncio.wait_for(event.wait(), timeout=wait)
            event.clear()
            return  # 配置变更，立即重新计算时间点
        except asyncio.TimeoutError:
            pass
        # 3.0：记录真正的采集窗口开始时刻（等待下一个采样点不算卡死）
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        self._collect_started_at[inst.id] = started_at
        try:
            await self._collect(inst, interval)
        finally:
            # 任务被自愈取消并重建时，新任务可能已写入新的开始时刻，不能误删
            if self._collect_started_at.get(inst.id) == started_at:
                self._collect_started_at.pop(inst.id, None)

    def _instance_signature(self, inst: InstanceRecord) -> tuple[Any, ...]:
        """采集器复用签名：连接参数变化（含凭据轮换）时需重建连接。"""
        return (
            inst.db_type,
            inst.host,
            inst.port,
            inst.database_name,
            inst.username,
            inst.password,
            self.settings.collect_timeout_s,
        )

    async def _close_collector(self, instance_id: int) -> None:
        entry = self._collectors.pop(instance_id, None)
        if entry is None:
            return
        try:
            await entry[1].close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响后续重建
            pass

    async def _get_collector(self, inst: InstanceRecord) -> BaseCollector:
        signature = self._instance_signature(inst)
        cached = self._collectors.get(inst.id)
        if cached is not None and cached[0] == signature:
            return cached[1]
        if cached is not None:
            await self._close_collector(inst.id)
        collector = self.collector_factory(
            inst.db_type,
            InstanceConn(
                host=inst.host,
                port=inst.port,
                database=inst.database_name,
                username=inst.username,
                password=inst.password,
            ),
            self.settings.collect_timeout_s,
        )
        # v2.4：可选指标（容量类）按 N 个周期降频采集
        collector.optional_metrics_every_n = max(
            int(self.settings.optional_metrics_every_n), 1
        )
        self._collectors[inst.id] = (signature, collector)
        return collector

    def stagger_offset(self, instance_id: int, interval: int) -> float:
        """v2.4：实例级固定错峰偏移（0~1.8s），且不超过采样间隔的 80%。"""
        base = (instance_id % 10) * 0.2
        return min(base, max(interval, 1) * 0.8)

    @staticmethod
    def _slow_timings(timings: dict[str, float], limit: int = 3) -> str:
        if not timings:
            return ""
        slowest = sorted(timings.items(), key=lambda item: item[1], reverse=True)[:limit]
        return "，".join(f"{name} {seconds:.2f}s" for name, seconds in slowest)

    async def _collect(self, inst: InstanceRecord, interval: int) -> dict[str, Any] | None:
        collector = await self._get_collector(inst)
        ts = self._next_ts(inst.id, interval)
        loop = asyncio.get_running_loop()
        started = loop.time()
        queue_s = 0.0
        connect_s = 0.0
        collect_s = 0.0
        try:
            try:
                await asyncio.wait_for(
                    self._semaphore.acquire(), timeout=self.settings.collect_queue_timeout_s
                )
            except asyncio.TimeoutError:
                queue_s = loop.time() - started
                self.queue_timeouts += 1
                self._failures[inst.id] = self._failures.get(inst.id, 0) + 1
                self._record_status(
                    inst.id,
                    ts,
                    interval,
                    success=False,
                    error=(
                        f"[queue_timeout] 采集排队超过 {self.settings.collect_queue_timeout_s}s，"
                        "已跳过本次采集"
                    ),
                    queue_s=queue_s,
                )
                logger.warning(
                    "实例 %s 采集排队超时 %.1fs，跳过本次采集（累计 %s 次）",
                    inst.name,
                    queue_s,
                    self.queue_timeouts,
                )
                return None
            try:
                queue_s = loop.time() - started
                self.last_queue_wait_s = queue_s
                self.max_queue_wait_s = max(self.max_queue_wait_s, queue_s)
                open_started = loop.time()
                # 建连单独限时（1.4.1：与查询预算分离，Oracle thick 建连可能数秒）
                await asyncio.wait_for(
                    collector.open(), timeout=self.settings.collect_connect_timeout_s
                )
                connect_s = loop.time() - open_started
                collect_started = loop.time()
                result = await asyncio.wait_for(
                    collector.collect(), timeout=self.settings.collect_timeout_s * 2.5
                )
                collect_s = loop.time() - collect_started
            finally:
                self._semaphore.release()
            self.storage.enqueue(
                inst.id,
                ts,
                result,
                active_only=self.settings.session_store_active_only,
            )
            self._failures[inst.id] = 0
            # 告警口径排除排队等待，只看实例自身建连 + 查询耗时
            active = max(loop.time() - started - queue_s, 0.0)
            skipped = active > interval
            self._record_status(
                inst.id,
                ts,
                interval,
                success=True,
                queue_s=queue_s,
                connect_s=connect_s,
                collect_s=collect_s,
                timings=result.timings,
                skipped=skipped,
            )
            if skipped:
                slow = self._slow_timings(result.timings)
                logger.warning(
                    "实例 %s 采集耗时 %.2fs（排队 %.2fs / 建连 %.2fs / 采集 %.2fs%s）超过采样间隔 %ss",
                    inst.name,
                    active,
                    queue_s,
                    connect_s,
                    collect_s,
                    f"；主要阶段：{slow}" if slow else "",
                    interval,
                )
            return {
                "sessions": len(result.sessions),
                "waits": len(result.waits),
                "metrics": len(result.metrics),
                "ts": ts,
            }
        except Exception as exc:  # noqa: BLE001 - 采集失败需记录并退避
            self._failures[inst.id] = self._failures.get(inst.id, 0) + 1
            kind, message = classify_connection_error(inst.db_type, exc)
            # 1.4.1：last_error 追加驱动原始异常，避免「连接超时」等分类文案掩盖真实原因
            if isinstance(exc, asyncio.TimeoutError):
                # 1.4.1：按是否已建连给出阶段，便于区分「Oracle 建连慢」与「查询慢」
                if connect_s == 0.0:
                    detail = f"建连超过 {self.settings.collect_connect_timeout_s:g}s 未完成"
                else:
                    detail = (
                        f"采集查询超过 "
                        f"{self.settings.collect_timeout_s * 2.5:g}s 未完成"
                    )
            else:
                detail = driver_detail(exc)
            error_text = f"[{kind}] {message}（原始错误：{detail}）"[:500]
            self._record_status(
                inst.id,
                ts,
                interval,
                success=False,
                error=error_text,
                queue_s=queue_s,
                connect_s=connect_s,
                collect_s=collect_s,
            )
            # 1.3：预期内失败（鉴权/权限/网络/版本）只打一行摘要，未知异常才带堆栈
            if kind in EXPECTED_FAILURE_KINDS:
                logger.warning("实例 %s 采集失败(%s): %s", inst.name, kind, error_text)
            else:
                logger.exception("实例 %s 采集失败(%s): %s", inst.name, kind, error_text)
            # v2.4：连接可能已损坏，关闭缓存，下个 tick 自动重建一次
            await self._close_collector(inst.id)
            return None

    # ---- 采集状态批量落库 ----
    def _next_ts(self, instance_id: int, interval: int) -> datetime:
        """按采样间隔对齐的时间戳，并保证同一实例严格递增（避免主键冲突）。"""
        ts = align_to_interval(_utc_now(), interval)
        last = self._last_ts.get(instance_id)
        if last is not None and ts <= last:
            ts = last + timedelta(seconds=interval)
        self._last_ts[instance_id] = ts
        return ts

    def _record_status(
        self,
        instance_id: int,
        ts: datetime,
        interval: int,
        success: bool,
        error: str | None = None,
        *,
        queue_s: float = 0.0,
        connect_s: float = 0.0,
        collect_s: float = 0.0,
        timings: dict[str, float] | None = None,
        skipped: bool = False,
    ) -> None:
        entry = self._status_pending.setdefault(
            instance_id,
            {"collections": 0, "failures": 0},
        )
        entry["last_collect_at"] = ts
        entry["interval"] = interval
        entry["consecutive_failures"] = self._failures.get(instance_id, 0)
        # v2.4：最近一次分阶段耗时与跳 tick 观测
        entry["last_queue_ms"] = round(queue_s * 1000)
        entry["last_connect_ms"] = round(connect_s * 1000)
        entry["last_collect_ms"] = round(collect_s * 1000)
        if timings:
            entry["last_stage_timings"] = dict(timings)
        if skipped:
            entry["skipped"] = 1
        if success:
            entry["collections"] += 1
            entry["last_success_at"] = ts
            # 采集恢复后清除历史错误，避免实例健康却仍展示旧错误
            entry["clear_error"] = True
        else:
            entry["failures"] += 1
            entry["last_error"] = (error or "")[:500]
            entry["clear_error"] = False

    async def _status_loop(self) -> None:
        while self._running:
            await asyncio.sleep(STATUS_FLUSH_INTERVAL)
            try:
                await self._flush_statuses()
            except Exception as exc:  # noqa: BLE001
                logger.error("采集状态批量写入失败: %s", exc)

    async def _flush_statuses(self) -> None:
        if not self._status_pending:
            return
        entries, self._status_pending = self._status_pending, {}
        async with self.session_factory() as session:
            try:
                for instance_id, entry in entries.items():
                    await session.execute(
                        text(
                            """
                            UPDATE instance_status
                            SET last_collect_at = COALESCE(:last_collect_at, last_collect_at),
                                last_success_at = COALESCE(:last_success_at, last_success_at),
                                last_error = CASE
                                    WHEN :has_failure THEN :last_error
                                    WHEN :clear_error THEN NULL
                                    ELSE last_error
                                END,
                                consecutive_failures = :consecutive_failures,
                                current_interval_s = :interval,
                                total_collections = total_collections + :dc,
                                total_failures = total_failures + :df,
                                last_queue_ms = :last_queue_ms,
                                last_connect_ms = :last_connect_ms,
                                last_collect_ms = :last_collect_ms,
                                last_stage_timings = COALESCE(
                                    CAST(:last_stage_timings AS JSONB), last_stage_timings
                                ),
                                skipped_ticks = skipped_ticks + :skipped,
                                updated_at = now()
                            WHERE instance_id = :id
                            """
                        ),
                        {
                            "id": instance_id,
                            "last_collect_at": entry.get("last_collect_at"),
                            "last_success_at": entry.get("last_success_at"),
                            "has_failure": "failures" in entry and entry["failures"] > 0,
                            "last_error": entry.get("last_error"),
                            "clear_error": entry.get("clear_error", False),
                            "consecutive_failures": entry.get("consecutive_failures", 0),
                            "interval": entry.get("interval", 5),
                            "dc": entry.get("collections", 0),
                            "df": entry.get("failures", 0),
                            "last_queue_ms": entry.get("last_queue_ms"),
                            "last_connect_ms": entry.get("last_connect_ms"),
                            "last_collect_ms": entry.get("last_collect_ms"),
                            "last_stage_timings": (
                                json.dumps(entry["last_stage_timings"], ensure_ascii=False)
                                if entry.get("last_stage_timings")
                                else None
                            ),
                            "skipped": entry.get("skipped", 0),
                        },
                    )
                await session.commit()
                self.last_status_flush_at = _utc_now()
            except BaseException:
                # 事务未提交（含 stop() 取消时的 CancelledError），回填内存避免丢失计数
                for instance_id, entry in entries.items():
                    current = self._status_pending.setdefault(instance_id, {"collections": 0, "failures": 0})
                    current["collections"] = current.get("collections", 0) + entry.get("collections", 0)
                    current["failures"] = current.get("failures", 0) + entry.get("failures", 0)
                    current["last_collect_at"] = entry.get("last_collect_at")
                    current["last_success_at"] = entry.get("last_success_at") or current.get("last_success_at")
                    current["last_error"] = entry.get("last_error") or current.get("last_error")
                    current["clear_error"] = entry.get("clear_error", False)
                    current["consecutive_failures"] = entry.get("consecutive_failures", 0)
                    current["interval"] = entry.get("interval", 5)
                    if entry.get("last_queue_ms") is not None:
                        current["last_queue_ms"] = entry["last_queue_ms"]
                    if entry.get("last_connect_ms") is not None:
                        current["last_connect_ms"] = entry["last_connect_ms"]
                    if entry.get("last_collect_ms") is not None:
                        current["last_collect_ms"] = entry["last_collect_ms"]
                    if entry.get("last_stage_timings"):
                        current["last_stage_timings"] = entry["last_stage_timings"]
                    if entry.get("skipped"):
                        current["skipped"] = current.get("skipped", 0) + entry["skipped"]
                raise

    async def collect_now(self, instance_id: int) -> dict[str, Any]:
        async with self.session_factory() as session:
            inst = await InstanceRepository(session, self.cipher, self.settings).get_instance(
                instance_id
            )
        if inst is None:
            raise KeyError(f"实例不存在: {instance_id}")
        interval = await self.base_interval()
        result = await self._collect(inst, interval)
        if result is None:
            raise RuntimeError("采集失败，请检查实例连通性与权限")
        await self.storage.flush()
        await self._flush_statuses()
        return result

    async def wake(self, instance_id: int) -> None:
        event = self._reset_events.get(instance_id)
        if event is not None:
            event.set()

    def running_tasks(self) -> int:
        return len([t for t in self._tasks.values() if not t.done()])

    async def recover(self) -> None:
        """v2.7：组件级自愈——重建连接执行器；3.0：只取消真正卡死的采集任务。

        单次采集的自身预算 = 排队上限 + 建连 + 采集超时，超过该预算仍未返回
        才视为卡死；正常执行中的任务保持不动，避免自愈误杀采集。
        """
        loop = asyncio.get_running_loop()
        threshold = self.stuck_threshold_s()
        cancelled = 0
        kept = 0
        for instance_id, task in list(self._tasks.items()):
            if task.done():
                continue
            started = self._collect_started_at.get(instance_id)
            if started is not None and loop.time() - started > threshold:
                task.cancel()
                self._tasks.pop(instance_id, None)
                cancelled += 1
                self._restart_instance(instance_id)
            else:
                kept += 1
        for _, collector in list(self._collectors.values()):
            reset = getattr(collector, "reset_executor", None)
            if reset is not None:
                reset()
        # 唤醒所有实例，让下一 tick 立即重新对齐采样点
        for instance_id in list(self._reset_events):
            await self.wake(instance_id)
        logger.warning(
            "自愈：保留 %d 个采集任务，取消 %d 个超时任务并重置采集执行器", kept, cancelled
        )

    def stuck_threshold_s(self) -> float:
        """判定采集卡死的时长阈值（秒）。

        以单次采集自身的超时预算为下限，再取 3 倍采集超时，避免误杀排队等待中的任务。
        """
        return max(
            self.settings.collect_timeout_s * 3,
            self.settings.collect_queue_timeout_s + self.settings.collect_timeout_s * 4,
        )

    def _restart_instance(self, instance_id: int) -> None:
        """任务被自愈取消后立即重建，避免该实例从此不再采集。"""
        record = self._records.get(instance_id)
        if record is None:
            return
        self._reset_events[instance_id] = asyncio.Event()
        self._tasks[instance_id] = asyncio.create_task(self._run_instance(record))
