"""v2.0 会话原始明细七维筛选测试（真实 PostgreSQL）。"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.collectors.base import CollectionResult, SessionSnapshot, stable_sql_hash
from app.services import analytics

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.seed_perf_data import seed_dataset  # noqa: E402

BASE = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)


async def _insert(
    pool,
    *,
    session_id: str,
    ts: datetime = BASE,
    sql_text: str | None = None,
    db_user: str = "alice",
    client_addr: str = "10.0.0.1",
    database_name: str = "db1",
    status: str = "active",
    wait_event: str | None = "Lock",
    wait_class: str | None = "LOCK",
    wait_ms: int = 100,
    blocking: str | None = None,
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
            "INSERT INTO session_snapshots (ts, instance_id, session_id, db_user, client_addr, "
            "database_name, status, wait_event, wait_class, wait_ms, blocking_session_id, sql_hash) "
            "VALUES ($1,1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
            ts,
            session_id,
            db_user,
            client_addr,
            database_name,
            status,
            wait_event,
            wait_class,
            wait_ms,
            blocking,
            sql_hash,
        )


async def _raw(pool, **filters):
    return await analytics.session_raw_page(
        pool,
        1,
        BASE - timedelta(minutes=1),
        BASE + timedelta(minutes=1),
        **filters,
    )


async def test_filter_each_dimension(pool):
    await _insert(pool, session_id="1", sql_text="SELECT 1", db_user="alice",
                  client_addr="10.0.0.1", database_name="db1", status="active",
                  wait_event="Lock", wait_class="LOCK")
    await _insert(pool, session_id="2", sql_text="SELECT 2", db_user="bob",
                  client_addr="10.0.0.2", database_name="db2", status="idle",
                  wait_event="ClientRead", wait_class="NETWORK")

    assert (await _raw(pool, db_user="ali"))["total"] == 1
    assert (await _raw(pool, db_user="ali"))["items"][0]["session_id"] == "1"
    assert (await _raw(pool, client_addr="10.0.0.2"))["items"][0]["session_id"] == "2"
    assert (await _raw(pool, database_name="DB2"))["items"][0]["session_id"] == "2"
    assert (await _raw(pool, status="idle"))["items"][0]["session_id"] == "2"
    assert (await _raw(pool, wait_event="Lock"))["items"][0]["session_id"] == "1"
    assert (await _raw(pool, wait_class="NETWORK"))["items"][0]["session_id"] == "2"


async def test_sql_keyword_matches_original_text(pool):
    await _insert(pool, session_id="1", sql_text="SELECT * FROM t WHERE id = 1")
    await _insert(pool, session_id="2", sql_text="SELECT * FROM t WHERE id = 2")

    result = await _raw(pool, sql_keyword="id = 1")
    assert result["total"] == 1
    assert result["items"][0]["session_id"] == "1"


async def test_filters_combine_with_blocking_only(pool):
    await _insert(pool, session_id="1", db_user="alice", wait_event=None, blocking=None)
    await _insert(pool, session_id="2", db_user="bob", wait_event="Lock", blocking="1")
    await _insert(pool, session_id="3", db_user="carol", wait_event=None, blocking=None,
                  sql_text="SELECT 3")

    all_rows = await _raw(pool, blocking_only=True)
    assert all_rows["total"] == 2

    combined = await _raw(pool, blocking_only=True, db_user="bob")
    assert combined["total"] == 1
    item = combined["items"][0]
    assert item["session_id"] == "2"
    assert item["blocker_session_id"] == "1"

    # 只按用户筛选时不受阻塞条件影响
    by_user = await _raw(pool, db_user="carol")
    assert by_user["total"] == 1
    assert by_user["items"][0]["session_id"] == "3"


async def test_blank_filters_ignored(pool):
    await _insert(pool, session_id="1", sql_text="SELECT 1", db_user="alice")

    baseline = await _raw(pool)
    blank = await _raw(
        pool,
        db_user=" ",
        client_addr="",
        database_name="",
        status="",
        wait_event="",
        wait_class="",
        sql_keyword="  ",
    )
    assert blank["total"] == baseline["total"]
    assert blank["items"] == baseline["items"]


async def test_keyword_filter_with_pagination(pool):
    for index in range(3):
        await _insert(pool, session_id=str(index + 1), sql_text=f"SELECT * FROM orders WHERE id = {index}")

    first = await _raw(pool, sql_keyword="orders", page=1, page_size=2)
    assert first["total"] == 3
    assert len(first["items"]) == 2

    second = await _raw(pool, sql_keyword="orders", page=2, page_size=2)
    assert len(second["items"]) == 1


async def test_default_query_hides_empty_sql_idle_sessions(pool):
    """v2.3：普通查询固定隐藏无 SQL 且与阻塞无关的历史会话。"""
    await _insert(pool, session_id="1", sql_text="SELECT 1")
    await _insert(pool, session_id="2", sql_text=None)
    await _insert(pool, session_id="3", sql_text=None, wait_event=None)
    await _insert(pool, session_id="4", sql_text=None, blocking="9")

    result = await _raw(pool)
    assert result["total"] == 2
    assert {item["session_id"] for item in result["items"]} == {"1", "4"}

    # 固定过滤后的 total 与分页一致
    paged = await _raw(pool, page=1, page_size=1)
    assert paged["total"] == 2
    assert len(paged["items"]) == 1


@pytest.mark.parametrize(
    ("db_type", "active_status", "inactive_status"),
    [
        ("oracle", "ACTIVE", "INACTIVE"),
        ("postgresql", "active", "idle"),
        ("mysql", "Query", "Sleep"),
        ("sqlserver", "running", "sleeping"),
    ],
)
async def test_active_only_matches_db_type_status(
    pool, db_type, active_status, inactive_status
):
    await _insert(pool, session_id="1", status=active_status, sql_text="SELECT 1")
    await _insert(pool, session_id="2", status=inactive_status, sql_text="SELECT 2")

    assert (await _raw(pool))["total"] == 2

    result = await _raw(pool, active_only=True, db_type=db_type)
    assert result["total"] == 1
    assert result["items"][0]["session_id"] == "1"


async def test_raw_filter_endpoint_passes_params(client, auth_headers):
    created = await client.post(
        "/api/instances",
        json={
            "name": "pg-raw-filter",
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

    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        BASE,
        CollectionResult(
            sessions=[
                SessionSnapshot(
                    session_id="1",
                    db_user="alice",
                    client_addr="10.0.0.1",
                    database_name="db1",
                    status="active",
                    wait_event="Lock",
                    wait_class="LOCK",
                    wait_ms=100,
                    sql_text="SELECT * FROM orders WHERE id = 1",
                ),
                SessionSnapshot(
                    session_id="2",
                    db_user="bob",
                    client_addr="10.0.0.2",
                    database_name="db2",
                    status="idle",
                    sql_text="SELECT 2",
                ),
            ]
        ),
    )
    await storage.flush()

    window = {
        "start": (BASE - timedelta(minutes=1)).isoformat(),
        "end": (BASE + timedelta(minutes=1)).isoformat(),
    }
    response = await client.get(
        f"/api/instances/{instance_id}/session-raw",
        headers=auth_headers,
        params={
            **window,
            "db_user": "ali",
            "client_addr": "10.0.0.1",
            "database_name": "db1",
            "status": "active",
            "wait_event": "Lock",
            "wait_class": "LOCK",
            "sql_keyword": "orders",
            "blocking_only": "false",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["session_id"] == "1"


async def test_raw_endpoint_fixed_filters_and_active_only(client, auth_headers):
    created = await client.post(
        "/api/instances",
        json={
            "name": "pg-raw-has-sql",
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

    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        BASE,
        CollectionResult(
            sessions=[
                SessionSnapshot(session_id="1", db_user="a", status="active",
                                sql_text="SELECT 1"),
                SessionSnapshot(session_id="2", db_user="a", status="active"),
                SessionSnapshot(session_id="3", db_user="a", status="idle",
                                sql_text="SELECT 3"),
                # 监控账号会话：普通查询固定过滤，快照下钻保留
                SessionSnapshot(session_id="4", db_user="postgres", status="active",
                                sql_text="select 1"),
            ]
        ),
    )
    await storage.flush()

    url = f"/api/instances/{instance_id}/session-raw"
    window = {
        "start": (BASE - timedelta(minutes=1)).isoformat(),
        "end": (BASE + timedelta(minutes=1)).isoformat(),
    }

    # v2.3：普通查询固定隐藏监控账号与空 SQL 空闲会话，请求不再携带 has_sql
    normal = await client.get(url, headers=auth_headers, params=window)
    assert normal.status_code == 200, normal.text
    assert normal.json()["total"] == 2
    assert {item["session_id"] for item in normal.json()["items"]} == {"1", "3"}

    active_only = await client.get(
        url, headers=auth_headers, params={**window, "active_only": "true"}
    )
    assert active_only.status_code == 200, active_only.text
    assert active_only.json()["total"] == 1
    assert {item["session_id"] for item in active_only.json()["items"]} == {"1"}

    # 快照精确下钻：保留空 SQL 会话，但仍过滤监控账号（v2.4）
    snapshot = await client.get(
        url,
        headers=auth_headers,
        params={**window, "at": BASE.isoformat(), "exact": "true"},
    )
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["total"] == 3
    assert {item["session_id"] for item in snapshot.json()["items"]} == {"1", "2", "3"}


async def test_exact_snapshot_hides_monitor_account_and_keeps_total(client, auth_headers):
    """v2.4：at + exact 快照下钻过滤监控账号，分页 total 与明细一致。"""
    created = await client.post(
        "/api/instances",
        json={
            "name": "pg-exact-monitor",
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

    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        BASE,
        CollectionResult(
            sessions=[
                SessionSnapshot(session_id="1", db_user="alice", sql_text="SELECT 1"),
                SessionSnapshot(session_id="2", db_user="postgres", sql_text="select 1"),
                SessionSnapshot(session_id="3", db_user="postgres", sql_text="use master"),
                SessionSnapshot(session_id="4", db_user="bob", sql_text=None),
            ]
        ),
    )
    await storage.flush()

    url = f"/api/instances/{instance_id}/session-raw"
    response = await client.get(
        url,
        headers=auth_headers,
        params={"at": BASE.isoformat(), "exact": "true", "page_size": 2},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    # 监控账号 2/3 被过滤；空 SQL 业务会话 4 在快照下钻中保留
    assert body["total"] == 2
    assert len(body["items"]) == 2
    assert {item["session_id"] for item in body["items"]} == {"1", "4"}

    page2 = await client.get(
        url,
        headers=auth_headers,
        params={"at": BASE.isoformat(), "exact": "true", "page": 2, "page_size": 2},
    )
    assert page2.status_code == 200, page2.text
    assert page2.json()["total"] == 2
    assert page2.json()["items"] == []


async def _create_range_instance(client, auth_headers) -> int:
    created = await client.post(
        "/api/instances",
        json={
            "name": "raw-ranges",
            "db_type": "sqlserver",
            "host": "127.0.0.1",
            "port": 1433,
            "database_name": "dbops_test",
            "username": "sa",
            "password": "postgres",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def test_raw_four_ranges_total_and_pagination_consistent(client, auth_headers):
    """v2.5：四段区间的 total 与分页明细一致，阻塞筛选条数保持 2 行/时刻。"""
    instance_id = await _create_range_instance(client, auth_headers)
    pool = client.app.state.storage.pool  # type: ignore[attr-defined]
    seeded = await seed_dataset(
        pool,
        [instance_id],
        days=3,
        sessions_per_tick=4,
        template_count=4,
        with_metrics=False,
    )
    end: datetime = seeded["end"]
    first_tick: datetime = seeded["start"]
    last_tick = end - timedelta(seconds=5)

    windows = {
        "today": (end - timedelta(days=1), end),
        "yesterday": (end - timedelta(days=2), end - timedelta(days=1)),
        "before_yesterday": (end - timedelta(days=3), end - timedelta(days=2)),
        "last_7_days": (end - timedelta(days=7), end),
    }
    url = f"/api/instances/{instance_id}/session-raw"

    for name, (start, stop) in windows.items():
        expected_ticks = (
            int((min(stop, last_tick) - max(start, first_tick)).total_seconds() // 5) + 1
        )
        params = {
            "start": start.isoformat(),
            "end": stop.isoformat(),
            "page": 1,
            "page_size": 200,
        }
        response = await client.get(url, params=params, headers=auth_headers)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total"] == expected_ticks * 4, name
        assert len(body["items"]) == min(200, body["total"]), name

        # 末页条数与 total 对齐，分页无遗漏/重复
        last_page = (body["total"] + 199) // 200
        last = await client.get(
            url, params={**params, "page": last_page}, headers=auth_headers
        )
        assert last.status_code == 200, last.text
        assert len(last.json()["items"]) == body["total"] - 200 * (last_page - 1), name

        blocking = await client.get(
            url,
            params={**params, "blocking_only": "true"},
            headers=auth_headers,
        )
        assert blocking.status_code == 200, blocking.text
        assert blocking.json()["total"] == expected_ticks * 2, name
