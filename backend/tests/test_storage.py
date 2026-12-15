"""存储与保留策略集成测试（真实 PostgreSQL）。"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import CollectionResult, MetricSample, SessionSnapshot, WaitSample
from app.services import aggregation, retention
from app.services.storage import StorageService


def _result(n: int, base_sql: str = "SELECT 1") -> CollectionResult:
    sessions = [
        SessionSnapshot(
            session_id=f"s{i}",
            db_user="app",
            client_addr="10.0.0.1",
            status="active",
            wait_event="ClientRead",
            wait_class="NETWORK",
            wait_resource="network",
            wait_ms=10,
            blocking_session_id=None,
            sql_text=base_sql,
            run_time_s=1.0,
        )
        for i in range(n)
    ]
    waits = [WaitSample(session_id=f"s{i}", event_name="ClientRead", wait_class="NETWORK",
                        wait_resource="network", wait_ms=10) for i in range(max(n - 1, 0))]
    metrics = [
        MetricSample("sessions_active", float(n)),
        MetricSample("connections_total", 20.0),
        MetricSample("blocking_sessions", 0.0),
    ]
    return CollectionResult(sessions=sessions, waits=waits, metrics=metrics)


@pytest.mark.integration
async def test_bulk_write_dedup_and_query(settings, pool):
    storage = StorageService(settings.async_dsn, batch_rows=500, flush_interval=10.0)
    await storage.start()
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    storage.enqueue(1, ts, _result(40))
    written = await storage.flush()
    # 3 个业务指标 + 1 个诊断指标 blocking_captured
    assert written == 40 + 39 + 4

    async with pool.acquire() as conn:
        snapshots = await conn.fetchval(
            "SELECT count(*) FROM session_snapshots WHERE instance_id = 1 AND ts = $1", ts
        )
        sql_rows = await conn.fetchval(
            "SELECT count(*) FROM sql_text"
        )
        wait_rows = await conn.fetchval(
            "SELECT count(*) FROM wait_events WHERE instance_id = 1 AND ts = $1", ts
        )
    assert snapshots == 40
    assert sql_rows == 1  # 相同 SQL 文本只存一份
    assert wait_rows == 39
    await storage.stop()


@pytest.mark.integration
async def test_write_throughput(settings):
    """M0-6：批量写入吞吐基线（COPY）。"""
    storage = StorageService(settings.async_dsn, batch_rows=5000, flush_interval=30.0)
    await storage.start()
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    total = 0
    for batch in range(5):
        storage.enqueue(batch + 1, ts + timedelta(seconds=batch), _result(2000))
        total += 2000 + 1999 + 4
    started = time.perf_counter()
    written = await storage.flush()
    elapsed = time.perf_counter() - started
    assert written == total
    throughput = written / max(elapsed, 1e-6)
    await storage.stop()
    print(f"\nCOPY 写入吞吐: {throughput:,.0f} 行/秒（{written} 行 / {elapsed:.3f}s）")
    assert throughput > 50_000, f"写入吞吐过低: {throughput:.0f} 行/秒（目标 ≥5 万）"


@pytest.mark.integration
async def test_retention_purges_old_detail(settings, pool):
    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    old = now - timedelta(days=10)
    storage.enqueue(1, old, _result(2))
    storage.enqueue(1, now, _result(2))
    await storage.flush()
    await storage.stop()

    deleted = await retention.purge_detail(pool, retention_days=7)
    assert deleted["session_snapshots"] == 2
    assert deleted["wait_events"] == 1
    assert deleted["metrics"] == 4

    async with pool.acquire() as conn:
        remaining = await conn.fetchval("SELECT count(*) FROM session_snapshots")
    assert remaining == 2


@pytest.mark.integration
async def test_summary_retention(settings, pool):
    bucket = datetime.now(timezone.utc) - timedelta(days=400)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO wait_summary (bucket_ts, instance_id, wait_class, event_name, "
            "sample_count, total_ms, max_ms) VALUES ($1, 1, 'IO', 'x', 1, 10, 10)",
            bucket,
        )
    deleted = await retention.purge_summary(pool, retention_days=365)
    assert deleted["wait_summary"] == 1


@pytest.mark.integration
async def test_aggregation_bucket(settings, pool):
    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    start = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    for i in range(3):
        storage.enqueue(1, start + timedelta(seconds=i * 5), _result(2))
    await storage.flush()
    await storage.stop()

    stats = await aggregation.aggregate_bucket(pool, start, minutes=30)
    assert stats["wait_rows"] >= 1
    assert stats["metric_rows"] == 4

    rows = await aggregation.summary_waits(pool, 1, start, start + timedelta(minutes=30))
    assert rows
    top = rows[0]
    assert top["event_name"] == "ClientRead"
    assert top["total_ms"] == pytest.approx(30, abs=1)

    # 幂等：重复聚合结果不翻倍
    await aggregation.aggregate_bucket(pool, start, minutes=30)
    rows = await aggregation.summary_waits(pool, 1, start, start + timedelta(minutes=30))
    assert rows[0]["total_ms"] == pytest.approx(30, abs=1)


@pytest.mark.integration
async def test_storage_usage_and_counts(settings, pool):
    usage = await retention.storage_usage(pool)
    assert usage["database_size_bytes"] > 0
    assert any(t["table"] == "session_snapshots" for t in usage["tables"])
    c = await retention.counts(pool)
    assert set(c) >= {"session_snapshots", "wait_events", "metrics", "instances"}


# ---- v1.7：会话扩展字段与性能增量 ----

def _perf_result(
    cpu: int | None = 100,
    logical: int | None = 1000,
    reads: int | None = 10,
    writes: int | None = 5,
) -> CollectionResult:
    return CollectionResult(
        sessions=[
            SessionSnapshot(
                session_id="s1",
                db_user="app",
                client_addr="10.0.0.1",
                status="active",
                wait_event="Lock",
                wait_class="LOCK",
                wait_resource="lock",
                wait_ms=100,
                database_name="db1",
                cpu_time_ms=cpu,
                logical_reads=logical,
                physical_reads=reads,
                physical_writes=writes,
                sql_text="SELECT 1",
            )
        ]
    )


async def _snapshot_row(pool, ts):
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT database_name, cpu_time_ms, logical_reads, physical_reads, physical_writes, "
            "cpu_delta_ms, logical_reads_delta, physical_reads_delta, physical_writes_delta "
            "FROM session_snapshots WHERE instance_id = 1 AND ts = $1 AND session_id = 's1'",
            ts,
        )


@pytest.mark.integration
async def test_session_perf_columns_and_first_delta(settings, pool):
    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    storage.enqueue(1, ts, _perf_result())
    await storage.flush()
    await storage.stop()

    row = await _snapshot_row(pool, ts)
    assert row["database_name"] == "db1"
    assert row["cpu_time_ms"] == 100
    assert row["logical_reads"] == 1000
    assert row["physical_reads"] == 10
    assert row["physical_writes"] == 5
    # 首次采集没有基线，增量统一记 0
    assert row["cpu_delta_ms"] == 0
    assert row["logical_reads_delta"] == 0
    assert row["physical_reads_delta"] == 0
    assert row["physical_writes_delta"] == 0


@pytest.mark.integration
async def test_session_perf_delta_normal_and_rollback(settings, pool):
    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    base = datetime.now(timezone.utc).replace(microsecond=0)
    t1, t2, t3 = base, base + timedelta(seconds=5), base + timedelta(seconds=10)
    storage.enqueue(1, t1, _perf_result(cpu=100, logical=1000, reads=10, writes=5))
    storage.enqueue(1, t2, _perf_result(cpu=150, logical=1300, reads=14, writes=9))
    # 计数器回退（会话重连/统计重置）：增量为 0，不出现负值
    storage.enqueue(1, t3, _perf_result(cpu=120, logical=900, reads=2, writes=1))
    await storage.flush()
    await storage.stop()

    second = await _snapshot_row(pool, t2)
    assert second["cpu_delta_ms"] == 50
    assert second["logical_reads_delta"] == 300
    assert second["physical_reads_delta"] == 4
    assert second["physical_writes_delta"] == 4

    third = await _snapshot_row(pool, t3)
    assert third["cpu_delta_ms"] == 0
    assert third["logical_reads_delta"] == 0
    assert third["physical_reads_delta"] == 0
    assert third["physical_writes_delta"] == 0


@pytest.mark.integration
async def test_session_perf_delta_none_stays_none(settings, pool):
    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    storage.enqueue(1, ts, _perf_result(cpu=None, logical=None, reads=None, writes=None))
    await storage.flush()
    await storage.stop()

    row = await _snapshot_row(pool, ts)
    assert row["cpu_time_ms"] is None
    assert row["cpu_delta_ms"] is None
    assert row["logical_reads_delta"] is None
    assert row["physical_reads_delta"] is None
    assert row["physical_writes_delta"] is None


# ---- v1.7：参数化 SQL 模板存储 ----

@pytest.mark.integration
async def test_sql_templates_dedupe_by_parameterized_text(settings, pool):
    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    sessions = [
        SessionSnapshot(session_id="a", sql_text="SELECT * FROM t WHERE id = 1"),
        SessionSnapshot(session_id="b", sql_text="SELECT * FROM t WHERE id = 2"),
    ]
    storage.enqueue(1, ts, CollectionResult(sessions=sessions))
    await storage.flush()
    await storage.stop()

    async with pool.acquire() as conn:
        templates = await conn.fetch("SELECT hash, text FROM sql_templates")
        sql_count = await conn.fetchval("SELECT count(*) FROM sql_text")
        snapshots = await conn.fetch(
            "SELECT session_id, sql_template_hash FROM session_snapshots "
            "WHERE instance_id = 1 AND ts = $1 ORDER BY session_id",
            ts,
        )
    # 两条仅常量不同的 SQL 归并为同一个模板
    assert len(templates) == 1
    assert templates[0]["text"] == "SELECT * FROM t WHERE id = ?"
    assert sql_count == 2  # 原文仍完整保存
    template_hash = templates[0]["hash"]
    assert [row["sql_template_hash"] for row in snapshots] == [template_hash, template_hash]


@pytest.mark.integration
async def test_old_snapshot_without_template_unaffected(settings, pool):
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO session_snapshots (ts, instance_id, session_id, sql_hash) "
            "VALUES ($1, 1, 'old', 12345)",
            ts,
        )

    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    storage.enqueue(1, ts + timedelta(seconds=5), _perf_result())
    written = await storage.flush()
    await storage.stop()
    assert written > 0

    async with pool.acquire() as conn:
        old_hash = await conn.fetchval(
            "SELECT sql_template_hash FROM session_snapshots "
            "WHERE instance_id = 1 AND session_id = 'old'"
        )
        new_hash = await conn.fetchval(
            "SELECT sql_template_hash FROM session_snapshots "
            "WHERE instance_id = 1 AND session_id = 's1'"
        )
    assert old_hash is None  # 升级前数据不回填
    assert new_hash is not None




# ---- v2.6：写入背压、单飞与缓存上限 ----

@pytest.mark.integration
async def test_concurrent_flush_writes_once(settings):
    """并发 flush 串行执行，数据只写一次且不丢。"""
    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    storage.enqueue(1, ts, _result(40))
    expected = 40 + 39 + 4
    results = await asyncio.gather(*(storage.flush() for _ in range(10)))
    assert sum(results) == expected
    assert results.count(expected) == 1
    await storage.stop()


class _TimeoutPool:
    """acquire 始终超时的连接池替身。"""

    async def acquire(self, timeout=None):
        raise asyncio.TimeoutError

    async def release(self, conn):  # pragma: no cover - 未成功 acquire 不会调用
        return None


@pytest.mark.integration
async def test_flush_acquire_timeout_keeps_buffer_for_retry(settings, pool):
    """获取连接超时：缓冲保留、错误计数增加，恢复后可继续写入。"""
    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    storage.pool = _TimeoutPool()
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    storage.enqueue(1, ts, _result(2))
    buffered = storage.buffered_rows
    assert buffered > 0

    with pytest.raises(asyncio.TimeoutError):
        await storage.flush()

    assert storage.write_errors == 1
    assert storage.buffered_rows == buffered  # 数据不丢，等待重试

    storage.pool = pool
    written = await storage.flush()
    assert written == buffered
    async with pool.acquire() as conn:
        rows = await conn.fetchval(
            "SELECT count(*) FROM session_snapshots WHERE instance_id = 1 AND ts = $1", ts
        )
    assert rows == 2
    storage.pool = None


@pytest.mark.integration
async def test_buffer_overflow_triggers_immediate_flush(settings):
    """缓冲超过常规上限时立即触发异步写入。"""
    storage = StorageService(settings.async_dsn, flush_interval=3600.0, max_buffer_rows=10)
    await storage.start()
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    storage.enqueue(1, ts, _result(30))
    assert storage.buffered_rows > storage.max_buffer_rows

    for _ in range(40):
        await asyncio.sleep(0.05)
        if storage.rows_written > 0:
            break
    assert storage.rows_written >= 30
    await storage.stop()


def test_buffer_hard_cap_drops_new_batches_and_counts(settings):
    """达到 2 倍硬上限后暂停接收新数据并累计 overflow_events。"""
    storage = StorageService(settings.async_dsn, max_buffer_rows=2)
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    storage.enqueue(1, ts, _result(1))
    buffered = storage.buffered_rows
    assert buffered >= storage.max_buffer_rows * 2

    storage.enqueue(1, ts + timedelta(seconds=5), _result(1))
    assert storage.overflow_events == 1
    assert storage.buffered_rows == buffered


def test_template_cache_is_lru_bounded():
    """模板缓存按 LRU 淘汰，长期运行内存不无界增长。"""
    storage = StorageService("postgresql://unused", template_cache_size=3)
    for index in range(5):
        storage._template_for(index, f"SELECT * FROM t WHERE id = {index}")
    assert len(storage._template_cache) == 3

    oldest = next(iter(storage._template_cache))
    storage._template_for(oldest, "SELECT 1")
    assert list(storage._template_cache)[-1] == oldest
    assert len(storage._template_cache) == 3
