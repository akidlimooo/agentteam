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

import asyncio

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


# ---- 1.1 T2：磁盘占用分项与失败隔离 ----


async def test_storage_endpoint_returns_all_sections(client, auth_headers):
    response = await client.get("/api/settings/storage", headers=auth_headers)
    assert response.status_code == 200, response.text
    body = response.json()

    # 既有字段保持不变
    assert body["database_size_bytes"] > 0
    assert body["tables"]
    assert body["row_counts"]
    # 新增分项
    assert body["backup"]["status"] in ("ok", "missing")
    assert body["disk"]["status"] == "ok"
    assert body["disk"]["total_bytes"] > 0
    assert body["checks"]["database"]["status"] == "ok"
    assert body["checks"]["row_counts"]["status"] == "ok"
    assert body["checks"]["row_counts"]["estimated"] is False


async def test_storage_endpoint_survives_counts_failure(client, auth_headers, monkeypatch):
    from app.services import retention

    async def _boom(pool):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(retention, "counts", _boom)

    response = await client.get("/api/settings/storage", headers=auth_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["checks"]["row_counts"]["status"] in ("degraded", "error")
    # 数据库占用与磁盘分项仍正常
    assert body["database_size_bytes"] > 0
    assert body["disk"]["status"] == "ok"


async def test_storage_endpoint_cached_and_invalidated_by_purge(
    client, auth_headers, monkeypatch
):
    from app.services import retention

    first = await client.get("/api/settings/storage", headers=auth_headers)
    assert first.status_code == 200
    assert first.json()["checks"]["database"]["status"] == "ok"

    async def _boom(pool):
        raise RuntimeError("数据库暂不可用")

    monkeypatch.setattr(retention, "storage_usage", _boom)

    # 60 秒缓存命中：即使底层失败也返回上一次结果
    second = await client.get("/api/settings/storage", headers=auth_headers)
    assert second.status_code == 200
    assert second.json() == first.json()

    # 清理后缓存失效：数据库分项失败，但接口仍 200 且其余分项正常
    purged = await client.post("/api/settings/purge", headers=auth_headers)
    assert purged.status_code == 200, purged.text
    third = await client.get("/api/settings/storage", headers=auth_headers)
    assert third.status_code == 200
    body = third.json()
    assert body["checks"]["database"]["status"] == "error"
    assert body["disk"]["status"] == "ok"


async def test_storage_includes_partitions(client, auth_headers, monkeypatch):
    """1.2 T12：磁盘占用接口返回分区占用与按日增估算的可保留天数。"""
    from app.services import retention

    async def fake_partition_usage(pool, table="session_snapshots"):
        return {
            "table": table,
            "partitioned": True,
            "items": [{"name": "session_snapshots_p20261221", "size_bytes": 1024}],
            "total_bytes": 1024,
            "latest_day_bytes": 512,
        }

    monkeypatch.setattr(retention, "partition_usage", fake_partition_usage)

    response = await client.get("/api/settings/storage", headers=auth_headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["partitions"]["partitioned"] is True
    assert body["partitions"]["items"][0]["name"] == "session_snapshots_p20261221"
    assert body["checks"]["partitions"]["status"] == "ok"
    assert body["retain_days_estimate"] is not None
    assert body["retain_days_estimate"] >= 0


async def test_partition_usage_failure_isolated(client, auth_headers, monkeypatch):
    """1.2 T12：分区统计失败只影响该项，其它占用数据仍正常返回。"""
    from app.services import retention

    async def boom(pool, table="session_snapshots"):
        raise RuntimeError("分区元数据不可读")

    monkeypatch.setattr(retention, "partition_usage", boom)

    response = await client.get("/api/settings/storage", headers=auth_headers)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["partitions"]["status"] == "error"
    assert "分区" in body["partitions"]["error"]
    assert body["database_size_bytes"] >= 0
    assert body["checks"]["database"]["status"] == "ok"
    assert body["retain_days_estimate"] is None
