"""1.4：实例级日志采集设置（仅采集行数，500/1000/5000 三档）。"""

from __future__ import annotations

import pytest

from app.services import log_collector

pytestmark = pytest.mark.asyncio

INSTANCE_PAYLOAD = {
    "name": "log-filter",
    "db_type": "postgresql",
    "host": "127.0.0.1",
    "port": 5432,
    "database_name": "postgres",
    "username": "reader",
    "password": "secret",
}

RANGE_FIELDS = ("filter_mode", "filter_start", "filter_end", "filter_reset_at")


async def _create_instance(client, auth_headers, name: str = "log-filter") -> int:
    created = await client.post(
        "/api/instances", json=dict(INSTANCE_PAYLOAD, name=name), headers=auth_headers
    )
    assert created.status_code == 201, created.text
    return int(created.json()["id"])


async def _get_settings(client, auth_headers, instance_id: int) -> dict:
    response = await client.get(
        f"/api/instances/{instance_id}/logs/settings", headers=auth_headers
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_filter_default_is_500(client, auth_headers):
    """未配置过的实例按 500 行采集（升级兼容）。"""
    instance_id = await _create_instance(client, auth_headers)

    body = await _get_settings(client, auth_headers, instance_id)

    assert body["filter_lines"] == 500
    assert body["enabled"] is False


async def test_settings_response_has_no_range_fields(client, auth_headers):
    """时段模式已下线：设置接口不再返回 filter_mode/filter_start/filter_end/filter_reset_at。"""
    instance_id = await _create_instance(client, auth_headers)

    body = await _get_settings(client, auth_headers, instance_id)

    for field in RANGE_FIELDS:
        assert field not in body, body


async def test_filter_update_lines_persists(client, auth_headers):
    """PUT 1000 → GET 1000；重新建立连接池后（模拟重启）仍为 1000。"""
    instance_id = await _create_instance(client, auth_headers)

    updated = await client.put(
        f"/api/instances/{instance_id}/logs/settings",
        json={"filter_lines": 1000},
        headers=auth_headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["filter_lines"] == 1000
    for field in RANGE_FIELDS:
        assert field not in updated.json(), updated.json()

    import asyncpg

    dsn = client.app.state.settings.async_dsn.replace("postgresql+asyncpg://", "postgresql://")
    pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=1)
    try:
        config = await log_collector.load_filter_config(pool, instance_id)
    finally:
        await pool.close()
    assert config["lines"] == 1000


async def test_reset_sets_default_500(client, auth_headers):
    """恢复默认：采集行数回到 500。"""
    instance_id = await _create_instance(client, auth_headers)
    await client.put(
        f"/api/instances/{instance_id}/logs/settings",
        json={"filter_lines": 5000},
        headers=auth_headers,
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/settings/reset", headers=auth_headers
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["filter_lines"] == 500
    for field in RANGE_FIELDS:
        assert field not in body, body


async def test_settings_rejects_line_option_not_in_preset(client, auth_headers):
    """1.4：行数只保留 500/1000/5000 三档，其它值（2000 等）返回 422。"""
    instance_id = await _create_instance(client, auth_headers)

    for invalid in (100, 99, 2000, 10000, 10001):
        rejected = await client.put(
            f"/api/instances/{instance_id}/logs/settings",
            json={"filter_lines": invalid},
            headers=auth_headers,
        )
        assert rejected.status_code == 422, (invalid, rejected.text)

    for lines in (500, 1000, 5000):
        ok = await client.put(
            f"/api/instances/{instance_id}/logs/settings",
            json={"filter_lines": lines},
            headers=auth_headers,
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["filter_lines"] == lines


async def test_settings_ignores_removed_range_params(client, auth_headers):
    """时段相关入参已移除：提交也被忽略，不会写入或报错。"""
    instance_id = await _create_instance(client, auth_headers)

    response = await client.put(
        f"/api/instances/{instance_id}/logs/settings",
        json={
            "filter_lines": 1000,
            "filter_mode": "range",
            "filter_start": "2026-12-20T00:00:00Z",
            "filter_end": "2026-12-21T00:00:00Z",
        },
        headers=auth_headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["filter_lines"] == 1000
    for field in RANGE_FIELDS:
        assert field not in body, body


async def test_filter_settings_requires_admin(client, auth_headers):
    """采集设置属于实例配置：只读用户不可修改/重置。"""
    instance_id = await _create_instance(client, auth_headers)
    await client.post(
        "/api/users",
        json={"username": "viewer1", "password": "viewer123", "role": "viewer"},
        headers=auth_headers,
    )
    login = await client.post(
        "/api/auth/login", json={"username": "viewer1", "password": "viewer123"}
    )
    viewer_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    read = await client.get(
        f"/api/instances/{instance_id}/logs/settings", headers=viewer_headers
    )
    assert read.status_code == 200

    denied = await client.put(
        f"/api/instances/{instance_id}/logs/settings",
        json={"filter_lines": 1000},
        headers=viewer_headers,
    )
    assert denied.status_code == 403

    denied_reset = await client.post(
        f"/api/instances/{instance_id}/logs/settings/reset", headers=viewer_headers
    )
    assert denied_reset.status_code == 403
