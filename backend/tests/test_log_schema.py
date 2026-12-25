"""1.2 T3：日志数据模型（log_entries 分区表、采集位点、采集记录）。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.services import partitions

pytestmark = pytest.mark.asyncio


async def _create_instance(pool, name: str = "log-inst") -> int:
    return int(
        await pool.fetchval(
            "INSERT INTO instances (name, db_type, host, port, username, password_enc) "
            "VALUES ($1, 'postgresql', '127.0.0.1', 5432, 'postgres', 'enc') RETURNING id",
            name,
        )
    )


async def test_log_entries_is_partitioned_with_daily_partitions(client):
    pool = client.app.state.storage.pool

    partitioned = await pool.fetchval(
        "SELECT count(*) FROM pg_partitioned_table pt "
        "JOIN pg_class c ON c.oid = pt.partrelid WHERE c.relname = 'log_entries'"
    )
    assert partitioned == 1, "log_entries 必须是按 ts 的分区表"

    names = [
        row["relname"]
        for row in await pool.fetch(
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
            "JOIN pg_class p ON p.oid = i.inhparent WHERE p.relname = 'log_entries'"
        )
    ]
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    assert f"log_entries_p{today}" in names
    assert len(names) >= 2, "至少应创建当天与次日分区"


async def test_log_entries_dedup_unique(client):
    pool = client.app.state.storage.pool
    instance_id = await _create_instance(pool)
    ts = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    # 用例自备分区，避免依赖其它用例/历史运行残留的分区
    await partitions.ensure_partitions_for_days(pool, "log_entries", [ts.date()])

    for _ in range(2):
        await pool.execute(
            "INSERT INTO log_entries (instance_id, ts, level, source, message, raw, fingerprint) "
            "VALUES ($1, $2, 'ERROR', 'alert', 'ORA-00600', 'ORA-00600', 'fp-1') "
            "ON CONFLICT (instance_id, ts, fingerprint) DO NOTHING",
            instance_id,
            ts,
        )

    count = await pool.fetchval("SELECT count(*) FROM log_entries")
    assert count == 1


async def test_log_state_and_runs_tables(client):
    pool = client.app.state.storage.pool
    instance_id = await _create_instance(pool)

    await pool.execute(
        "INSERT INTO log_collect_state (instance_id, enabled, last_ts, last_offset, last_fingerprint) "
        "VALUES ($1, TRUE, $2, 123, 'fp-last')",
        instance_id,
        datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc),
    )
    state = await pool.fetchrow(
        "SELECT enabled, last_offset, last_fingerprint FROM log_collect_state WHERE instance_id = $1",
        instance_id,
    )
    assert state["enabled"] is True
    assert state["last_offset"] == 123
    assert state["last_fingerprint"] == "fp-last"

    await pool.execute(
        "INSERT INTO log_collect_runs (instance_id, status, lines, error_kind, error_message) "
        "VALUES ($1, 'failed', 0, 'permission', '权限不足')",
        instance_id,
    )
    run = await pool.fetchrow("SELECT status, error_kind FROM log_collect_runs WHERE instance_id = $1", instance_id)
    assert run["status"] == "failed"
    assert run["error_kind"] == "permission"


async def test_log_state_range_columns_removed(client):
    """1.4：时段模式四列已删除，只保留 filter_lines；迁移可重复执行。"""
    import asyncpg

    from app.db import schema as schema_module

    pool = client.app.state.storage.pool
    range_columns = {"filter_mode", "filter_start", "filter_end", "filter_reset_at"}

    async def columns() -> set[str]:
        return {
            row["column_name"]
            for row in await pool.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'log_collect_state'"
            )
        }

    before = await columns()
    assert "filter_lines" in before
    assert range_columns & before == set(), before

    dsn = client.app.state.settings.async_dsn.replace("postgresql+asyncpg://", "postgresql://")
    conn = await asyncpg.connect(dsn=dsn)
    try:
        for _ in range(2):
            for statement in [s.strip() for s in schema_module.SCHEMA_SQL.split(";") if s.strip()]:
                await conn.execute(statement)
    finally:
        await conn.close()

    after = await columns()
    assert "filter_lines" in after
    assert range_columns & after == set(), after


async def test_existing_log_collects_untouched(client):
    pool = client.app.state.storage.pool
    columns = {
        row["column_name"]
        for row in await pool.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'log_collects'"
        )
    }
    assert {"id", "instance_id", "status", "lines", "content", "error_kind", "error_message", "created_at"} <= columns
