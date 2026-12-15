"""v2.1 资产组自定义录入实例：CRUD、类型校验、隔离与权限。"""

from __future__ import annotations

import asyncpg
import pytest

from tests.conftest import TEST_DSN

pytestmark = pytest.mark.asyncio


def _asyncpg_dsn() -> str:
    """直连测试库（不走 settings/engine 夹具，避免二次 TRUNCATE 影响已登录用户）。"""
    return TEST_DSN.replace("postgresql+asyncpg://", "postgresql://")


async def _create_group(client, auth_headers, name="custom-group", db_type="oracle", form="cluster"):
    response = await client.post(
        "/api/assets/groups",
        json={"name": name, "db_type": db_type, "form": form, "remark": ""},
        headers=auth_headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_custom(client, auth_headers, group_id, **overrides):
    payload = {
        "name": "legacy-ora-01",
        "db_type": "oracle",
        "host": "10.0.9.9",
        "port": 1521,
        "database_name": "LEGACY",
    }
    payload.update(overrides)
    payload = {key: value for key, value in payload.items() if value is not None}
    return await client.post(
        f"/api/assets/groups/{group_id}/custom-instances",
        json=payload,
        headers=auth_headers,
    )


async def _list_groups(client, auth_headers):
    response = await client.get("/api/assets/groups", headers=auth_headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _group_custom(client, auth_headers, group_id):
    for group in await _list_groups(client, auth_headers):
        if group["id"] == group_id:
            return group["custom_instances"]
    raise AssertionError("资产组不存在")


async def _viewer_headers(client, auth_headers, username="custom-viewer"):
    await client.post(
        "/api/users",
        json={"username": username, "password": "viewer123", "role": "viewer"},
        headers=auth_headers,
    )
    login = await client.post(
        "/api/auth/login", json={"username": username, "password": "viewer123"}
    )
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def test_create_custom_instance_returns_in_group_list(client, auth_headers):
    group = await _create_group(client, auth_headers)

    response = await _create_custom(client, auth_headers, group["id"])
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["group_id"] == group["id"]
    assert created["name"] == "legacy-ora-01"
    assert created["db_type"] == "oracle"
    assert created["port"] == 1521
    assert created["database_name"] == "LEGACY"

    items = await _group_custom(client, auth_headers, group["id"])
    assert len(items) == 1
    assert items[0]["id"] == created["id"]
    assert items[0]["host"] == "10.0.9.9"


async def test_create_without_db_type_inherits_group_type(client, auth_headers):
    group = await _create_group(client, auth_headers, name="pg-group", db_type="postgresql")
    response = await _create_custom(
        client,
        auth_headers,
        group["id"],
        db_type=None,
        host="10.0.9.11",
        port=5432,
        database_name="pgdb",
    )
    assert response.status_code == 201, response.text
    assert response.json()["db_type"] == "postgresql"


async def test_update_custom_instance_fields(client, auth_headers):
    group = await _create_group(client, auth_headers)
    created = (await _create_custom(client, auth_headers, group["id"])).json()

    response = await client.patch(
        f"/api/assets/groups/{group['id']}/custom-instances/{created['id']}",
        json={
            "name": "legacy-ora-02",
            "host": "10.0.9.10",
            "port": 1522,
            "database_name": "LEGACY2",
        },
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["name"] == "legacy-ora-02"
    assert updated["host"] == "10.0.9.10"
    assert updated["port"] == 1522
    assert updated["database_name"] == "LEGACY2"

    items = await _group_custom(client, auth_headers, group["id"])
    assert items[0]["name"] == "legacy-ora-02"


async def test_delete_custom_instance(client, auth_headers):
    group = await _create_group(client, auth_headers)
    created = (await _create_custom(client, auth_headers, group["id"])).json()

    response = await client.delete(
        f"/api/assets/groups/{group['id']}/custom-instances/{created['id']}",
        headers=auth_headers,
    )
    assert response.status_code == 204, response.text
    assert await _group_custom(client, auth_headers, group["id"]) == []


async def test_db_type_mismatch_returns_422(client, auth_headers):
    group = await _create_group(client, auth_headers)
    response = await _create_custom(client, auth_headers, group["id"], db_type="mysql")
    assert response.status_code == 422, response.text
    assert await _group_custom(client, auth_headers, group["id"]) == []


async def test_invalid_port_returns_422(client, auth_headers):
    group = await _create_group(client, auth_headers)
    response = await _create_custom(client, auth_headers, group["id"], port=70000)
    assert response.status_code == 422, response.text


async def test_cross_group_access_returns_404(client, auth_headers):
    first = await _create_group(client, auth_headers, name="group-a")
    second = await _create_group(client, auth_headers, name="group-b")
    created = (await _create_custom(client, auth_headers, first["id"])).json()

    patch = await client.patch(
        f"/api/assets/groups/{second['id']}/custom-instances/{created['id']}",
        json={"name": "hijack"},
        headers=auth_headers,
    )
    assert patch.status_code == 404, patch.text

    delete = await client.delete(
        f"/api/assets/groups/{second['id']}/custom-instances/{created['id']}",
        headers=auth_headers,
    )
    assert delete.status_code == 404, delete.text

    items = await _group_custom(client, auth_headers, first["id"])
    assert items[0]["name"] == "legacy-ora-01"


async def test_custom_instance_isolated_from_instance_management(client, auth_headers):
    group = await _create_group(client, auth_headers)
    await _create_custom(client, auth_headers, group["id"])

    instances = await client.get("/api/instances", headers=auth_headers)
    assert instances.status_code == 200, instances.text
    assert all(item["name"] != "legacy-ora-01" for item in instances.json())

    unmanaged = await client.get("/api/assets/unmanaged-instances", headers=auth_headers)
    assert unmanaged.status_code == 200, unmanaged.text
    assert all(item["name"] != "legacy-ora-01" for item in unmanaged.json())

    conn = await asyncpg.connect(dsn=_asyncpg_dsn())
    try:
        total = await conn.fetchval("SELECT count(*) FROM instances")
    finally:
        await conn.close()
    assert int(total or 0) == 0


async def test_group_delete_cascades_custom_instances(client, auth_headers):
    group = await _create_group(client, auth_headers)
    created = (await _create_custom(client, auth_headers, group["id"])).json()

    response = await client.delete(
        f"/api/assets/groups/{group['id']}", headers=auth_headers
    )
    assert response.status_code == 204, response.text

    conn = await asyncpg.connect(dsn=_asyncpg_dsn())
    try:
        remaining = await conn.fetchval(
            "SELECT count(*) FROM asset_custom_instances WHERE id = $1", created["id"]
        )
    finally:
        await conn.close()
    assert int(remaining or 0) == 0


async def test_viewer_cannot_write_custom_instances(client, auth_headers):
    group = await _create_group(client, auth_headers)
    created = (await _create_custom(client, auth_headers, group["id"])).json()
    viewer = await _viewer_headers(client, auth_headers)

    create = await _create_custom(client, viewer, group["id"], name="viewer-add")
    assert create.status_code == 403, create.text

    patch = await client.patch(
        f"/api/assets/groups/{group['id']}/custom-instances/{created['id']}",
        json={"name": "viewer-edit"},
        headers=viewer,
    )
    assert patch.status_code == 403, patch.text

    delete = await client.delete(
        f"/api/assets/groups/{group['id']}/custom-instances/{created['id']}",
        headers=viewer,
    )
    assert delete.status_code == 403, delete.text


async def test_group_type_change_syncs_custom_instance_type(client, auth_headers):
    group = await _create_group(client, auth_headers, name="sync-group")
    created = (await _create_custom(client, auth_headers, group["id"])).json()
    assert created["db_type"] == "oracle"

    response = await client.patch(
        f"/api/assets/groups/{group['id']}",
        json={"db_type": "mysql", "form": "cluster"},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text

    items = await _group_custom(client, auth_headers, group["id"])
    assert items[0]["db_type"] == "mysql"
