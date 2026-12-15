"""v2.7：Oracle 采集不再每轮全量访问 v$sql。"""

from __future__ import annotations

import pytest

from app.collectors.base import InstanceConn
from app.collectors.oracle import (
    CAPACITY_INTERVAL_S,
    MAX_SQL_TEXT_PER_CYCLE,
    SESSION_SQL,
    OracleCollector,
)

pytestmark = pytest.mark.asyncio


def _collector() -> OracleCollector:
    conn = InstanceConn(
        host="10.0.0.1", port=1521, database="ORCL", username="monitor", password="secret"
    )
    return OracleCollector(conn, timeout_s=1.0)


def test_session_sql_has_no_vsql_join() -> None:
    assert "v$sql " not in SESSION_SQL
    assert "LEFT JOIN v$sql" not in SESSION_SQL
    assert "q.sql_text" not in SESSION_SQL
    assert "s.sql_id" in SESSION_SQL


async def test_text_query_uses_vsqlarea(monkeypatch) -> None:
    collector = _collector()
    calls: list[str] = []

    async def fake_fetch(sql, params=None, tolerate_error=False, label=None):
        calls.append(sql)
        return [{"sql_id": params[0], "sql_text": "select 1 from dual"}]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)

    result = await collector._fetch_sql_texts(["abc"])
    assert result["abc"] == "select 1 from dual"
    assert any("v$sqlarea" in sql for sql in calls)
    assert all("v$sql " not in sql for sql in calls)


async def test_text_cache_skips_second_query(monkeypatch) -> None:
    collector = _collector()
    calls: list[list] = []

    async def fake_fetch(sql, params=None, tolerate_error=False, label=None):
        calls.append(list(params))
        return [{"sql_id": sid, "sql_text": f"text-{sid}"} for sid in params]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)

    first = await collector._fetch_sql_texts(["a", "b"])
    second = await collector._fetch_sql_texts(["a", "b"])

    assert first == second == {"a": "text-a", "b": "text-b"}
    assert len(calls) == 1


async def test_new_sql_ids_capped_per_cycle(monkeypatch) -> None:
    collector = _collector()
    calls: list[list] = []

    async def fake_fetch(sql, params=None, tolerate_error=False, label=None):
        calls.append(list(params))
        return [{"sql_id": sid, "sql_text": "t"} for sid in params]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)

    ids = [f"id{i}" for i in range(MAX_SQL_TEXT_PER_CYCLE + 5)]
    await collector._fetch_sql_texts(ids)

    assert len(calls) == 1
    assert len(calls[0]) == MAX_SQL_TEXT_PER_CYCLE


async def test_full_text_uses_dbms_lob_substr(monkeypatch) -> None:
    collector = _collector()
    calls: list[str] = []

    async def fake_fetch(sql, params=None, tolerate_error=False, label=None):
        calls.append(sql)
        return [{"sql_fulltext": "select 1"}]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)

    assert await collector.fetch_sql_text("abc") == "select 1"
    assert "DBMS_LOB.SUBSTR" in calls[0]
    assert "v$sqlarea" in calls[0]


async def test_capacity_is_rate_limited(monkeypatch) -> None:
    collector = _collector()
    calls: list[str] = []

    async def fake_fetch(sql, params=None, tolerate_error=False, label=None):
        calls.append(sql)
        return [{"used_bytes": 1, "total_bytes": 2}]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)

    await collector.fetch_optional_metrics()
    await collector.fetch_optional_metrics()  # 5 分钟窗口内不再查询

    assert len(calls) == 1
    assert CAPACITY_INTERVAL_S == 300.0
