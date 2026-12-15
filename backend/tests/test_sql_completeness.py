"""E3：SQL 完整采集与源库限制标注测试。"""

from __future__ import annotations

from datetime import datetime, timezone

from app.collectors.base import CollectionResult, InstanceConn, MetricSample, SessionSnapshot
from app.collectors.mysql import MySQLCollector
from app.collectors.oracle import SESSION_SQL as ORACLE_SESSION_SQL
from app.collectors.oracle import OracleCollector
from app.collectors.postgresql import PostgreSQLCollector
from app.services import analytics
from app.services.storage import StorageService


def _conn() -> InstanceConn:
    return InstanceConn(host="127.0.0.1", port=5432, database="db", username="u", password="p")


async def _store(settings, ts: datetime, sessions: list[SessionSnapshot]) -> None:
    storage = StorageService(settings.async_dsn, flush_interval=30.0)
    await storage.start()
    storage.enqueue(
        1, ts, CollectionResult(sessions=sessions, metrics=[MetricSample("blocking_sessions", 0.0)])
    )
    await storage.flush()
    await storage.stop()


async def test_long_sql_is_stored_without_platform_truncation(settings, pool):
    """平台不再截断 SQL：3000 字符原文完整入库并原样读回。"""
    sql = "SELECT '" + "x" * 2991 + "'"
    assert len(sql) == 3000
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    await _store(settings, ts, [SessionSnapshot(session_id="1", sql_text=sql)])

    rows = await analytics.fetch_sessions_at(pool, 1, ts)
    assert rows[0]["sql_text"] == sql
    assert len(rows[0]["sql_text"]) == len(sql)


async def test_sql_preserves_newlines_and_indentation(settings, pool):
    """保留源库返回的原始换行与缩进，不压缩为一行。"""
    sql = "SELECT a,\n       b\n  FROM t\n WHERE id = 1"
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    await _store(settings, ts, [SessionSnapshot(session_id="1", sql_text=sql)])

    rows = await analytics.fetch_sessions_at(pool, 1, ts)
    assert rows[0]["sql_text"] == sql
    assert "\n" in rows[0]["sql_text"]
    assert "       b" in rows[0]["sql_text"]


async def test_same_sql_with_different_whitespace_stored_once(settings, pool):
    """仅空白不同的相同 SQL 只保存一份。"""
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    await _store(
        settings,
        ts,
        [
            SessionSnapshot(session_id="1", sql_text="SELECT a,\n  b FROM t"),
            SessionSnapshot(session_id="2", sql_text="SELECT  a, b   FROM t"),
        ],
    )

    from app.collectors.base import stable_sql_hash

    sql_hash = stable_sql_hash("SELECT  a, b   FROM t")
    assert stable_sql_hash("SELECT a,\n  b FROM t") == sql_hash
    count = await pool.fetchval("SELECT count(*) FROM sql_text WHERE hash = $1", sql_hash)
    assert count == 1


async def test_oracle_prefers_sql_fulltext(monkeypatch):
    """v2.7：Oracle 用 v$sqlarea 文本补全会话语句（不再 JOIN v$sql）。"""
    collector = OracleCollector(_conn())

    async def fake_fetch(sql: str, params=None, tolerate_error: bool = False, label=None):
        if sql == ORACLE_SESSION_SQL:
            return [
                {
                    "session_id": "1,2",
                    "db_user": "APP",
                    "client_addr": "h:1",
                    "status": "ACTIVE",
                    "wait_event": None,
                    "wait_class": None,
                    "seconds_in_wait": 0,
                    "blocking_session_id": None,
                    "blocker_serial": None,
                    "run_time_s": 1,
                    "sql_id": "abc123",
                    "sql_child_number": 0,
                }
            ]
        if "FROM v$sqlarea WHERE sql_id IN" in sql:
            assert params == ["abc123"]
            return [{"sql_id": "abc123", "sql_text": "SELECT 1\n  FROM dual"}]
        return []

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    sessions = await collector.fetch_sessions()
    assert sessions[0].sql_text == "SELECT 1\n  FROM dual"


def test_mysql_emits_sql_text_limit_metric():
    collector = MySQLCollector(_conn())
    metrics = collector.parse_metrics({}, {}, [], 0.0, "1024")
    values = {m.name: m.value for m in metrics}
    assert values["sql_text_limit_bytes"] == 1024.0


async def test_postgres_metric_sql_reads_sql_text_limit(pool):
    """真实 PG 的 track_activity_query_size 带单位（如 1kB），必须换算为字节。"""
    from app.collectors.postgresql import METRIC_SQL

    row = await pool.fetchrow(METRIC_SQL)
    assert row["track_activity_query_size"] > 0


def test_postgres_emits_sql_text_limit_metric():
    collector = PostgreSQLCollector(_conn())
    metrics = collector.parse_metrics([{"track_activity_query_size": 1024}], 0.0)
    values = {m.name: m.value for m in metrics}
    assert values["sql_text_limit_bytes"] == 1024.0


async def test_sessions_api_returns_sql_source_limit(client, auth_headers):
    created = await client.post(
        "/api/instances",
        json={
            "name": "sql-limit-pg",
            "db_type": "postgresql",
            "host": "127.0.0.1",
            "port": 55432,
            "database_name": "dbops_test",
            "username": "postgres",
            "password": "postgres",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    instance_id = created.json()["id"]

    ts = datetime.now(timezone.utc).replace(microsecond=0)
    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        ts,
        CollectionResult(
            sessions=[SessionSnapshot(session_id="1", sql_text="SELECT 1")],
            metrics=[
                MetricSample("blocking_sessions", 0.0),
                MetricSample("sql_text_limit_bytes", 1024.0),
            ],
        ),
    )
    await storage.flush()

    body = (
        await client.get(f"/api/instances/{instance_id}/sessions", headers=auth_headers)
    ).json()
    assert body["sql_source_limit"] == 1024
