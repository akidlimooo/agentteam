"""E4：等待事件会话明细接口测试（分页、排序、筛选、校验）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.collectors.base import CollectionResult, MetricSample, SessionSnapshot
from app.core.timeutil import align_to_interval


def _base_ts() -> datetime:
    return align_to_interval(datetime.now(timezone.utc), 5) - timedelta(seconds=60)


def _q(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


async def _seed(client, auth_headers, ticks: int = 6) -> tuple[int, datetime]:
    created = await client.post(
        "/api/instances",
        json={
            "name": "wait-sessions-pg",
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
    start = _base_ts()
    for tick in range(ticks):
        sessions = [
            SessionSnapshot(
                session_id="w1",
                db_user="app",
                client_addr="10.0.0.1",
                status="active",
                wait_event="db file sequential read",
                wait_class="IO",
                wait_resource="file",
                wait_ms=1000 + tick * 100,
                sql_text="SELECT * FROM t\n WHERE id = 1",
            ),
            SessionSnapshot(
                session_id="w2",
                db_user="app",
                client_addr="10.0.0.2",
                status="active",
                wait_event="enq: TX - row lock contention",
                wait_class="LOCK",
                wait_resource="lock",
                wait_ms=5000,
                sql_text="UPDATE t SET a=1",
            ),
            SessionSnapshot(
                session_id="idle-1",
                db_user="app",
                client_addr="10.0.0.3",
                status="idle",
                sql_text="SELECT 1",
            ),
        ]
        storage.enqueue(
            instance_id,
            start + timedelta(seconds=tick * 5),
            CollectionResult(
                sessions=sessions,
                metrics=[
                    MetricSample("blocking_sessions", 0.0),
                    MetricSample("sql_text_limit_bytes", 1024.0),
                ],
            ),
        )
    await storage.flush()
    return instance_id, start


async def test_wait_sessions_default_sort_and_pagination(client, auth_headers):
    instance_id, _ = await _seed(client, auth_headers)
    response = await client.get(
        f"/api/instances/{instance_id}/wait-sessions", headers=auth_headers
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 12  # 2 个等待会话 × 6 个采集点
    assert body["page"] == 1 and body["page_size"] == 50
    assert body["sql_source_limit"] == 1024
    # 默认按等待时长倒序：5000ms 的 w2 排在前面
    assert body["items"][0]["session_id"] == "w2"
    assert body["items"][0]["wait_ms"] == 5000
    assert body["items"][0]["sql_source_limit"] == 1024
    w1 = next(item for item in body["items"] if item["session_id"] == "w1")
    assert "\n" in w1["sql_text"]

    second = await client.get(
        f"/api/instances/{instance_id}/wait-sessions?page=2&page_size=3",
        headers=auth_headers,
    )
    page2 = second.json()
    assert page2["total"] == 12
    assert len(page2["items"]) == 3
    assert [i["ts"] for i in page2["items"]] != [i["ts"] for i in body["items"][:3]]


async def test_wait_sessions_event_filter(client, auth_headers):
    instance_id, _ = await _seed(client, auth_headers)
    body = (
        await client.get(
            f"/api/instances/{instance_id}/wait-sessions"
            "?event=db file sequential read&page_size=100",
            headers=auth_headers,
        )
    ).json()
    assert body["total"] == 6
    assert {item["wait_event"] for item in body["items"]} == {"db file sequential read"}


async def test_wait_sessions_sort_by_ts_and_wait_ms(client, auth_headers):
    instance_id, start = await _seed(client, auth_headers)
    earliest = (
        await client.get(
            f"/api/instances/{instance_id}/wait-sessions?sort_by=ts&sort_order=asc",
            headers=auth_headers,
        )
    ).json()
    assert datetime.fromisoformat(earliest["items"][0]["ts"]) == start

    shortest = (
        await client.get(
            f"/api/instances/{instance_id}/wait-sessions?sort_by=wait_ms&sort_order=asc",
            headers=auth_headers,
        )
    ).json()
    assert shortest["items"][0]["wait_ms"] == 1000


async def test_wait_sessions_window_restricts_rows(client, auth_headers):
    instance_id, start = await _seed(client, auth_headers)
    # 窗口只覆盖第一个采集点
    body = (
        await client.get(
            f"/api/instances/{instance_id}/wait-sessions"
            f"?start={_q(start)}&end={_q(start)}",
            headers=auth_headers,
        )
    ).json()
    assert body["total"] == 2
    assert {item["session_id"] for item in body["items"]} == {"w1", "w2"}


async def test_wait_sessions_validation(client, auth_headers):
    instance_id, start = await _seed(client, auth_headers)
    bad_sort = await client.get(
        f"/api/instances/{instance_id}/wait-sessions?sort_by=db_user", headers=auth_headers
    )
    assert bad_sort.status_code == 422

    bad_size = await client.get(
        f"/api/instances/{instance_id}/wait-sessions?page_size=201", headers=auth_headers
    )
    assert bad_size.status_code == 422

    bad_window = await client.get(
        f"/api/instances/{instance_id}/wait-sessions"
        f"?start={_q(start + timedelta(seconds=10))}&end={_q(start)}",
        headers=auth_headers,
    )
    assert bad_window.status_code == 422
