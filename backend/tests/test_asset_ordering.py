"""v2.1 资产组拖拽排序：分区内持久化、类型/形态隔离、权限与幂等。"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.db.schema import init_schema

pytestmark = pytest.mark.asyncio


async def _create_group(client, auth_headers, name, db_type="oracle", form="cluster"):
    response = await client.post(
        "/api/assets/groups",
        json={"name": name, "db_type": db_type, "form": form, "remark": ""},
        headers=auth_headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _list_groups(client, auth_headers):
    response = await client.get("/api/assets/groups", headers=auth_headers)
    assert response.status_code == 200, response.text
    return response.json()


def _partition(groups, db_type, form):
    return [item for item in groups if item["db_type"] == db_type and item["form"] == form]


async def _reorder(client, auth_headers, db_type, form, group_ids):
    return await client.put(
        "/api/assets/groups/order",
        json={"db_type": db_type, "form": form, "group_ids": group_ids},
        headers=auth_headers,
    )


async def _viewer_headers(client, auth_headers, username="order-viewer"):
    await client.post(
        "/api/users",
        json={"username": username, "password": "viewer123", "role": "viewer"},
        headers=auth_headers,
    )
    login = await client.post(
        "/api/auth/login", json={"username": username, "password": "viewer123"}
    )
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def test_reorder_within_same_type_and_form(client, auth_headers):
    first = await _create_group(client, auth_headers, "order-a")
    second = await _create_group(client, auth_headers, "order-b")
    third = await _create_group(client, auth_headers, "order-c")

    response = await _reorder(
        client, auth_headers, "oracle", "cluster", [third["id"], first["id"], second["id"]]
    )
    assert response.status_code == 200, response.text
    assert response.json()["updated"] == 3

    groups = _partition(await _list_groups(client, auth_headers), "oracle", "cluster")
    assert [item["name"] for item in groups] == ["order-c", "order-a", "order-b"]
    assert [item["sort_order"] for item in groups] == [0, 1, 2]


async def test_reorder_isolated_by_db_type(client, auth_headers):
    oracle_a = await _create_group(client, auth_headers, "iso-ora-a")
    oracle_b = await _create_group(client, auth_headers, "iso-ora-b")
    mysql_a = await _create_group(client, auth_headers, "iso-my-a", db_type="mysql")
    mysql_b = await _create_group(client, auth_headers, "iso-my-b", db_type="mysql")

    response = await _reorder(
        client, auth_headers, "oracle", "cluster", [oracle_b["id"], oracle_a["id"]]
    )
    assert response.status_code == 200, response.text

    groups = await _list_groups(client, auth_headers)
    assert [item["name"] for item in _partition(groups, "oracle", "cluster")] == [
        "iso-ora-b",
        "iso-ora-a",
    ]
    # MySQL 分区顺序不受影响
    assert [item["name"] for item in _partition(groups, "mysql", "cluster")] == [
        "iso-my-a",
        "iso-my-b",
    ]


async def test_reorder_isolated_by_form(client, auth_headers):
    cluster_a = await _create_group(client, auth_headers, "form-clu-a")
    cluster_b = await _create_group(client, auth_headers, "form-clu-b")
    master_a = await _create_group(client, auth_headers, "form-ms-a", form="master_slave")
    master_b = await _create_group(client, auth_headers, "form-ms-b", form="master_slave")

    response = await _reorder(
        client, auth_headers, "oracle", "cluster", [cluster_b["id"], cluster_a["id"]]
    )
    assert response.status_code == 200, response.text

    groups = await _list_groups(client, auth_headers)
    assert [item["name"] for item in _partition(groups, "oracle", "cluster")] == [
        "form-clu-b",
        "form-clu-a",
    ]
    assert [item["name"] for item in _partition(groups, "oracle", "master_slave")] == [
        "form-ms-a",
        "form-ms-b",
    ]


async def test_reorder_rejects_invalid_payloads_without_changes(client, auth_headers):
    first = await _create_group(client, auth_headers, "bad-a")
    second = await _create_group(client, auth_headers, "bad-b")
    other = await _create_group(client, auth_headers, "bad-mysql", db_type="mysql")

    # 重复 id
    response = await _reorder(
        client, auth_headers, "oracle", "cluster", [first["id"], first["id"]]
    )
    assert response.status_code == 422

    # 缺 id
    response = await _reorder(client, auth_headers, "oracle", "cluster", [first["id"]])
    assert response.status_code == 422

    # 跨类型 / 多余 id
    response = await _reorder(
        client,
        auth_headers,
        "oracle",
        "cluster",
        [first["id"], second["id"], other["id"]],
    )
    assert response.status_code == 422

    groups = _partition(await _list_groups(client, auth_headers), "oracle", "cluster")
    assert [item["name"] for item in groups] == ["bad-a", "bad-b"]
    assert [item["sort_order"] for item in groups] == [0, 1]


async def test_reorder_requires_admin(client, auth_headers):
    first = await _create_group(client, auth_headers, "perm-a")
    second = await _create_group(client, auth_headers, "perm-b")
    viewer = await _viewer_headers(client, auth_headers)

    response = await client.put(
        "/api/assets/groups/order",
        json={
            "db_type": "oracle",
            "form": "cluster",
            "group_ids": [second["id"], first["id"]],
        },
        headers=viewer,
    )
    assert response.status_code == 403

    groups = _partition(await _list_groups(client, auth_headers), "oracle", "cluster")
    assert [item["name"] for item in groups] == ["perm-a", "perm-b"]


async def test_reorder_is_idempotent(client, auth_headers):
    first = await _create_group(client, auth_headers, "idem-a")
    second = await _create_group(client, auth_headers, "idem-b")
    order = [second["id"], first["id"]]

    assert (
        await _reorder(client, auth_headers, "oracle", "cluster", order)
    ).status_code == 200
    assert (
        await _reorder(client, auth_headers, "oracle", "cluster", order)
    ).status_code == 200

    groups = _partition(await _list_groups(client, auth_headers), "oracle", "cluster")
    assert [item["name"] for item in groups] == ["idem-b", "idem-a"]
    assert [item["sort_order"] for item in groups] == [0, 1]


async def test_new_group_appended_to_partition_end(client, auth_headers):
    first = await _create_group(client, auth_headers, "append-a")
    second = await _create_group(client, auth_headers, "append-b")
    assert (
        await _reorder(client, auth_headers, "oracle", "cluster", [second["id"], first["id"]])
    ).status_code == 200

    third = await _create_group(client, auth_headers, "append-c")

    groups = _partition(await _list_groups(client, auth_headers), "oracle", "cluster")
    assert [item["name"] for item in groups] == ["append-b", "append-a", "append-c"]
    assert [item["sort_order"] for item in groups] == [0, 1, 2]
    assert third["sort_order"] == 2


async def test_init_schema_backfills_legacy_order_and_keeps_user_order(engine):
    """旧库 sort_order 全为 0 时按 id 初始化；已有用户顺序不被覆盖。"""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO asset_groups (name, db_type, form) VALUES "
                "('legacy-a', 'oracle', 'cluster'), "
                "('legacy-b', 'oracle', 'cluster'), "
                "('legacy-c', 'oracle', 'cluster')"
            )
        )

    await init_schema(engine)

    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT name, sort_order FROM asset_groups "
                    "WHERE db_type = 'oracle' AND form = 'cluster' ORDER BY sort_order, id"
                )
            )
        ).all()
    assert [(row[0], row[1]) for row in rows] == [
        ("legacy-a", 0),
        ("legacy-b", 1),
        ("legacy-c", 2),
    ]

    # 模拟用户调整顺序：legacy-c 置顶
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE asset_groups SET sort_order = 2 WHERE name = 'legacy-a'")
        )
        await conn.execute(
            text("UPDATE asset_groups SET sort_order = 0 WHERE name = 'legacy-c'")
        )
        await conn.execute(
            text("UPDATE asset_groups SET sort_order = 1 WHERE name = 'legacy-b'")
        )

    await init_schema(engine)

    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT name, sort_order FROM asset_groups "
                    "WHERE db_type = 'oracle' AND form = 'cluster' ORDER BY sort_order, id"
                )
            )
        ).all()
    assert [(row[0], row[1]) for row in rows] == [
        ("legacy-c", 0),
        ("legacy-b", 1),
        ("legacy-a", 2),
    ]
