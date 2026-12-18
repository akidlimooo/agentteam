"""1.2 P2：会话查询超时路径的可观测性测试（真实 PostgreSQL + ASGI 客户端）。"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import CollectionResult, SessionSnapshot
from app.services import analytics

BASE = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)


async def _create_instance(client, auth_headers, name: str = "timeout-inst") -> int:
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
    return created.json()["id"]


def _window() -> dict[str, str]:
    return {
        "start": (BASE - timedelta(days=7)).isoformat(),
        "end": BASE.isoformat(),
    }


async def test_timeout_returns_504_with_context_log(
    client, auth_headers, monkeypatch, caplog
) -> None:
    instance_id = await _create_instance(client, auth_headers)

    async def _raise_timeout(*args, **kwargs):
        raise asyncio.TimeoutError

    monkeypatch.setattr(analytics, "session_raw_page", _raise_timeout)
    monkeypatch.setattr(analytics, "session_raw_total", _raise_timeout, raising=False)

    with caplog.at_level(logging.WARNING, logger="app.api.instance_detail"):
        response = await client.get(
            f"/api/instances/{instance_id}/session-raw",
            headers=auth_headers,
            params={
                **_window(),
                "blocking_only": "true",
                "page": 2,
                "page_size": 50,
                "db_user": "alice",
                "refresh": "true",
            },
        )

    assert response.status_code == 504, response.text
    assert "查询超时" in response.json()["detail"]
    # 504 也应带耗时头，便于现场判断是后端慢还是网络慢
    assert "x-elapsed-ms" in {key.lower() for key in response.headers}

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "session-raw" in messages
    assert "total_ms=" in messages and "db_ms=" in messages
    assert "range=" in messages
    assert "page=2" in messages
    assert "page_size=50" in messages
    assert "blocking_only=True" in messages
    assert "filters=1" in messages
    assert "keyword=False" in messages


async def test_timeout_does_not_write_query_cache(client, auth_headers, monkeypatch) -> None:
    instance_id = await _create_instance(client, auth_headers)
    calls = {"count": 0, "total": 0}

    async def _raise_total(*args, **kwargs):
        calls["total"] += 1
        raise asyncio.TimeoutError

    async def _ok_page(*args, **kwargs):
        calls["count"] += 1
        return {"total": 0, "items": []}

    monkeypatch.setattr(analytics, "session_raw_total", _raise_total, raising=False)
    monkeypatch.setattr(analytics, "session_raw_page", _ok_page)

    url = f"/api/instances/{instance_id}/session-raw"
    for _ in range(2):
        response = await client.get(
            url, headers=auth_headers, params={**_window(), "blocking_only": "true"}
        )
        assert response.status_code == 504, response.text
    # 超时结果不写缓存：两次请求都会真正执行计数
    assert calls["total"] == 2
    assert calls["count"] == 0


async def test_summary_timeout_logs_context(client, auth_headers, monkeypatch, caplog) -> None:
    instance_id = await _create_instance(client, auth_headers, "summary-timeout")

    async def _raise_timeout(*args, **kwargs):
        raise asyncio.TimeoutError

    monkeypatch.setattr(analytics, "session_summary_page", _raise_timeout)

    with caplog.at_level(logging.WARNING, logger="app.api.instance_detail"):
        response = await client.get(
            f"/api/instances/{instance_id}/session-summary",
            headers=auth_headers,
            params={**_window(), "page": 1, "page_size": 100, "refresh": "true"},
        )

    assert response.status_code == 504, response.text
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "session-summary" in messages
    assert "total_ms=" in messages and "db_ms=" in messages
    assert "page=1" in messages


@pytest.mark.parametrize("endpoint", ["session-raw", "session-summary"])
async def test_range_query_does_not_compute_snapshot_blocking_total(
    client, auth_headers, monkeypatch, endpoint
) -> None:
    """区间查询不再执行无消费方的 snapshot_blocking_total；快照下钻仍计算。"""
    instance_id = await _create_instance(client, auth_headers, f"bt-{endpoint}")
    calls = {"count": 0}

    if endpoint == "session-raw":
        # 快照下钻需要真实快照时刻，否则 snapshot_missing 会跳过对照计数
        storage = client.app.state.storage  # type: ignore[attr-defined]
        storage.enqueue(
            instance_id,
            BASE,
            CollectionResult(
                sessions=[SessionSnapshot(session_id="1", sql_text="SELECT 1", wait_event="Lock")]
            ),
        )
        await storage.flush()

    original = analytics.snapshot_blocking_total

    async def _counting(*args, **kwargs):
        calls["count"] += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(analytics, "snapshot_blocking_total", _counting)

    response = await client.get(
        f"/api/instances/{instance_id}/{endpoint}",
        headers=auth_headers,
        params={**_window(), "refresh": "true"},
    )
    assert response.status_code == 200, response.text
    assert calls["count"] == 0

    if endpoint == "session-raw":
        snapshot = await client.get(
            f"/api/instances/{instance_id}/session-raw",
            headers=auth_headers,
            params={"at": BASE.isoformat(), "exact": "true", "refresh": "true"},
        )
        assert snapshot.status_code == 200, snapshot.text
        assert calls["count"] == 1
