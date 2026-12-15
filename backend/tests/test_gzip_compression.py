"""v2.5：大响应体 gzip 压缩验证（概览/会话接口）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.collectors.base import CollectionResult, MetricSample, SessionSnapshot


def _ts(offset_s: int) -> datetime:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return now - timedelta(seconds=now.second % 5) - timedelta(seconds=offset_s)


async def test_large_session_response_is_gzipped(client, auth_headers):
    created = await client.post(
        "/api/instances",
        json={
            "name": "gzip-check",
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
    instance_id = created.json()["id"]

    sessions = [
        SessionSnapshot(
            session_id=f"s{index:03d}",
            db_user="app",
            client_addr=f"10.0.1.{index % 20}",
            status="running",
            wait_event="CXPACKET",
            wait_class="OTHER",
            wait_ms=100 + index,
            sql_text=f"SELECT * FROM perf_table WHERE id = {index}",
        )
        for index in range(80)
    ]
    ts = _ts(0)
    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        ts,
        CollectionResult(
            sessions=sessions,
            metrics=[MetricSample("sessions_active", float(len(sessions)))],
        ),
    )
    await storage.flush()

    response = await client.get(
        f"/api/instances/{instance_id}/session-raw",
        params={
            "start": (ts - timedelta(minutes=1)).isoformat(),
            "end": (ts + timedelta(minutes=1)).isoformat(),
            "page_size": 200,
        },
        headers={**auth_headers, "Accept-Encoding": "gzip"},
    )
    assert response.status_code == 200, response.text
    assert response.headers.get("content-encoding") == "gzip"
    assert len(response.json()["items"]) == 80
