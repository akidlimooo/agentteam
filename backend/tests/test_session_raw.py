"""v1.7 会话原始明细接口测试（真实 PostgreSQL）。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import CollectionResult, SessionSnapshot, stable_sql_hash
from app.services import analytics

BASE = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)


async def _insert(
    pool,
    *,
    ts: datetime,
    session_id: str,
    instance_id: int = 1,
    sql_text: str | None = None,
    blocking: str | None = None,
    wait_event: str | None = "Lock",
    wait_ms: int | None = 100,
    database_name: str = "db1",
    cpu_delta: int | None = None,
    logical_delta: int | None = None,
) -> None:
    sql_hash = None
    async with pool.acquire() as conn:
        if sql_text is not None:
            sql_hash = stable_sql_hash(sql_text)
            await conn.execute(
                "INSERT INTO sql_text (hash, text) VALUES ($1,$2) ON CONFLICT DO NOTHING",
                sql_hash,
                sql_text,
            )
        await conn.execute(
            "INSERT INTO session_snapshots (ts, instance_id, session_id, database_name, status, "
            "wait_event, wait_resource, wait_ms, blocking_session_id, sql_hash, cpu_delta_ms, "
            "logical_reads_delta) VALUES ($1,$2,$3,$4,'active',$5,'lock',$6,$7,$8,$9,$10)",
            ts,
            instance_id,
            session_id,
            database_name,
            wait_event,
            wait_ms,
            blocking,
            sql_hash,
            cpu_delta,
            logical_delta,
        )


async def _page(pool, **kwargs):
    return await analytics.session_raw_page(
        pool, 1, BASE - timedelta(minutes=1), BASE + timedelta(minutes=1), **kwargs
    )


async def test_raw_returns_all_sessions_with_sql(pool):
    await _insert(pool, ts=BASE, session_id="1", wait_event=None, wait_ms=0, sql_text="SELECT 1")
    await _insert(pool, ts=BASE, session_id="2", sql_text="SELECT 2")
    await _insert(pool, ts=BASE, session_id="3", wait_event=None, wait_ms=0, sql_text="SELECT 3")

    result = await _page(pool)
    assert result["total"] == 3
    assert {item["session_id"] for item in result["items"]} == {"1", "2", "3"}


async def test_raw_blocking_only_keeps_blocker_and_blocked(pool):
    await _insert(pool, ts=BASE, session_id="1", wait_event=None, wait_ms=None)
    await _insert(pool, ts=BASE, session_id="2", blocking="1")
    await _insert(pool, ts=BASE, session_id="3", wait_event=None, wait_ms=None)

    result = await _page(pool, blocking_only=True)
    assert result["total"] == 2
    assert {item["session_id"] for item in result["items"]} == {"1", "2"}


async def test_raw_blocker_association(pool):
    await _insert(pool, ts=BASE, session_id="1", sql_text="UPDATE t SET a = 1", wait_event=None)
    await _insert(pool, ts=BASE, session_id="2", blocking="1", sql_text="SELECT 1")

    result = await _page(pool, blocking_only=True)
    blocked = next(item for item in result["items"] if item["session_id"] == "2")
    assert blocked["blocker_session_id"] == "1"
    assert blocked["blocker_sql"] == "UPDATE t SET a = 1"


async def test_raw_lists_multiple_blocked_sessions(pool):
    await _insert(pool, ts=BASE, session_id="1", sql_text="UPDATE t SET a = 1", wait_event=None)
    await _insert(pool, ts=BASE, session_id="2", blocking="1", sql_text="SELECT 2")
    await _insert(pool, ts=BASE, session_id="3", blocking="1", sql_text="SELECT 3")

    result = await _page(pool, blocking_only=True)
    blocker = next(item for item in result["items"] if item["session_id"] == "1")
    assert "2|SELECT 2" in blocker["blocked_sessions"]
    assert "3|SELECT 3" in blocker["blocked_sessions"]


async def test_raw_missing_blocker_does_not_fail(pool):
    await _insert(pool, ts=BASE, session_id="2", blocking="999")

    result = await _page(pool, blocking_only=True)
    item = result["items"][0]
    assert item["blocker_session_id"] == "999"
    assert item["blocker_sql"] is None
    assert item["blocked_sessions"] is None


async def test_raw_delta_fields(pool):
    await _insert(pool, ts=BASE, session_id="1", cpu_delta=5, logical_delta=9, sql_text="SELECT 1")

    item = (await _page(pool))["items"][0]
    assert item["cpu_delta_ms"] == 5
    assert item["logical_reads_delta"] == 9


async def test_raw_sort_and_pagination(pool):
    await _insert(pool, ts=BASE, session_id="1", wait_ms=300, sql_text="SELECT 1")
    await _insert(pool, ts=BASE + timedelta(seconds=5), session_id="2", wait_ms=100, sql_text="SELECT 2")
    await _insert(pool, ts=BASE + timedelta(seconds=10), session_id="3", wait_ms=200, sql_text="SELECT 3")
    await _insert(pool, ts=BASE + timedelta(seconds=15), session_id="4", wait_ms=400, sql_text="SELECT 4")

    asc = await _page(pool, sort_by="ts", sort_order="asc")
    assert [item["session_id"] for item in asc["items"]] == ["1", "2", "3", "4"]

    desc = await _page(pool, sort_by="ts", sort_order="desc")
    assert [item["session_id"] for item in desc["items"]] == ["4", "3", "2", "1"]

    by_wait = await _page(pool, sort_by="wait_ms", sort_order="asc")
    assert [item["session_id"] for item in by_wait["items"]] == ["2", "3", "1", "4"]

    paged = await _page(
        pool, sort_by="wait_ms", sort_order="asc", page=2, page_size=2
    )
    assert paged["total"] == 4
    assert [item["session_id"] for item in paged["items"]] == ["1", "4"]


async def _create_instance(client, auth_headers, name: str) -> int:
    created = await client.post(
        "/api/instances",
        json={
            "name": name,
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
    return int(created.json()["id"])


async def test_raw_endpoint_blocking_only_and_params(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers, "pg-raw")
    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        BASE,
        CollectionResult(
            sessions=[
                SessionSnapshot(session_id="1", wait_event=None, sql_text="UPDATE t SET a = 1"),
                SessionSnapshot(session_id="2", blocking_session_id="1", sql_text="SELECT 1"),
                SessionSnapshot(session_id="3", wait_event=None, sql_text="SELECT 2"),
            ]
        ),
    )
    await storage.flush()

    window = {
        "start": (BASE - timedelta(minutes=1)).isoformat(),
        "end": (BASE + timedelta(minutes=1)).isoformat(),
    }
    url = f"/api/instances/{instance_id}/session-raw"
    all_rows = await client.get(url, headers=auth_headers, params=window)
    assert all_rows.status_code == 200, all_rows.text
    body = all_rows.json()
    assert body["total"] == 3
    assert len(body["unsupported_fields"]) == 4

    blocked = await client.get(
        url, headers=auth_headers, params={**window, "blocking_only": "true"}
    )
    assert blocked.status_code == 200
    blocked_body = blocked.json()
    assert blocked_body["total"] == 2
    assert {item["session_id"] for item in blocked_body["items"]} == {"1", "2"}

    for params in (
        {**window, "sort_by": "bad"},
        {**window, "sort_order": "bad"},
        {"start": BASE.isoformat(), "end": (BASE - timedelta(minutes=5)).isoformat()},
        {"page_size": 201},
    ):
        response = await client.get(url, headers=auth_headers, params=params)
        assert response.status_code == 422, response.text


async def _seed_blocking_instance(client, auth_headers, name: str) -> tuple[int, dict[str, str]]:
    instance_id = await _create_instance(client, auth_headers, name)
    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        BASE,
        CollectionResult(
            sessions=[
                SessionSnapshot(session_id="1", wait_event=None, sql_text="UPDATE t SET a = 1"),
                SessionSnapshot(session_id="2", blocking_session_id="1", sql_text="SELECT 1"),
                SessionSnapshot(session_id="3", blocking_session_id="1", sql_text="SELECT 2"),
                SessionSnapshot(session_id="4", wait_event=None, sql_text="SELECT 3"),
            ]
        ),
    )
    await storage.flush()
    window = {
        "start": (BASE - timedelta(minutes=1)).isoformat(),
        "end": (BASE + timedelta(minutes=1)).isoformat(),
    }
    return instance_id, window


async def test_page_two_reuses_count_within_ttl(client, auth_headers, monkeypatch):
    """1.2：翻页只重新取当页，TTL 内不重复执行全量计数。"""
    instance_id, window = await _seed_blocking_instance(client, auth_headers, "pg-count-cache")
    calls = {"count": 0}
    original = analytics.session_raw_total

    async def _counting(*args, **kwargs):
        calls["count"] += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(analytics, "session_raw_total", _counting)
    url = f"/api/instances/{instance_id}/session-raw"
    params = {**window, "blocking_only": "true", "page_size": 1}

    first = await client.get(url, headers=auth_headers, params={**params, "page": 1})
    assert first.status_code == 200, first.text
    assert first.json()["total"] == 3
    second = await client.get(url, headers=auth_headers, params={**params, "page": 2})
    assert second.status_code == 200, second.text
    assert second.json()["total"] == 3
    assert calls["count"] == 1
    assert first.json()["items"][0]["session_id"] != second.json()["items"][0]["session_id"]


async def test_refresh_invalidates_count_and_page_cache(client, auth_headers, monkeypatch):
    """1.2：refresh=true 同时失效计数与当页缓存，重新执行全量计数。"""
    instance_id, window = await _seed_blocking_instance(client, auth_headers, "pg-count-refresh")
    calls = {"count": 0}
    original = analytics.session_raw_total

    async def _counting(*args, **kwargs):
        calls["count"] += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(analytics, "session_raw_total", _counting)
    url = f"/api/instances/{instance_id}/session-raw"
    params = {**window, "blocking_only": "true", "page": 1}

    assert (await client.get(url, headers=auth_headers, params=params)).status_code == 200
    assert calls["count"] == 1
    refreshed = await client.get(
        url, headers=auth_headers, params={**params, "refresh": "true"}
    )
    assert refreshed.status_code == 200, refreshed.text
    assert calls["count"] == 2


async def test_metadata_and_page_run_concurrently_when_safe(client, auth_headers, monkeypatch):
    """1.2：与主查询相互独立的元数据（SQL 文本上限）并行执行，不额外串行等待。"""
    instance_id = await _create_instance(client, auth_headers, "pg-concurrent")
    entered = {"count": 0}
    both_started = asyncio.Event()
    original_summary = analytics.session_summary_page
    original_limit = analytics.sql_source_limit

    async def _wait_both() -> None:
        entered["count"] += 1
        if entered["count"] >= 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=1.0)

    async def _summary(*args, **kwargs):
        await _wait_both()
        return await original_summary(*args, **kwargs)

    async def _limit(*args, **kwargs):
        await _wait_both()
        return await original_limit(*args, **kwargs)

    monkeypatch.setattr(analytics, "session_summary_page", _summary)
    monkeypatch.setattr(analytics, "sql_source_limit", _limit)

    response = await client.get(
        f"/api/instances/{instance_id}/session-summary",
        headers=auth_headers,
        params={
            "start": (BASE - timedelta(minutes=1)).isoformat(),
            "end": (BASE + timedelta(minutes=1)).isoformat(),
        },
    )
    assert response.status_code == 200, response.text
    assert entered["count"] == 2
