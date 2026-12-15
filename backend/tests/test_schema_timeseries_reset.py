"""v2.7：启动不清空数据、索引兜底、启动期清理容错。"""

from __future__ import annotations

import time

from sqlalchemy import text

from app.db.schema import SCHEMA_SQL, TIMESERIES_INDEXES, init_schema

TIME_SERIES_TABLES = (
    "session_snapshots",
    "wait_events",
    "metrics",
    "wait_summary",
    "metric_summary",
)


async def _seed_time_series(engine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO session_snapshots (ts, instance_id, session_id) "
                "VALUES (now(), 1, 's1')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO wait_events (ts, instance_id, session_id, event_name, wait_class) "
                "VALUES (now(), 1, 's1', 'db file sequential read', 'User I/O')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO metrics (ts, instance_id, metric_name, value) "
                "VALUES (now(), 1, 'cpu', 1.0)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO wait_summary (bucket_ts, instance_id, wait_class, event_name) "
                "VALUES (now(), 1, 'User I/O', 'db file sequential read')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO metric_summary (bucket_ts, instance_id, metric_name, "
                "avg_value, max_value, min_value) VALUES (now(), 1, 'cpu', 1.0, 1.0, 1.0)"
            )
        )


async def _counts(engine) -> dict[str, int]:
    result: dict[str, int] = {}
    async with engine.connect() as conn:
        for table in TIME_SERIES_TABLES:
            result[table] = int(await conn.scalar(text(f"SELECT count(*) FROM {table}")) or 0)
    return result


async def _index_state(engine, names: set[str]) -> dict[str, bool]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT c.relname, i.indisvalid FROM pg_class c "
                "JOIN pg_index i ON i.indexrelid = c.oid"
            )
        )
        return {row[0]: row[1] for row in rows if row[0] in names}


def test_time_series_indexes_not_in_sync_schema_sql() -> None:
    for name in TIMESERIES_INDEXES:
        assert f"CREATE INDEX IF NOT EXISTS {name}" not in SCHEMA_SQL


async def test_startup_keeps_existing_data(settings, engine) -> None:
    await _seed_time_series(engine)

    await init_schema(engine)  # 启动不得清空任何数据

    assert await _counts(engine) == {table: 1 for table in TIME_SERIES_TABLES}


async def test_missing_index_is_rebuilt(settings, engine) -> None:
    await _seed_time_series(engine)
    missing = "idx_metrics_inst_ts"
    async with engine.begin() as conn:
        await conn.execute(text(f'DROP INDEX IF EXISTS "{missing}"'))

    await init_schema(engine)

    state = await _index_state(engine, set(TIMESERIES_INDEXES))
    assert state == {name: True for name in TIMESERIES_INDEXES}
    # 补索引不影响已有数据
    assert await _counts(engine) == {table: 1 for table in TIME_SERIES_TABLES}


async def test_alert_cleanup_does_not_block_startup(settings, engine) -> None:
    # 模拟旧实例仍持有 system_alerts 表锁：清理应限时放弃，启动不被拖死
    async with engine.begin() as conn:
        await conn.execute(
            text("CREATE TABLE IF NOT EXISTS system_alerts (id BIGSERIAL PRIMARY KEY, code TEXT)")
        )
        await conn.execute(text("INSERT INTO system_alerts (code) VALUES ('legacy')"))
        await conn.execute(
            text(
                "INSERT INTO app_settings (key, value) VALUES ('alert_loop_lag_ms', '1'::jsonb) "
                "ON CONFLICT (key) DO NOTHING"
            )
        )

    async with engine.connect() as blocker:
        await blocker.execute(text("LOCK TABLE system_alerts IN ACCESS EXCLUSIVE MODE"))
        started = time.monotonic()
        await init_schema(engine)
        elapsed = time.monotonic() - started
        await blocker.rollback()

    assert elapsed < 10

    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT to_regclass('system_alerts')")) is not None
        assert (
            await conn.scalar(text("SELECT count(*) FROM app_settings WHERE key LIKE 'alert\\_%'"))
        ) == 0
