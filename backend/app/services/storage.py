"""时序数据存储：内存缓冲 + asyncpg COPY 批量写入。"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from datetime import date, datetime, timezone
from typing import Any

import asyncpg

from app.collectors.base import CollectionResult, SessionSnapshot, count_blocked, stable_sql_hash
from app.services import partitions, query_cache
from app.services.sql_template import parameterize_sql

logger = logging.getLogger(__name__)

# 1.4.1：空闲会话状态（各数据库统一口径）；这些会话没有等待事件、也不参与阻塞时不入库
IDLE_SESSION_STATUSES = frozenset(
    {
        "idle",
        "inactive",
        "sleep",
        "sleeping",
        "background",
        "idle in transaction",
        "idle in transaction (aborted)",
    }
)


def select_storable_sessions(sessions: list[SessionSnapshot]) -> list[SessionSnapshot]:
    """只保留「活跃 + 阻塞相关」会话（1.4.1 容量治理）。

    保留规则（满足任一）：
    - 被阻塞者：``blocking_session_id`` 非空；
    - 阻塞者：作为其他会话的 ``blocking_session_id`` 出现（即便自身空闲）；
    - 正在等待：``wait_event`` 非空；
    - 状态未知或不在空闲状态集合内（ACTIVE/RUNNING/Query 等）。

    背景：忙碌实例约 400 行/秒，全部会话入库 6 天即 1.9 亿行，会话页 count(*) 超时；
    空闲且不参与阻塞的会话没有诊断价值。
    """
    blockers = {str(s.blocking_session_id) for s in sessions if s.blocking_session_id}
    kept: list[SessionSnapshot] = []
    for session in sessions:
        if str(session.session_id) in blockers or session.blocking_session_id or session.wait_event:
            kept.append(session)
            continue
        status = (session.status or "").strip().lower()
        if status and status in IDLE_SESSION_STATUSES:
            continue
        kept.append(session)
    return kept

SNAPSHOT_COLUMNS = (
    "ts", "instance_id", "session_id", "db_user", "client_addr", "status",
    "wait_event", "wait_class", "wait_resource", "wait_ms", "blocking_session_id",
    "sql_hash", "run_time_s",
    "database_name", "cpu_time_ms", "logical_reads", "physical_reads", "physical_writes",
    "cpu_delta_ms", "logical_reads_delta", "physical_reads_delta", "physical_writes_delta",
    "sql_template_hash",
)
# 会话性能计数（累计值），写入时按「实例 + 会话」与上一次采集做差得到增量
COUNTER_FIELDS = ("cpu_time_ms", "logical_reads", "physical_reads", "physical_writes")
WAIT_COLUMNS = (
    "ts", "instance_id", "session_id", "event_name", "wait_class", "wait_resource", "wait_ms",
)
METRIC_COLUMNS = ("ts", "instance_id", "metric_name", "value")

MAX_BUFFER_ROWS = 200_000

# 主键列位置（用于写入前去重，避免采集延迟造成同一时间点重复）
SNAPSHOT_KEY = (1, 0, 2)          # instance_id, ts, session_id
WAIT_KEY = (1, 0, 2, 3)           # instance_id, ts, session_id, event_name
METRIC_KEY = (1, 0, 2)            # instance_id, ts, metric_name


def _dedupe(records: list[tuple[Any, ...]], key_indexes: tuple[int, ...]) -> list[tuple[Any, ...]]:
    if not records:
        return records
    unique: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    for record in records:
        unique[tuple(record[i] for i in key_indexes)] = record
    return list(unique.values())


class StorageService:
    def __init__(
        self,
        dsn: str,
        batch_rows: int = 5000,
        flush_interval: float = 2.0,
        acquire_timeout_s: float = 10.0,
        max_buffer_rows: int = MAX_BUFFER_ROWS,
        template_cache_size: int = 5000,
    ) -> None:
        self.dsn = dsn
        self.batch_rows = batch_rows
        self.flush_interval = flush_interval
        self.acquire_timeout_s = acquire_timeout_s
        self.max_buffer_rows = max(int(max_buffer_rows), 1)
        self.template_cache_size = max(int(template_cache_size), 1)
        self.pool: asyncpg.Pool | None = None
        self._snapshots: list[tuple[Any, ...]] = []
        self._waits: list[tuple[Any, ...]] = []
        self._metrics: list[tuple[Any, ...]] = []
        self._sql_texts: dict[int, str] = {}
        self._sql_templates: dict[int, str] = {}
        # sql_hash → (模板哈希, 模板文本)：同一原文只做一次参数化（LRU 上限控制内存）
        self._template_cache: OrderedDict[int, tuple[int, str]] = OrderedDict()
        self._snapshot_keys: set[tuple[int, datetime, str]] = set()
        self._wait_keys: set[tuple[int, datetime, str, str]] = set()
        self._metric_keys: set[tuple[int, datetime, str]] = set()
        # 每个实例上一次采集的会话计数：{instance_id: {session_id: (cpu, logical, reads, writes)}}
        self._session_counters: dict[int, dict[str, tuple[int | None, ...]]] = {}
        # 1.2：已确认存在的分区日期（UTC），避免每次 flush 都执行 DDL 与目录查询
        self._covered_days: set[date] = set()
        self._flush_task: asyncio.Task[None] | None = None
        # 单飞：同一时间只允许一个 flush 写库，避免并发抢占连接与重复写入
        self._flush_lock = asyncio.Lock()
        self._flush_tasks: set[asyncio.Task[None]] = set()
        self._stopping = False
        self.write_errors = 0
        self.rows_written = 0
        # 超过硬上限（2 倍）被拒绝入缓冲的批次数
        self.overflow_events = 0

    @property
    def buffered_rows(self) -> int:
        return len(self._snapshots) + len(self._waits) + len(self._metrics)

    # ---- 生命周期 ----
    async def start(self) -> None:
        if self.pool is None:
            self.pool = await asyncpg.create_pool(dsn=self.dsn, min_size=2, max_size=20, command_timeout=30)
        if self._flush_task is None:
            self._stopping = False
            self._flush_task = asyncio.create_task(self._flush_loop())

    async def stop(self) -> None:
        self._stopping = True
        if self._flush_task is not None:
            self._flush_task.cancel()
            try:
                await self._flush_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._flush_task = None
        # 取消尚未完成的超限即时写入，避免数据库池关闭后继续写
        for task in list(self._flush_tasks):
            task.cancel()
        if self._flush_tasks:
            await asyncio.gather(*self._flush_tasks, return_exceptions=True)
            self._flush_tasks.clear()
        await self.flush()
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    # ---- 写入 ----
    def enqueue(
        self,
        instance_id: int,
        ts: datetime,
        result: CollectionResult,
        active_only: bool = False,
    ) -> None:
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        # 背压硬上限：缓冲达到 2 倍上限说明数据库持续写不进去，暂停接收新数据并计数，
        # 由健康监控/站内告警提示；常规超限仅触发立即写入，不丢数据。
        if self.buffered_rows >= self.max_buffer_rows * 2:
            self.overflow_events += 1
            logger.critical(
                "写入缓冲达到硬上限（%s 行 >= 2×%s），本次采集数据未入缓冲（累计 %s 次）",
                self.buffered_rows,
                self.max_buffer_rows,
                self.overflow_events,
            )
            return
        counters_map: dict[str, tuple[int | None, ...]] = {}
        # 1.4.1：只存「活跃 + 阻塞相关」会话，避免空闲会话把会话快照表打到亿级
        sessions = select_storable_sessions(result.sessions) if active_only else result.sessions
        for s in sessions:
            session_key = str(s.session_id)
            current = tuple(getattr(s, field) for field in COUNTER_FIELDS)
            deltas = self._compute_perf_deltas(instance_id, session_key, current)
            # 仅保留本次采集到的会话，顺带清理已断开会话的计数，避免字典无限增长
            counters_map[session_key] = current
            key = (instance_id, ts, session_key)
            if key in self._snapshot_keys:
                continue
            self._snapshot_keys.add(key)
            sql_hash = None
            sql_template_hash = None
            if s.sql_text:
                sql_hash = stable_sql_hash(s.sql_text)
                self._sql_texts[sql_hash] = s.sql_text
                sql_template_hash, template = self._template_for(sql_hash, s.sql_text)
                self._sql_templates[sql_template_hash] = template
            self._snapshots.append(
                (
                    ts, instance_id, s.session_id, s.db_user, s.client_addr, s.status,
                    s.wait_event, s.wait_class, s.wait_resource, int(s.wait_ms or 0),
                    s.blocking_session_id, sql_hash, s.run_time_s,
                    s.database_name, s.cpu_time_ms, s.logical_reads,
                    s.physical_reads, s.physical_writes,
                    deltas[0], deltas[1], deltas[2], deltas[3],
                    sql_template_hash,
                )
            )
        if sessions:
            self._session_counters[instance_id] = counters_map
        for w in result.waits:
            key = (instance_id, ts, str(w.session_id), w.event_name)
            if key in self._wait_keys:
                continue
            self._wait_keys.add(key)
            self._waits.append(
                (ts, instance_id, w.session_id, w.event_name, w.wait_class, w.wait_resource,
                 int(w.wait_ms or 0))
            )
        for m in result.metrics:
            self._add_metric(instance_id, ts, m.name, float(m.value))

        # 诊断指标：本次快照实际捕获的阻塞关系数与缺失原因
        captured = (
            result.blocking_captured
            if result.blocking_captured is not None
            else count_blocked(result.sessions)
        )
        self._add_metric(instance_id, ts, "blocking_captured", float(captured))
        if result.blocking_reason is not None:
            self._add_metric(
                instance_id, ts, "blocking_relation_reason", float(result.blocking_reason)
            )

        total = self.buffered_rows
        if total > self.max_buffer_rows:
            logger.warning("写入缓冲超过上限，触发立即写入（%s 行）", total)
            self._request_flush()

    def _add_metric(
        self, instance_id: int, ts: datetime, name: str, value: float
    ) -> None:
        key = (instance_id, ts, name)
        if key in self._metric_keys:
            return
        self._metric_keys.add(key)
        self._metrics.append((ts, instance_id, name, value))

    def _compute_perf_deltas(
        self, instance_id: int, session_id: str, current: tuple[int | None, ...]
    ) -> tuple[int | None, ...]:
        """按会话计算累计值增量：首次/回退记 0，当前值为 None 时增量为 None。"""
        previous = self._session_counters.get(instance_id, {}).get(session_id)
        deltas: list[int | None] = []
        for index, value in enumerate(current):
            if value is None:
                deltas.append(None)
            elif previous is None or previous[index] is None:
                deltas.append(0)
            else:
                deltas.append(max(0, int(value) - int(previous[index])))
        return tuple(deltas)

    def forget_instance(self, instance_id: int) -> None:
        """实例删除时清理其会话计数，避免字典长期保留。"""
        self._session_counters.pop(instance_id, None)

    def _template_for(self, sql_hash: int, sql_text: str) -> tuple[int, str]:
        """按原文哈希缓存参数化结果，避免每 5 秒重复词法扫描（LRU 上限控制内存）。"""
        cached = self._template_cache.get(sql_hash)
        if cached is not None:
            self._template_cache.move_to_end(sql_hash)
            return cached
        template = parameterize_sql(sql_text)
        cached = (stable_sql_hash(template), template)
        self._template_cache[sql_hash] = cached
        if len(self._template_cache) > self.template_cache_size:
            self._template_cache.popitem(last=False)
        return cached

    def _request_flush(self) -> None:
        """缓冲超限时异步触发一次立即写入（不阻塞采集协程）。"""
        if self._stopping or self.pool is None:
            return
        task = asyncio.create_task(self._flush_guarded())
        self._flush_tasks.add(task)
        task.add_done_callback(self._flush_tasks.discard)

    async def _flush_guarded(self) -> None:
        try:
            await self.flush()
        except Exception as exc:  # noqa: BLE001 - 已在 flush 内计数，这里只记录
            logger.error("超限触发的立即写入失败: %s", exc)

    async def _flush_loop(self) -> None:
        while not self._stopping:
            await asyncio.sleep(self.flush_interval)
            try:
                await self.flush()
            except Exception as exc:  # noqa: BLE001
                logger.error("批量写入失败: %s", exc)
            watchdog = getattr(self, "watchdog", None)
            if watchdog is not None:
                watchdog.beat("storage")

    async def flush(self) -> int:
        """单飞写入：并发调用串行执行，失败时数据回填缓冲等待下次重试。"""
        if self.pool is None:
            return 0
        async with self._flush_lock:
            try:
                return await self._flush_once()
            except Exception:
                self.write_errors += 1
                raise

    async def _flush_once(self) -> int:
        pool = self.pool
        if pool is None:
            return 0
        try:
            conn = await pool.acquire(timeout=self.acquire_timeout_s)
        except asyncio.TimeoutError:
            logger.error(
                "获取数据库连接超时（%ss），数据保留在缓冲等待下次写入", self.acquire_timeout_s
            )
            raise
        try:
            snapshots, waits, metrics, sql_texts = (
                self._snapshots, self._waits, self._metrics, self._sql_texts,
            )
            sql_templates = self._sql_templates
            snapshot_keys, wait_keys, metric_keys = (
                self._snapshot_keys, self._wait_keys, self._metric_keys,
            )
            self._snapshots, self._waits, self._metrics, self._sql_texts = [], [], [], {}
            self._sql_templates = {}
            self._snapshot_keys, self._wait_keys, self._metric_keys = set(), set(), set()
            written = 0
            try:
                # 1.2：按本批数据的实际时间范围补建分区（历史恢复/补采也能落库）。
                # 已确认存在的日期走内存缓存，避免每次 flush 都执行 DDL（会拿父表排他锁）。
                if snapshots:
                    ts_values = [row[0] for row in snapshots]
                    days = {value.astimezone(timezone.utc).date() for value in ts_values}
                    if not days <= self._covered_days:
                        await partitions.ensure_partitions_for_range(
                            conn, "session_snapshots", min(ts_values), max(ts_values)
                        )
                        self._covered_days |= days
                async with conn.transaction():
                    # 先落 SQL 原文与参数化模板，再写快照，保证模板哈希可关联
                    if sql_texts:
                        await conn.executemany(
                            "INSERT INTO sql_text (hash, text) VALUES ($1, $2) ON CONFLICT (hash) DO NOTHING",
                            [(h, t) for h, t in sql_texts.items()],
                        )
                    if sql_templates:
                        await conn.executemany(
                            "INSERT INTO sql_templates (hash, text) VALUES ($1, $2) "
                            "ON CONFLICT (hash) DO NOTHING",
                            list(sql_templates.items()),
                        )
                    if snapshots:
                        await conn.copy_records_to_table(
                            "session_snapshots", records=snapshots, columns=SNAPSHOT_COLUMNS
                        )
                        written += len(snapshots)
                    if waits:
                        await conn.copy_records_to_table(
                            "wait_events", records=waits, columns=WAIT_COLUMNS
                        )
                        written += len(waits)
                    if metrics:
                        await conn.copy_records_to_table(
                            "metrics", records=metrics, columns=METRIC_COLUMNS
                        )
                        written += len(metrics)
            except BaseException:
                # 写入失败：回填本次数据与去重键，避免丢数据；下一次 flush 重试
                self._snapshots[0:0] = snapshots
                self._waits[0:0] = waits
                self._metrics[0:0] = metrics
                self._sql_texts = {**sql_texts, **self._sql_texts}
                self._sql_templates = {**sql_templates, **self._sql_templates}
                self._snapshot_keys |= snapshot_keys
                self._wait_keys |= wait_keys
                self._metric_keys |= metric_keys
                raise
        finally:
            await pool.release(conn)
        self.rows_written += written
        if written:
            # v2.5：新数据落库后失效该实例的查询缓存，保证页面立即可见最新采集
            instance_ids = {int(row[1]) for row in snapshots}
            instance_ids.update(int(row[1]) for row in metrics)
            instance_ids.update(int(row[1]) for row in waits)
            for instance_id in instance_ids:
                query_cache.invalidate(f"instance:{instance_id}:")
        return written
