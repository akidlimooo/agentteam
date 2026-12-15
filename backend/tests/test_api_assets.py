"""V3.1 资产管理接口测试：主机 / 资产组 / 主机成员 / 实例挂载 / 汇总口径 / 权限 / 结构演进。"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.db.schema import init_schema

pytestmark = pytest.mark.asyncio


async def _create_host(client, auth_headers, **overrides):
    payload = {
        "name": "db-host-01",
        "ip": "10.0.0.11",
        "cpu_cores": 32,
        "memory_gb": 256,
        "license_count": 6,
    }
    payload.update(overrides)
    response = await client.post("/api/assets/hosts", json=payload, headers=auth_headers)
    assert response.status_code == 201, response.text
    return response.json()


async def _create_instance(client, auth_headers, **overrides):
    payload = {
        "name": "prod-db",
        "db_type": "oracle",
        "host": "10.0.0.11",
        "port": 1521,
        "database_name": "ORCL",
        "username": "reader",
        "password": "secret",
        "environment": "production",
    }
    payload.update(overrides)
    response = await client.post("/api/instances", json=payload, headers=auth_headers)
    assert response.status_code == 201, response.text
    return response.json()


async def _create_group(
    client, auth_headers, name="rac-prod", form="cluster", db_type=None
):
    payload = {"name": name, "form": form, "remark": ""}
    if db_type is not None:
        payload["db_type"] = db_type
    response = await client.post("/api/assets/groups", json=payload, headers=auth_headers)
    assert response.status_code == 201, response.text
    return response.json()


async def _add_member(client, auth_headers, group_id, host_id, role):
    return await client.post(
        f"/api/assets/groups/{group_id}/members",
        json={"host_id": host_id, "role": role},
        headers=auth_headers,
    )


async def _mount(client, auth_headers, group_id, host_id, instance_id):
    return await client.post(
        f"/api/assets/groups/{group_id}/members/{host_id}/instances",
        json={"instance_id": instance_id},
        headers=auth_headers,
    )


async def _viewer_headers(client, auth_headers, username="asset-viewer"):
    await client.post(
        "/api/users",
        json={"username": username, "password": "viewer123", "role": "viewer"},
        headers=auth_headers,
    )
    login = await client.post(
        "/api/auth/login", json={"username": username, "password": "viewer123"}
    )
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def _column_exists(conn, table: str, column: str) -> bool:
    result = await conn.execute(
        text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = :table AND column_name = :column"
        ),
        {"table": table, "column": column},
    )
    return result.first() is not None


# ===== 结构演进（B1） =====


async def test_fresh_schema_uses_host_member_model(engine):
    """全新库：成员表以 host_id 为单位，license 在主机层，实例带 asset_member_id。"""
    async with engine.connect() as conn:
        assert await _column_exists(conn, "hosts", "license_count")
        assert await _column_exists(conn, "asset_group_members", "host_id")
        assert not await _column_exists(conn, "asset_group_members", "instance_id")
        assert await _column_exists(conn, "instances", "asset_member_id")
        assert not await _column_exists(conn, "instances", "host_id")
        assert not await _column_exists(conn, "instances", "license_count")


async def test_schema_upgrade_from_v30_clears_legacy_members(engine):
    """3.0.0 库升级：旧实例成员被清空，主机保留并补 license，实例新增挂载列。"""
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE IF EXISTS asset_group_members CASCADE"))
        await conn.execute(text("ALTER TABLE hosts DROP COLUMN IF EXISTS license_count"))
        await conn.execute(text("ALTER TABLE instances DROP COLUMN IF EXISTS asset_member_id"))
        await conn.execute(text("ALTER TABLE instances ADD COLUMN IF NOT EXISTS host_id BIGINT"))
        await conn.execute(
            text(
                "ALTER TABLE instances ADD COLUMN IF NOT EXISTS license_count "
                "INTEGER NOT NULL DEFAULT 0"
            )
        )
        # 还原 3.0.0 的成员表（以实例为单位）
        await conn.execute(
            text(
                """
                CREATE TABLE asset_group_members (
                    id BIGSERIAL PRIMARY KEY,
                    group_id BIGINT NOT NULL REFERENCES asset_groups(id) ON DELETE CASCADE,
                    instance_id BIGINT NOT NULL UNIQUE REFERENCES instances(id) ON DELETE CASCADE,
                    role TEXT NOT NULL CHECK (
                        role IN ('rac_node', 'primary', 'standby', 'standalone')
                    ),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        )
        await conn.execute(
            text(
                "INSERT INTO hosts (name, ip, cpu_cores, memory_gb) "
                "VALUES ('legacy-host', '10.9.9.9', 16, 64)"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO instances (name, db_type, host, port, username, password_enc) "
                "VALUES ('legacy-inst', 'oracle', '10.9.9.9', 1521, 'u', 'x')"
            )
        )
        group_id = (
            await conn.execute(
                text(
                    "INSERT INTO asset_groups (name, form) VALUES ('legacy-group', 'cluster') "
                    "RETURNING id"
                )
            )
        ).scalar_one()
        instance_id = (
            await conn.execute(text("SELECT id FROM instances WHERE name = 'legacy-inst'"))
        ).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO asset_group_members (group_id, instance_id, role) "
                "VALUES (:group_id, :instance_id, 'rac_node')"
            ),
            {"group_id": group_id, "instance_id": instance_id},
        )

    await init_schema(engine)

    async with engine.connect() as conn:
        # 旧成员（无主机归属）被清空，重新登记前不会出现脏数据
        assert (
            await conn.execute(text("SELECT count(*) FROM asset_group_members"))
        ).scalar_one() == 0
        # 新列就位、旧列移除
        assert await _column_exists(conn, "hosts", "license_count")
        assert await _column_exists(conn, "asset_group_members", "host_id")
        assert await _column_exists(conn, "instances", "asset_member_id")
        assert not await _column_exists(conn, "asset_group_members", "instance_id")
        assert not await _column_exists(conn, "instances", "host_id")
        assert not await _column_exists(conn, "instances", "license_count")
        # 主机与实例基础信息保留
        assert (
            await conn.execute(
                text("SELECT count(*) FROM hosts WHERE ip = '10.9.9.9'")
            )
        ).scalar_one() == 1
        assert (
            await conn.execute(
                text("SELECT count(*) FROM instances WHERE name = 'legacy-inst'")
            )
        ).scalar_one() == 1


async def test_fresh_schema_has_group_db_type_and_mgr_role(engine):
    """全新库：asset_groups.db_type 非空且默认 Oracle；成员角色接受 mgr_node。"""
    from sqlalchemy.exc import IntegrityError

    async with engine.connect() as conn:
        assert await _column_exists(conn, "asset_groups", "db_type")
        nullable = (
            await conn.execute(
                text(
                    "SELECT is_nullable FROM information_schema.columns "
                    "WHERE table_name = 'asset_groups' AND column_name = 'db_type'"
                )
            )
        ).scalar_one()
        assert nullable == "NO"

    async with engine.begin() as conn:
        # 不传类型时默认 Oracle
        group_id = (
            await conn.execute(
                text("INSERT INTO asset_groups (name, form) VALUES ('默认类型组', 'cluster') RETURNING id")
            )
        ).scalar_one()
        assert (
            await conn.execute(
                text("SELECT db_type FROM asset_groups WHERE id = :id"), {"id": group_id}
            )
        ).scalar_one() == "oracle"

        host_id = (
            await conn.execute(
                text(
                    "INSERT INTO hosts (name, ip) VALUES ('mgr-host', '10.8.8.8') RETURNING id"
                )
            )
        ).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO asset_group_members (group_id, host_id, role) "
                "VALUES (:group_id, :host_id, 'mgr_node')"
            ),
            {"group_id": group_id, "host_id": host_id},
        )
        assert (
            await conn.execute(text("SELECT count(*) FROM asset_group_members"))
        ).scalar_one() == 1

        # 约束仍拒绝非法角色（用另一台主机，避免与已登记行的唯一索引冲突）
        other_host_id = (
            await conn.execute(
                text(
                    "INSERT INTO hosts (name, ip) VALUES ('mgr-host-2', '10.8.8.9') RETURNING id"
                )
            )
        ).scalar_one()

    with pytest.raises(IntegrityError):
        async with engine.begin() as bad_conn:
            await bad_conn.execute(
                text(
                    "INSERT INTO asset_group_members (group_id, host_id, role) "
                    "VALUES (:group_id, :host_id, 'bad_role')"
                ),
                {"group_id": group_id, "host_id": other_host_id},
            )


async def test_schema_upgrade_from_v31_backfills_group_db_type(engine):
    """3.1.0 库升级：组按挂载实例类型回填 db_type，空组默认 Oracle，挂载关系保留。"""
    async with engine.begin() as conn:
        # 还原 3.1.0 结构：组无 db_type，角色约束为旧集合
        await conn.execute(text("ALTER TABLE asset_groups DROP CONSTRAINT IF EXISTS ck_asset_groups_db_type"))
        await conn.execute(text("ALTER TABLE asset_groups DROP COLUMN IF EXISTS db_type"))
        await conn.execute(text("ALTER TABLE asset_group_members DROP CONSTRAINT IF EXISTS ck_asset_members_role"))
        await conn.execute(
            text("ALTER TABLE asset_group_members DROP CONSTRAINT IF EXISTS asset_group_members_role_check")
        )
        await conn.execute(
            text(
                "ALTER TABLE asset_group_members ADD CONSTRAINT asset_group_members_role_check "
                "CHECK (role IN ('rac_node', 'primary', 'standby', 'standalone'))"
            )
        )

        host_id = (
            await conn.execute(
                text("INSERT INTO hosts (name, ip) VALUES ('v31-host', '10.7.7.7') RETURNING id")
            )
        ).scalar_one()
        oracle_group = (
            await conn.execute(
                text("INSERT INTO asset_groups (name, form) VALUES ('v31-oracle', 'cluster') RETURNING id")
            )
        ).scalar_one()
        mysql_group = (
            await conn.execute(
                text("INSERT INTO asset_groups (name, form) VALUES ('v31-mysql', 'master_slave') RETURNING id")
            )
        ).scalar_one()
        empty_group = (
            await conn.execute(
                text("INSERT INTO asset_groups (name, form) VALUES ('v31-empty', 'standalone') RETURNING id")
            )
        ).scalar_one()
        assert empty_group is not None

        member_id = (
            await conn.execute(
                text(
                    "INSERT INTO asset_group_members (group_id, host_id, role) "
                    "VALUES (:gid, :hid, 'rac_node') RETURNING id"
                ),
                {"gid": oracle_group, "hid": host_id},
            )
        ).scalar_one()
        mysql_member_id = (
            await conn.execute(
                text(
                    "INSERT INTO asset_group_members (group_id, host_id, role) "
                    "VALUES (:gid, :hid, 'primary') RETURNING id"
                ),
                {"gid": mysql_group, "hid": host_id},
            )
        ).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO instances (name, db_type, host, port, username, password_enc, asset_member_id) "
                "VALUES ('v31-oracle-inst', 'oracle', '10.7.7.7', 1521, 'u', 'x', :mid)"
            ),
            {"mid": member_id},
        )
        await conn.execute(
            text(
                "INSERT INTO instances (name, db_type, host, port, username, password_enc, asset_member_id) "
                "VALUES ('v31-mysql-inst', 'mysql', '10.7.7.7', 3306, 'u', 'x', :mid)"
            ),
            {"mid": mysql_member_id},
        )

    await init_schema(engine)

    async with engine.begin() as conn:
        types = {
            row[0]: row[1]
            for row in (
                await conn.execute(text("SELECT name, db_type FROM asset_groups"))
            ).all()
        }
        assert types["v31-oracle"] == "oracle"
        assert types["v31-mysql"] == "mysql"
        assert types["v31-empty"] == "oracle"
        # 挂载关系保留
        assert (
            await conn.execute(
                text("SELECT count(*) FROM instances WHERE asset_member_id IS NOT NULL")
            )
        ).scalar_one() == 2
        # 角色约束已演进到含 mgr_node（不满足会抛 IntegrityError）
        await conn.execute(
            text("UPDATE asset_group_members SET role = 'mgr_node' WHERE group_id = :gid"),
            {"gid": oracle_group},
        )


# ===== 主机 =====


async def test_host_crud_and_unique_ip(client, auth_headers):
    host = await _create_host(client, auth_headers)
    assert host["cpu_cores"] == 32
    assert host["memory_gb"] == 256
    assert host["license_count"] == 6
    assert "instances" not in host

    duplicated = await client.post(
        "/api/assets/hosts",
        json={"name": "dup", "ip": "10.0.0.11"},
        headers=auth_headers,
    )
    assert duplicated.status_code == 409

    updated = await client.patch(
        f"/api/assets/hosts/{host['id']}",
        json={"cpu_cores": 64, "memory_gb": 512, "license_count": 12},
        headers=auth_headers,
    )
    assert updated.status_code == 200
    assert updated.json()["cpu_cores"] == 64
    assert updated.json()["memory_gb"] == 512
    assert updated.json()["license_count"] == 12

    listed = await client.get("/api/assets/hosts", headers=auth_headers)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [host["id"]]

    removed = await client.delete(f"/api/assets/hosts/{host['id']}", headers=auth_headers)
    assert removed.status_code == 204
    assert (await client.get("/api/assets/hosts", headers=auth_headers)).json() == []


async def test_host_rejects_invalid_payload(client, auth_headers):
    for payload in (
        {"name": " ", "ip": "10.0.0.12"},
        {"name": "ok", "ip": "  "},
        {"name": "ok", "ip": "10.0.0.13", "cpu_cores": -1},
        {"name": "ok", "ip": "10.0.0.14", "license_count": -1},
    ):
        response = await client.post("/api/assets/hosts", json=payload, headers=auth_headers)
        assert response.status_code == 422, response.text


async def test_viewer_can_read_but_not_write_assets(client, auth_headers):
    host = await _create_host(client, auth_headers)
    group = await _create_group(client, auth_headers, form="standalone")
    instance = await _create_instance(client, auth_headers)
    headers = await _viewer_headers(client, auth_headers)

    assert (await client.get("/api/assets/hosts", headers=headers)).status_code == 200
    assert (await client.get("/api/assets/groups", headers=headers)).status_code == 200
    assert (await client.get("/api/assets/unmanaged-instances", headers=headers)).status_code == 200

    writes = [
        await client.post(
            "/api/assets/hosts", json={"name": "x", "ip": "10.0.0.99"}, headers=headers
        ),
        await client.patch(
            f"/api/assets/hosts/{host['id']}", json={"cpu_cores": 1}, headers=headers
        ),
        await client.delete(f"/api/assets/hosts/{host['id']}", headers=headers),
        await client.post(
            "/api/assets/groups",
            json={"name": "viewer-group", "form": "standalone"},
            headers=headers,
        ),
        await client.patch(
            f"/api/assets/groups/{group['id']}", json={"remark": "x"}, headers=headers
        ),
        await client.delete(f"/api/assets/groups/{group['id']}", headers=headers),
        await client.post(
            f"/api/assets/groups/{group['id']}/members",
            json={"host_id": host["id"], "role": "standalone"},
            headers=headers,
        ),
        await client.patch(
            f"/api/assets/groups/{group['id']}/members/{host['id']}",
            json={"role": "standalone"},
            headers=headers,
        ),
        await client.delete(
            f"/api/assets/groups/{group['id']}/members/{host['id']}", headers=headers
        ),
        await client.post(
            f"/api/assets/groups/{group['id']}/members/{host['id']}/instances",
            json={"instance_id": instance["id"]},
            headers=headers,
        ),
        await client.delete(
            f"/api/assets/groups/{group['id']}/members/{host['id']}/instances/"
            f"{instance['id']}",
            headers=headers,
        ),
    ]
    assert [item.status_code for item in writes] == [403] * len(writes)

    # 未登录一律 401
    assert (await client.get("/api/assets/hosts")).status_code == 401


# ===== 资产组与成员（主机） =====


async def test_asset_group_forms_and_duplicate_name(client, auth_headers):
    cluster = await _create_group(client, auth_headers, name="集群A", form="cluster")
    ms = await _create_group(client, auth_headers, name="主从B", form="master_slave")
    single = await _create_group(client, auth_headers, name="单机C", form="standalone")
    assert cluster["form"] == "cluster"
    assert ms["form"] == "master_slave"
    assert single["form"] == "standalone"

    duplicated = await client.post(
        "/api/assets/groups",
        json={"name": "集群A", "form": "cluster"},
        headers=auth_headers,
    )
    assert duplicated.status_code == 409

    bad_form = await client.post(
        "/api/assets/groups",
        json={"name": "非法形态", "form": "rac"},
        headers=auth_headers,
    )
    assert bad_form.status_code == 422


async def test_rac_dg_mixed_host_members(client, auth_headers):
    """Oracle RAC+DG：同一集群组内既有 RAC 节点主机，也有 DG 备库主机。"""
    group = await _create_group(client, auth_headers, form="cluster")
    rac1 = await _create_host(
        client, auth_headers, name="rac1", ip="10.1.0.1", cpu_cores=32, memory_gb=256,
        license_count=2,
    )
    rac2 = await _create_host(
        client, auth_headers, name="rac2", ip="10.1.0.2", cpu_cores=32, memory_gb=256,
        license_count=2,
    )
    dg = await _create_host(
        client, auth_headers, name="dg", ip="10.1.0.3", cpu_cores=16, memory_gb=64,
        license_count=1,
    )

    assert (await _add_member(client, auth_headers, group["id"], rac1["id"], "rac_node")).status_code == 200
    assert (await _add_member(client, auth_headers, group["id"], rac2["id"], "rac_node")).status_code == 200
    response = await _add_member(client, auth_headers, group["id"], dg["id"], "standby")
    assert response.status_code == 200

    body = response.json()
    assert body["member_count"] == 3
    assert sorted(member["role"] for member in body["members"]) == [
        "rac_node",
        "rac_node",
        "standby",
    ]
    # 组汇总 = 组内各主机登记值之和
    assert body["cpu_cores_total"] == 32 + 32 + 16
    assert body["memory_gb_total"] == 256 + 256 + 64
    assert body["license_total"] == 2 + 2 + 1
    # 成员直接带主机资源数字，实例列表初始为空
    rac1_member = next(item for item in body["members"] if item["host_ip"] == "10.1.0.1")
    assert rac1_member["cpu_cores"] == 32
    assert rac1_member["license_count"] == 2
    assert rac1_member["instances"] == []


async def test_member_role_must_match_form(client, auth_headers):
    group = await _create_group(client, auth_headers, form="master_slave")
    host = await _create_host(client, auth_headers)

    bad = await _add_member(client, auth_headers, group["id"], host["id"], "rac_node")
    assert bad.status_code == 400
    assert "不支持角色" in bad.json()["detail"]

    ok = await _add_member(client, auth_headers, group["id"], host["id"], "primary")
    assert ok.status_code == 200

    # 改角色同样受形态约束
    bad_update = await client.patch(
        f"/api/assets/groups/{group['id']}/members/{host['id']}",
        json={"role": "standalone"},
        headers=auth_headers,
    )
    assert bad_update.status_code == 400

    good_update = await client.patch(
        f"/api/assets/groups/{group['id']}/members/{host['id']}",
        json={"role": "standby"},
        headers=auth_headers,
    )
    assert good_update.status_code == 200
    assert good_update.json()["members"][0]["role"] == "standby"


async def test_standalone_group_allows_single_host_member(client, auth_headers):
    group = await _create_group(client, auth_headers, form="standalone")
    first = await _create_host(client, auth_headers, name="h1", ip="10.2.0.1")
    second = await _create_host(client, auth_headers, name="h2", ip="10.2.0.2")

    assert (
        await _add_member(client, auth_headers, group["id"], first["id"], "standalone")
    ).status_code == 200
    second_try = await _add_member(client, auth_headers, group["id"], second["id"], "standalone")
    assert second_try.status_code == 400
    assert "只允许一个主机成员" in second_try.json()["detail"]


async def test_same_host_can_join_multiple_groups(client, auth_headers):
    """主机全局登记一次，可被多个资产组共用；各组汇总分别计入该主机。"""
    host = await _create_host(
        client, auth_headers, cpu_cores=16, memory_gb=128, license_count=4
    )
    cluster = await _create_group(client, auth_headers, name="共享主机集群", form="cluster")
    ms = await _create_group(client, auth_headers, name="共享主机主从", form="master_slave")

    assert (
        await _add_member(client, auth_headers, cluster["id"], host["id"], "rac_node")
    ).status_code == 200
    response = await _add_member(client, auth_headers, ms["id"], host["id"], "primary")
    assert response.status_code == 200
    assert response.json()["cpu_cores_total"] == 16
    assert response.json()["license_total"] == 4

    groups = {
        item["name"]: item
        for item in (await client.get("/api/assets/groups", headers=auth_headers)).json()
    }
    assert groups["共享主机集群"]["cpu_cores_total"] == 16
    assert groups["共享主机集群"]["memory_gb_total"] == 128
    assert groups["共享主机集群"]["license_total"] == 4
    assert groups["共享主机主从"]["cpu_cores_total"] == 16
    assert groups["共享主机主从"]["license_total"] == 4

    # 主机资源数字全局编辑后，引用它的所有组同步生效
    patch = await client.patch(
        f"/api/assets/hosts/{host['id']}",
        json={"cpu_cores": 24, "license_count": 8},
        headers=auth_headers,
    )
    assert patch.status_code == 200
    groups = {
        item["name"]: item
        for item in (await client.get("/api/assets/groups", headers=auth_headers)).json()
    }
    assert groups["共享主机集群"]["cpu_cores_total"] == 24
    assert groups["共享主机集群"]["license_total"] == 8
    assert groups["共享主机主从"]["cpu_cores_total"] == 24
    assert groups["共享主机主从"]["license_total"] == 8


async def test_duplicate_host_in_same_group_conflicts(client, auth_headers):
    group = await _create_group(client, auth_headers, form="cluster")
    host = await _create_host(client, auth_headers)

    assert (await _add_member(client, auth_headers, group["id"], host["id"], "rac_node")).status_code == 200
    duplicated = await _add_member(client, auth_headers, group["id"], host["id"], "standby")
    assert duplicated.status_code == 409
    assert "已在当前资产组" in duplicated.json()["detail"]


async def test_change_form_rejected_when_existing_roles_incompatible(client, auth_headers):
    group = await _create_group(client, auth_headers, name="待改形态", form="master_slave")
    host = await _create_host(client, auth_headers)
    await _add_member(client, auth_headers, group["id"], host["id"], "primary")

    response = await client.patch(
        f"/api/assets/groups/{group['id']}",
        json={"form": "cluster"},
        headers=auth_headers,
    )
    assert response.status_code == 400
    assert "不兼容" in response.json()["detail"]

    # 移除成员后可改形态
    await client.delete(
        f"/api/assets/groups/{group['id']}/members/{host['id']}", headers=auth_headers
    )
    response = await client.patch(
        f"/api/assets/groups/{group['id']}",
        json={"form": "cluster"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    assert response.json()["form"] == "cluster"


# ===== 实例挂载 =====


async def test_mount_instance_under_host_member(client, auth_headers):
    group = await _create_group(client, auth_headers, form="cluster")
    host = await _create_host(client, auth_headers)
    instance = await _create_instance(client, auth_headers, name="rac-inst")

    await _add_member(client, auth_headers, group["id"], host["id"], "rac_node")
    response = await _mount(client, auth_headers, group["id"], host["id"], instance["id"])
    assert response.status_code == 200, response.text

    member = response.json()["members"][0]
    assert [item["instance_name"] for item in member["instances"]] == ["rac-inst"]
    assert member["instances"][0]["db_type"] == "oracle"

    # 挂载后不再出现在未纳管列表
    unmanaged = (
        await client.get("/api/assets/unmanaged-instances", headers=auth_headers)
    ).json()
    assert all(item["id"] != instance["id"] for item in unmanaged)


async def test_mount_rejects_non_production_and_missing_cases(client, auth_headers):
    group = await _create_group(client, auth_headers, form="standalone")
    host = await _create_host(client, auth_headers)
    test_instance = await _create_instance(
        client, auth_headers, name="test-db", environment="test"
    )
    await _add_member(client, auth_headers, group["id"], host["id"], "standalone")

    bad_env = await _mount(client, auth_headers, group["id"], host["id"], test_instance["id"])
    assert bad_env.status_code == 400
    assert "生产" in bad_env.json()["detail"]

    missing_instance = await _mount(client, auth_headers, group["id"], host["id"], 99999)
    assert missing_instance.status_code == 404

    missing_group = await _mount(client, auth_headers, 99999, host["id"], test_instance["id"])
    assert missing_group.status_code == 404

    missing_member = await _mount(client, auth_headers, group["id"], 99999, test_instance["id"])
    assert missing_member.status_code == 404


async def test_instance_can_be_mounted_only_once(client, auth_headers):
    group_a = await _create_group(client, auth_headers, name="组A", form="master_slave")
    group_b = await _create_group(client, auth_headers, name="组B", form="master_slave")
    host_a = await _create_host(client, auth_headers, name="a", ip="10.3.0.1")
    host_b = await _create_host(client, auth_headers, name="b", ip="10.3.0.2")
    instance = await _create_instance(client, auth_headers)

    await _add_member(client, auth_headers, group_a["id"], host_a["id"], "primary")
    await _add_member(client, auth_headers, group_b["id"], host_b["id"], "primary")
    assert (
        await _mount(client, auth_headers, group_a["id"], host_a["id"], instance["id"])
    ).status_code == 200

    duplicated = await _mount(
        client, auth_headers, group_b["id"], host_b["id"], instance["id"]
    )
    assert duplicated.status_code == 409
    assert "已挂载" in duplicated.json()["detail"]


async def test_unmount_instance_and_errors(client, auth_headers):
    group = await _create_group(client, auth_headers, form="master_slave")
    host1 = await _create_host(client, auth_headers, name="m1", ip="10.4.0.1")
    host2 = await _create_host(client, auth_headers, name="m2", ip="10.4.0.2")
    instance = await _create_instance(client, auth_headers)

    await _add_member(client, auth_headers, group["id"], host1["id"], "primary")
    await _add_member(client, auth_headers, group["id"], host2["id"], "standby")
    await _mount(client, auth_headers, group["id"], host1["id"], instance["id"])

    wrong_host = await client.delete(
        f"/api/assets/groups/{group['id']}/members/{host2['id']}/instances/{instance['id']}",
        headers=auth_headers,
    )
    assert wrong_host.status_code == 404

    removed = await client.delete(
        f"/api/assets/groups/{group['id']}/members/{host1['id']}/instances/{instance['id']}",
        headers=auth_headers,
    )
    assert removed.status_code == 204

    again = await client.delete(
        f"/api/assets/groups/{group['id']}/members/{host1['id']}/instances/{instance['id']}",
        headers=auth_headers,
    )
    assert again.status_code == 404

    # 移出后重新出现在未纳管列表
    unmanaged = (
        await client.get("/api/assets/unmanaged-instances", headers=auth_headers)
    ).json()
    assert [item["id"] for item in unmanaged] == [instance["id"]]


async def test_unmanaged_instances_only_lists_production_unmounted(client, auth_headers):
    group = await _create_group(client, auth_headers, form="standalone")
    host = await _create_host(client, auth_headers)
    mounted = await _create_instance(client, auth_headers, name="mounted-db")
    pending = await _create_instance(
        client, auth_headers, name="pending-db", host="10.0.0.21"
    )
    test_db = await _create_instance(
        client, auth_headers, name="test-db", host="10.0.0.22", environment="test"
    )

    await _add_member(client, auth_headers, group["id"], host["id"], "standalone")
    await _mount(client, auth_headers, group["id"], host["id"], mounted["id"])

    unmanaged = (
        await client.get("/api/assets/unmanaged-instances", headers=auth_headers)
    ).json()
    ids = {item["id"] for item in unmanaged}
    assert pending["id"] in ids
    assert mounted["id"] not in ids
    assert test_db["id"] not in ids


async def test_environment_change_to_test_unmounts_instance(client, auth_headers):
    group = await _create_group(client, auth_headers, form="master_slave")
    host = await _create_host(client, auth_headers)
    instance = await _create_instance(client, auth_headers)

    await _add_member(client, auth_headers, group["id"], host["id"], "primary")
    await _mount(client, auth_headers, group["id"], host["id"], instance["id"])

    changed = await client.put(
        f"/api/instances/{instance['id']}",
        json={"environment": "test"},
        headers=auth_headers,
    )
    assert changed.status_code == 200

    groups = (await client.get("/api/assets/groups", headers=auth_headers)).json()
    assert groups[0]["members"][0]["instances"] == []

    unmanaged = (
        await client.get("/api/assets/unmanaged-instances", headers=auth_headers)
    ).json()
    assert all(item["id"] != instance["id"] for item in unmanaged)


async def test_delete_group_or_host_releases_mounts_without_deleting_instance(client, auth_headers):
    group = await _create_group(client, auth_headers, form="master_slave")
    host = await _create_host(client, auth_headers)
    instance = await _create_instance(client, auth_headers)
    await _add_member(client, auth_headers, group["id"], host["id"], "primary")
    await _mount(client, auth_headers, group["id"], host["id"], instance["id"])

    # 删组：成员级联删除，实例退回未纳管
    assert (
        await client.delete(f"/api/assets/groups/{group['id']}", headers=auth_headers)
    ).status_code == 204
    assert (await client.get(f"/api/instances/{instance['id']}", headers=auth_headers)).status_code == 200
    unmanaged = (
        await client.get("/api/assets/unmanaged-instances", headers=auth_headers)
    ).json()
    assert [item["id"] for item in unmanaged] == [instance["id"]]

    # 重新入组后删主机：同样只解除挂载，实例保留
    second = await _create_group(client, auth_headers, name="重建组", form="master_slave")
    await _add_member(client, auth_headers, second["id"], host["id"], "primary")
    await _mount(client, auth_headers, second["id"], host["id"], instance["id"])
    assert (await client.delete(f"/api/assets/hosts/{host['id']}", headers=auth_headers)).status_code == 204
    assert (await client.get(f"/api/instances/{instance['id']}", headers=auth_headers)).status_code == 200
    groups = (await client.get("/api/assets/groups", headers=auth_headers)).json()
    assert groups[0]["member_count"] == 0
    assert groups[0]["license_total"] == 0


async def test_delete_instance_removes_it_from_group_view(client, auth_headers):
    group = await _create_group(client, auth_headers, form="master_slave")
    host = await _create_host(client, auth_headers)
    instance = await _create_instance(client, auth_headers)
    await _add_member(client, auth_headers, group["id"], host["id"], "primary")
    await _mount(client, auth_headers, group["id"], host["id"], instance["id"])

    assert (await client.delete(f"/api/instances/{instance['id']}", headers=auth_headers)).status_code == 204

    groups = (await client.get("/api/assets/groups", headers=auth_headers)).json()
    assert groups[0]["members"][0]["instances"] == []
    # 成员（主机）本身保留
    assert groups[0]["member_count"] == 1


async def test_missing_resources_return_404(client, auth_headers):
    host = await _create_host(client, auth_headers)
    group = await _create_group(client, auth_headers)

    assert (await _add_member(client, auth_headers, 99999, host["id"], "rac_node")).status_code == 404
    assert (await _add_member(client, auth_headers, group["id"], 99999, "rac_node")).status_code == 404
    assert (await client.patch(
        f"/api/assets/groups/{group['id']}/members/{host['id']}",
        json={"role": "rac_node"},
        headers=auth_headers,
    )).status_code == 404
    assert (await client.delete(
        f"/api/assets/groups/{group['id']}/members/{host['id']}", headers=auth_headers
    )).status_code == 404
    assert (await client.patch(
        "/api/assets/groups/99999", json={"remark": "x"}, headers=auth_headers
    )).status_code == 404
    assert (await client.delete("/api/assets/groups/99999", headers=auth_headers)).status_code == 404
    assert (await client.delete("/api/assets/hosts/99999", headers=auth_headers)).status_code == 404


# ===== V4.0 数据库类型与架构 =====


async def test_group_db_type_default_and_combo_validation(client, auth_headers):
    """默认 Oracle；类型 + 架构组合非法时 400；SQL Server 无主从。"""
    default_group = await _create_group(client, auth_headers, name="默认组", form="cluster")
    assert default_group["db_type"] == "oracle"

    assert (
        await _create_group(client, auth_headers, name="MySQL集群", form="cluster", db_type="mysql")
    )["db_type"] == "mysql"
    assert (
        await _create_group(
            client, auth_headers, name="PG主从", form="master_slave", db_type="postgresql"
        )
    )["form"] == "master_slave"
    assert (
        await _create_group(
            client, auth_headers, name="AlwaysOn", form="cluster", db_type="sqlserver"
        )
    )["db_type"] == "sqlserver"

    # SQL Server 不支持主从
    sqlserver_ms = await client.post(
        "/api/assets/groups",
        json={"name": "非法SQLServer主从", "db_type": "sqlserver", "form": "master_slave"},
        headers=auth_headers,
    )
    assert sqlserver_ms.status_code == 400
    assert "不支持架构" in sqlserver_ms.json()["detail"]

    # 未知类型/架构是 422（Pydantic Literal）
    bad_type = await client.post(
        "/api/assets/groups",
        json={"name": "未知类型", "db_type": "mongodb", "form": "cluster"},
        headers=auth_headers,
    )
    assert bad_type.status_code == 422
    bad_form = await client.post(
        "/api/assets/groups",
        json={"name": "未知架构", "db_type": "mysql", "form": "rac"},
        headers=auth_headers,
    )
    assert bad_form.status_code == 422


async def test_mgr_node_role_allowed_in_cluster_group(client, auth_headers):
    group = await _create_group(client, auth_headers, name="MGR集群", form="cluster", db_type="mysql")
    host = await _create_host(client, auth_headers, name="mgr1", ip="10.5.0.1")
    response = await _add_member(client, auth_headers, group["id"], host["id"], "mgr_node")
    assert response.status_code == 200, response.text
    assert response.json()["members"][0]["role"] == "mgr_node"


async def test_mount_requires_matching_db_type(client, auth_headers):
    """实例类型必须与资产组类型一致。"""
    oracle_group = await _create_group(client, auth_headers, name="Oracle组", form="cluster")
    oracle_host = await _create_host(client, auth_headers, name="o1", ip="10.5.1.1")
    oracle_instance = await _create_instance(client, auth_headers, name="o-inst")
    mysql_instance = await _create_instance(
        client, auth_headers, name="m-inst", db_type="mysql", host="10.5.1.2", port=3306
    )
    await _add_member(client, auth_headers, oracle_group["id"], oracle_host["id"], "rac_node")

    mismatch = await _mount(
        client, auth_headers, oracle_group["id"], oracle_host["id"], mysql_instance["id"]
    )
    assert mismatch.status_code == 400
    assert "不一致" in mismatch.json()["detail"]

    ok = await _mount(
        client, auth_headers, oracle_group["id"], oracle_host["id"], oracle_instance["id"]
    )
    assert ok.status_code == 200

    mysql_group = await _create_group(
        client, auth_headers, name="MySQL组", form="cluster", db_type="mysql"
    )
    mysql_host = await _create_host(client, auth_headers, name="m1", ip="10.5.1.3")
    await _add_member(client, auth_headers, mysql_group["id"], mysql_host["id"], "mgr_node")
    mysql_ok = await _mount(
        client, auth_headers, mysql_group["id"], mysql_host["id"], mysql_instance["id"]
    )
    assert mysql_ok.status_code == 200


async def test_change_group_db_type_rules(client, auth_headers):
    """组内有挂载实例时类型不可改；无挂载可改且需满足类型+架构组合。"""
    group = await _create_group(client, auth_headers, name="待改类型", form="cluster", db_type="mysql")
    host = await _create_host(client, auth_headers)
    instance = await _create_instance(
        client, auth_headers, name="m-inst", db_type="mysql", host="10.0.0.11", port=3306
    )
    await _add_member(client, auth_headers, group["id"], host["id"], "mgr_node")
    await _mount(client, auth_headers, group["id"], host["id"], instance["id"])

    blocked = await client.patch(
        f"/api/assets/groups/{group['id']}",
        json={"db_type": "oracle"},
        headers=auth_headers,
    )
    assert blocked.status_code == 400
    assert "类型不可修改" in blocked.json()["detail"]

    # 非法组合同样拒绝（SQL Server 无主从）
    bad_combo = await client.patch(
        f"/api/assets/groups/{group['id']}",
        json={"db_type": "sqlserver", "form": "master_slave"},
        headers=auth_headers,
    )
    assert bad_combo.status_code == 400

    # 移出实例后可以改类型（成员角色仍合法，形态不变）
    await client.delete(
        f"/api/assets/groups/{group['id']}/members/{host['id']}/instances/{instance['id']}",
        headers=auth_headers,
    )
    changed = await client.patch(
        f"/api/assets/groups/{group['id']}",
        json={"db_type": "postgresql"},
        headers=auth_headers,
    )
    assert changed.status_code == 200
    assert changed.json()["db_type"] == "postgresql"
    assert changed.json()["form"] == "cluster"

    # 移除成员后（角色不再冲突）才能改形态
    await client.delete(
        f"/api/assets/groups/{group['id']}/members/{host['id']}", headers=auth_headers
    )
    changed_form = await client.patch(
        f"/api/assets/groups/{group['id']}",
        json={"form": "master_slave"},
        headers=auth_headers,
    )
    assert changed_form.status_code == 200
    assert changed_form.json()["form"] == "master_slave"


async def test_summary_endpoint_removed(client, auth_headers):
    """v1.2：信息汇总功能整体移除，接口不再存在（PRD1.2 3.1）。"""
    response = await client.get("/api/assets/summary", headers=auth_headers)
    assert response.status_code == 404


# ===== 角色矩阵按类型+架构收紧（PRD1.3 2.1） =====


async def test_role_matrix_is_type_specific(client, auth_headers):
    """同形态下角色随数据库类型不同：Oracle 集群无 MGR 节点，MySQL/PG 集群为 MGR 节点 + 从库。"""
    oracle_cluster = await _create_group(
        client, auth_headers, name="Oracle集群", form="cluster", db_type="oracle"
    )
    oracle_host = await _create_host(client, auth_headers, name="o-role", ip="10.9.0.1")

    # Oracle 集群：MGR 节点越界；RAC 节点与备库合法
    assert (
        await _add_member(client, auth_headers, oracle_cluster["id"], oracle_host["id"], "mgr_node")
    ).status_code == 400
    assert (
        await _add_member(client, auth_headers, oracle_cluster["id"], oracle_host["id"], "rac_node")
    ).status_code == 200

    mysql_cluster = await _create_group(
        client, auth_headers, name="MySQL集群", form="cluster", db_type="mysql"
    )
    mysql_mgr = await _create_host(client, auth_headers, name="m-mgr", ip="10.9.0.2")
    mysql_replica = await _create_host(client, auth_headers, name="m-replica", ip="10.9.0.7")
    # MySQL 集群：MGR 节点 + 从库合法；RAC 节点越界
    assert (
        await _add_member(client, auth_headers, mysql_cluster["id"], mysql_mgr["id"], "rac_node")
    ).status_code == 400
    assert (
        await _add_member(
            client, auth_headers, mysql_cluster["id"], mysql_mgr["id"], "mgr_node"
        )
    ).status_code == 200
    # v1.4：MySQL 集群允许从库
    standby = await _add_member(
        client, auth_headers, mysql_cluster["id"], mysql_replica["id"], "standby"
    )
    assert standby.status_code == 200
    assert standby.json()["members"][-1]["role"] == "standby"

    pg_cluster = await _create_group(
        client, auth_headers, name="PG集群", form="cluster", db_type="postgresql"
    )
    pg_host = await _create_host(client, auth_headers, name="pg-role", ip="10.9.0.3")
    pg_replica = await _create_host(client, auth_headers, name="pg-replica", ip="10.9.0.8")
    assert (
        await _add_member(client, auth_headers, pg_cluster["id"], pg_host["id"], "rac_node")
    ).status_code == 400
    assert (
        await _add_member(client, auth_headers, pg_cluster["id"], pg_host["id"], "mgr_node")
    ).status_code == 200
    # v1.4：PostgreSQL 集群允许从库
    assert (
        await _add_member(client, auth_headers, pg_cluster["id"], pg_replica["id"], "standby")
    ).status_code == 200

    # SQL Server Always On：主副本/副本合法，MGR 节点越界
    mssql_cluster = await _create_group(
        client, auth_headers, name="AlwaysOn", form="cluster", db_type="sqlserver"
    )
    mssql_primary = await _create_host(client, auth_headers, name="ms-p", ip="10.9.0.4")
    mssql_replica = await _create_host(client, auth_headers, name="ms-s", ip="10.9.0.5")
    mssql_bad = await _create_host(client, auth_headers, name="ms-bad", ip="10.9.0.6")
    assert (
        await _add_member(client, auth_headers, mssql_cluster["id"], mssql_primary["id"], "primary")
    ).status_code == 200
    assert (
        await _add_member(client, auth_headers, mssql_cluster["id"], mssql_replica["id"], "standby")
    ).status_code == 200
    assert (
        await _add_member(client, auth_headers, mssql_cluster["id"], mssql_bad["id"], "mgr_node")
    ).status_code == 400


async def test_role_matrix_full_grid(client, auth_headers):
    """全组合校验（PRD1.4 2.1）：4 类型 × 全部架构 × 全部角色，接口行为与矩阵完全一致。"""
    from app.services.assets import TYPE_FORM_ROLES, TYPE_FORMS

    all_roles = ["rac_node", "mgr_node", "primary", "standby", "standalone"]
    checked = 0
    for db_type in sorted(TYPE_FORMS):
        for form in sorted(TYPE_FORMS[db_type]):
            group = await _create_group(
                client, auth_headers, name=f"{db_type}-{form}组", form=form, db_type=db_type
            )
            expected = TYPE_FORM_ROLES[db_type][form]
            for index, role in enumerate(all_roles):
                host = await _create_host(
                    client,
                    auth_headers,
                    name=f"{db_type}-{form}-{role}",
                    ip=f"10.11.{checked // 200}.{checked % 200 + 1}",
                )
                response = await _add_member(
                    client, auth_headers, group["id"], host["id"], role
                )
                if role in expected:
                    assert response.status_code == 200, (
                        f"{db_type}/{form} 应允许 {role}，实际 {response.status_code}"
                    )
                    assert response.json()["members"][-1]["role"] == role
                else:
                    assert response.status_code == 400, (
                        f"{db_type}/{form} 应拒绝 {role}，实际 {response.status_code}"
                    )
                    assert "不支持角色" in response.json()["detail"]
                checked += 1

    # 4 类型架构组合共 11 个，每个 5 角色
    assert checked == 55


async def test_update_member_role_respects_type_matrix(client, auth_headers):
    """改角色同样按类型+架构校验；跨类型角色返回 400。"""
    group = await _create_group(
        client, auth_headers, name="MGR改组", form="cluster", db_type="mysql"
    )
    host = await _create_host(client, auth_headers, name="mgr-upd", ip="10.9.1.1")
    await _add_member(client, auth_headers, group["id"], host["id"], "mgr_node")

    bad = await client.patch(
        f"/api/assets/groups/{group['id']}/members/{host['id']}",
        json={"role": "rac_node"},
        headers=auth_headers,
    )
    assert bad.status_code == 400
    assert "不支持角色" in bad.json()["detail"]

    ok = await client.patch(
        f"/api/assets/groups/{group['id']}/members/{host['id']}",
        json={"role": "mgr_node"},
        headers=auth_headers,
    )
    assert ok.status_code == 200
    assert ok.json()["members"][0]["role"] == "mgr_node"


async def test_change_group_type_rejected_when_roles_incompatible(client, auth_headers):
    """改数据库类型时也要校验现有成员角色（Oracle RAC 节点不能直接变成 MySQL 集群）。"""
    group = await _create_group(
        client, auth_headers, name="待改类型角色", form="cluster", db_type="oracle"
    )
    host = await _create_host(client, auth_headers, name="rac-2", ip="10.9.2.1")
    await _add_member(client, auth_headers, group["id"], host["id"], "rac_node")

    response = await client.patch(
        f"/api/assets/groups/{group['id']}",
        json={"db_type": "mysql"},
        headers=auth_headers,
    )
    assert response.status_code == 400
    assert "不兼容" in response.json()["detail"]


async def test_stale_incompatible_role_is_listed_and_requires_fix(client, auth_headers):
    """存量不合规角色（如 Oracle 集群里的 MGR 节点）不迁移：列表原样返回，改角色必须合法。"""
    group = await _create_group(
        client, auth_headers, name="存量脏角色", form="cluster", db_type="oracle"
    )
    host = await _create_host(client, auth_headers, name="legacy", ip="10.9.3.1")
    # 直接走应用连接池写入历史脏数据（模拟升级前遗留，绕过服务层矩阵校验）
    await client.app.state.storage.pool.execute(
        "INSERT INTO asset_group_members (group_id, host_id, role) VALUES ($1, $2, 'mgr_node')",
        group["id"],
        host["id"],
    )

    listed = await client.get("/api/assets/groups", headers=auth_headers)
    assert listed.status_code == 200
    target = next(item for item in listed.json() if item["id"] == group["id"])
    assert target["members"][0]["role"] == "mgr_node"

    # 编辑角色：原值非法，必须改为合法角色
    still_bad = await client.patch(
        f"/api/assets/groups/{group['id']}/members/{host['id']}",
        json={"role": "mgr_node"},
        headers=auth_headers,
    )
    assert still_bad.status_code == 400
    fixed = await client.patch(
        f"/api/assets/groups/{group['id']}/members/{host['id']}",
        json={"role": "rac_node"},
        headers=auth_headers,
    )
    assert fixed.status_code == 200
    assert fixed.json()["members"][0]["role"] == "rac_node"


async def test_member_instance_carries_business_system(client, auth_headers):
    """成员实例输出带业务系统（PRD1.3 2.2）；未登记为 null。"""
    group = await _create_group(client, auth_headers, name="业务系统组", form="cluster")
    host = await _create_host(client, auth_headers, name="biz-host", ip="10.9.4.1")
    with_biz = await _create_instance(
        client, auth_headers, name="biz-inst", business_system="风控系统"
    )
    without_biz = await _create_instance(
        client, auth_headers, name="plain-inst", host="10.9.4.2"
    )
    await _add_member(client, auth_headers, group["id"], host["id"], "rac_node")
    await _mount(client, auth_headers, group["id"], host["id"], with_biz["id"])
    moved = await _mount(client, auth_headers, group["id"], host["id"], without_biz["id"])
    assert moved.status_code == 200

    listed = await client.get("/api/assets/groups", headers=auth_headers)
    assert listed.status_code == 200
    target = next(item for item in listed.json() if item["id"] == group["id"])
    instances = {item["instance_name"]: item for item in target["members"][0]["instances"]}
    assert instances["biz-inst"]["business_system"] == "风控系统"
    assert instances["plain-inst"]["business_system"] is None


