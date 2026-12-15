"""v1.7 会话汇总数据接口测试（真实 PostgreSQL）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import CollectionResult, SessionSnapshot
from app.services import analytics

BASE = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)


async def _insert_snapshot(
    pool,
    *,
    ts: datetime,
    session_id: str,
    instance_id: int = 1,
    database_name: str | None = "db1",
    wait_event: str | None = "Lock",
    wait_ms: int = 100,
    sql_hash: int | None = 1,
    template_hash: int | None = 100,
    cpu_delta: int | None = None,
    logical_delta: int | None = None,
    physical_reads_delta: int | None = None,
    physical_writes_delta: int | None = None,
) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO session_snapshots (ts, instance_id, session_id, database_name, "
            "wait_event, wait_ms, sql_hash, sql_template_hash, cpu_delta_ms, "
            "logical_reads_delta, physical_reads_delta, physical_writes_delta) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)",
            ts,
            instance_id,
            session_id,
            database_name,
            wait_event,
            wait_ms,
            sql_hash,
            template_hash,
            cpu_delta,
            logical_delta,
            physical_reads_delta,
            physical_writes_delta,
        )


async def _create_instance(client, auth_headers, name: str, db_type: str) -> int:
    created = await client.post(
        "/api/instances",
        json={
            "name": name,
            "db_type": db_type,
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


async def test_summary_endpoint_capability(client, auth_headers):
    window = {
        "start": (BASE - timedelta(minutes=1)).isoformat(),
        "end": (BASE + timedelta(minutes=1)).isoformat(),
    }
    storage = client.app.state.storage  # type: ignore[attr-defined]
    pg_id = await _create_instance(client, auth_headers, "pg-summary", "postgresql")
    storage.enqueue(
        pg_id,
        BASE,
        CollectionResult(
            sessions=[
                SessionSnapshot(
                    session_id="1",
                    database_name="dbops_test",
                    wait_event="Lock",
                    wait_ms=10,
                    sql_text="SELECT * FROM t WHERE id = 1",
                )
            ]
        ),
    )
    await storage.flush()

    response = await client.get(
        f"/api/instances/{pg_id}/session-summary", headers=auth_headers, params=window
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["wait_count"] == 1
    assert len(body["unsupported_fields"]) == 4
    assert {item["field"] for item in body["unsupported_fields"]} == {
        "cpu_ms",
        "logical_reads",
        "physical_reads",
        "physical_writes",
    }

    mssql_id = await _create_instance(client, auth_headers, "mssql-summary", "sqlserver")
    response = await client.get(
        f"/api/instances/{mssql_id}/session-summary", headers=auth_headers, params=window
    )
    assert response.status_code == 200
    assert response.json()["unsupported_fields"] == []


async def test_summary_endpoint_rejects_invalid_params(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers, "pg-invalid", "postgresql")
    url = f"/api/instances/{instance_id}/session-summary"

    response = await client.get(url, headers=auth_headers, params={"sort_by": "bad"})
    assert response.status_code == 422

    response = await client.get(url, headers=auth_headers, params={"page_size": 201})
    assert response.status_code == 422

    response = await client.get(
        url,
        headers=auth_headers,
        params={
            "start": BASE.isoformat(),
            "end": (BASE - timedelta(minutes=5)).isoformat(),
        },
    )
    assert response.status_code == 422



async def test_summary_merges_parameterized_rows(pool):
    await _insert_snapshot(pool, ts=BASE, session_id="s1", sql_hash=1, template_hash=100)
    await _insert_snapshot(pool, ts=BASE, session_id="s2", sql_hash=2, template_hash=100)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO sql_templates (hash, text) VALUES (100, 'SELECT * FROM t WHERE id = ?')"
        )

    # v2.4：默认按原样 SQL 分组，不合并
    default = await analytics.session_summary_page(
        pool, 1, BASE - timedelta(minutes=1), BASE + timedelta(minutes=1)
    )
    assert default["total"] == 2

    # 开启参数化后按模板合并
    result = await analytics.session_summary_page(
        pool,
        1,
        BASE - timedelta(minutes=1),
        BASE + timedelta(minutes=1),
        parameterize_sql=True,
    )
    assert result["total"] == 1
    item = result["items"][0]
    assert item["wait_count"] == 2
    assert item["sql_text"] == "SELECT * FROM t WHERE id = ?"


async def test_summary_wait_stats_and_filter(pool):
    # 无等待事件的采样不参与统计
    await _insert_snapshot(
        pool, ts=BASE, session_id="s0", wait_event=None, wait_ms=0, template_hash=1
    )
    await _insert_snapshot(pool, ts=BASE, session_id="s1", wait_ms=100, template_hash=1)
    await _insert_snapshot(pool, ts=BASE, session_id="s2", wait_ms=300, template_hash=1)

    result = await analytics.session_summary_page(
        pool, 1, BASE - timedelta(minutes=1), BASE + timedelta(minutes=1)
    )
    item = result["items"][0]
    assert item["wait_count"] == 2
    assert item["avg_wait_ms"] == pytest.approx(200.0)
    assert item["max_wait_ms"] == 300
    assert item["min_wait_ms"] == 100


async def test_summary_groups_by_database(pool):
    await _insert_snapshot(pool, ts=BASE, session_id="s1", database_name="db1", template_hash=1)
    await _insert_snapshot(pool, ts=BASE, session_id="s2", database_name="db2", template_hash=1)

    result = await analytics.session_summary_page(
        pool, 1, BASE - timedelta(minutes=1), BASE + timedelta(minutes=1)
    )
    assert result["total"] == 2
    assert {item["database_name"] for item in result["items"]} == {"db1", "db2"}


async def test_summary_delta_stats(pool):
    # None 增量不参与平均/最大/最小
    await _insert_snapshot(
        pool,
        ts=BASE,
        session_id="s1",
        template_hash=1,
        cpu_delta=10,
        logical_delta=5,
        physical_reads_delta=1,
        physical_writes_delta=2,
    )
    await _insert_snapshot(
        pool,
        ts=BASE,
        session_id="s2",
        template_hash=1,
        cpu_delta=30,
        logical_delta=15,
        physical_reads_delta=3,
        physical_writes_delta=4,
    )
    await _insert_snapshot(pool, ts=BASE, session_id="s3", template_hash=1)

    item = (
        await analytics.session_summary_page(
            pool, 1, BASE - timedelta(minutes=1), BASE + timedelta(minutes=1)
        )
    )["items"][0]
    assert item["avg_cpu_ms"] == pytest.approx(20.0)
    assert item["max_cpu_ms"] == 30
    assert item["min_cpu_ms"] == 10
    assert item["avg_logical_reads"] == pytest.approx(10.0)
    assert item["avg_physical_reads"] == pytest.approx(2.0)
    assert item["avg_physical_writes"] == pytest.approx(3.0)


async def test_summary_old_rows_group_by_sql_hash(pool):
    # 升级前数据没有模板哈希：按 sql_hash 归并，仍可查看
    await _insert_snapshot(pool, ts=BASE, session_id="s1", sql_hash=777, template_hash=None)
    await _insert_snapshot(pool, ts=BASE, session_id="s2", sql_hash=777, template_hash=None)
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO sql_text (hash, text) VALUES (777, 'SELECT * FROM old WHERE id = ?')"
        )

    result = await analytics.session_summary_page(
        pool, 1, BASE - timedelta(minutes=1), BASE + timedelta(minutes=1)
    )
    assert result["total"] == 1
    item = result["items"][0]
    assert item["wait_count"] == 2
    assert item["sql_text"] == "SELECT * FROM old WHERE id = ?"


async def test_summary_sort_and_pagination(pool):
    for index, count in enumerate((1, 3, 2), start=1):
        for n in range(count):
            await _insert_snapshot(
                pool,
                ts=BASE,
                session_id=f"g{index}-{n}",
                sql_hash=index,
                template_hash=index,
            )

    first = await analytics.session_summary_page(
        pool,
        1,
        BASE - timedelta(minutes=1),
        BASE + timedelta(minutes=1),
        page=1,
        page_size=2,
        sort_by="wait_count",
        sort_order="asc",
    )
    assert first["total"] == 3
    assert [item["wait_count"] for item in first["items"]] == [1, 2]

    second = await analytics.session_summary_page(
        pool,
        1,
        BASE - timedelta(minutes=1),
        BASE + timedelta(minutes=1),
        page=2,
        page_size=2,
        sort_by="wait_count",
        sort_order="asc",
    )
    assert [item["wait_count"] for item in second["items"]] == [3]

    desc = await analytics.session_summary_page(
        pool,
        1,
        BASE - timedelta(minutes=1),
        BASE + timedelta(minutes=1),
        sort_by="wait_count",
        sort_order="desc",
    )
    assert [item["wait_count"] for item in desc["items"]] == [3, 2, 1]
