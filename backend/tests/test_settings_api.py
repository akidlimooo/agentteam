"""系统设置保存与回显接口测试（P1）。

覆盖：
- 管理员保存全部可编辑字段后读取逐字段一致；
- 非管理员保存被拒绝（403）；
- 非法值被拒绝（422）；
- ai_api_key 传掩码不覆盖原值；
- 保存后从数据库重新读取为新值（真实落库，不是内存态）；
- 未传字段保持原值。
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.asyncio

# 除 ai_api_key 外的全部可编辑字段（与前端 EDITABLE_KEYS 对齐）
FULL_PAYLOAD = {
    "sample_interval_s": 15,
    "detail_retention_days": 5,
    "summary_retention_days": 7,
    "aggregate_bucket_minutes": 10,
    "ai_provider": "cloud",
    "ai_base_url": "https://example.com/v1",
    "ai_api_key": "sk-new-secret",
    "ai_model": "gpt-4o-mini",
    "ai_local_url": "http://127.0.0.1:11435",
    "ai_local_model": "qwen2.5:14b",
    "ai_mask_sql": False,
    "ai_max_sql_chars": 5000,
    "ai_max_input_chars": 80000,
    "backup_auto_enabled": False,
    "backup_keep": 3,
    "backup_include_detail": True,
}


async def _create_viewer(client, auth_headers) -> None:
    response = await client.post(
        "/api/users",
        json={"username": "viewer1", "password": "viewer123", "role": "viewer"},
        headers=auth_headers,
    )
    assert response.status_code == 201, response.text


async def _login(client, username: str, password: str) -> str:
    response = await client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


async def test_admin_saves_all_editable_fields_and_reads_back(client, auth_headers):
    saved = await client.put("/api/settings", json=FULL_PAYLOAD, headers=auth_headers)
    assert saved.status_code == 200, saved.text

    # 保存接口返回服务端当前值
    saved_body = saved.json()
    for key, value in FULL_PAYLOAD.items():
        if key == "ai_api_key":
            assert saved_body[key] == "******"
        else:
            assert saved_body[key] == value, f"{key} 保存返回值不一致"

    # 重新读取（新的请求/会话）逐字段一致
    fetched = await client.get("/api/settings", headers=auth_headers)
    assert fetched.status_code == 200, fetched.text
    body = fetched.json()
    for key, value in FULL_PAYLOAD.items():
        if key == "ai_api_key":
            assert body[key] == "******"
        else:
            assert body[key] == value, f"{key} 回读不一致"


async def test_non_admin_cannot_update_settings(client, auth_headers):
    await _create_viewer(client, auth_headers)
    token = await _login(client, "viewer1", "viewer123")

    response = await client.put(
        "/api/settings",
        json={"sample_interval_s": 20},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403, response.text


async def test_invalid_values_rejected(client, auth_headers):
    for payload in (
        {"sample_interval_s": 1},
        {"detail_retention_days": 0},
        {"detail_retention_days": 8},
        {"summary_retention_days": 8},
        {"aggregate_bucket_minutes": 1},
        {"backup_keep": 0},
        {"ai_max_sql_chars": 10},
    ):
        response = await client.put("/api/settings", json=payload, headers=auth_headers)
        assert response.status_code == 422, f"{payload} -> {response.status_code}"


async def test_masked_api_key_does_not_overwrite(client, auth_headers):
    first = await client.put(
        "/api/settings", json={"ai_api_key": "sk-keep-me"}, headers=auth_headers
    )
    assert first.status_code == 200

    second = await client.put(
        "/api/settings", json={"ai_api_key": "******"}, headers=auth_headers
    )
    assert second.status_code == 200
    assert second.json()["ai_api_key"] == "******"

    # 直接从数据库读取，确认原值未被掩码覆盖
    pool = client.app.state.storage.pool
    raw = await pool.fetchval("SELECT value FROM app_settings WHERE key = 'ai_api_key'")
    assert raw in ("sk-keep-me", '"sk-keep-me"')


async def test_saved_values_persisted_in_database(client, auth_headers):
    response = await client.put(
        "/api/settings", json={"sample_interval_s": 25}, headers=auth_headers
    )
    assert response.status_code == 200

    pool = client.app.state.storage.pool
    raw = await pool.fetchval("SELECT value FROM app_settings WHERE key = 'sample_interval_s'")
    assert raw in (25, "25")


async def test_unset_fields_keep_previous_value(client, auth_headers):
    await client.put(
        "/api/settings",
        json={"detail_retention_days": 5, "backup_keep": 5},
        headers=auth_headers,
    )

    # 只改一项，其他字段不应被重置
    response = await client.put(
        "/api/settings", json={"detail_retention_days": 7}, headers=auth_headers
    )
    assert response.status_code == 200
    body = response.json()
    assert body["detail_retention_days"] == 7
    assert body["backup_keep"] == 5
