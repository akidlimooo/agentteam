"""M1 认证与实例接入接口测试（对应 PRD 验收标准 2、12）。"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import text

from app.core.version import APP_VERSION


async def _login(client, username="admin", password="admin123"):
    return await client.post("/api/auth/login", json={"username": username, "password": password})


async def test_health(client):
    response = await client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    # 部署后靠版本号与前端主包名确认实际运行的是哪个包
    assert body["version"] == APP_VERSION
    assert body["version"] != "1.0.0"
    # 提交号用于确认目标机跑的就是本次交付的代码（打包脚本写入）。
    # 源码直跑时为 unknown；打成安装包后必须是 7 位提交号，见 deploy/build_binary.sh
    assert "commit" in body
    assert body["commit"] == "unknown" or len(body["commit"]) >= 7
    assert body["frontend"] is None or body["frontend"].startswith("index-")


async def test_login_success_and_me(client):
    response = await _login(client)
    assert response.status_code == 200
    body = response.json()
    assert body["username"] == "admin"
    assert body["access_token"]

    me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200
    assert me.json()["username"] == "admin"


async def test_login_wrong_password(client):
    response = await _login(client, password="wrong-password")
    assert response.status_code == 401
    assert "用户名或密码错误" in response.json()["detail"]


async def test_login_unknown_user(client):
    response = await _login(client, username="ghost")
    assert response.status_code == 401


@pytest.mark.parametrize(
    "path,method",
    [
        ("/api/instances", "get"),
        ("/api/dashboard/kpi", "get"),
        ("/api/settings", "get"),
        ("/api/ai/reports", "get"),
    ],
)
async def test_protected_endpoints_require_login(client, path, method):
    response = await getattr(client, method)(path)
    assert response.status_code == 401


async def test_invalid_token_rejected(client):
    response = await client.get("/api/instances", headers={"Authorization": "Bearer not-a-token"})
    assert response.status_code == 401


async def test_logout_revokes_token(client, token):
    headers = {"Authorization": f"Bearer {token}"}
    assert (await client.get("/api/auth/me", headers=headers)).status_code == 200
    logout = await client.post("/api/auth/logout", headers=headers)
    assert logout.status_code == 200
    assert (await client.get("/api/auth/me", headers=headers)).status_code == 401


async def test_change_password(client, auth_headers):
    response = await client.post(
        "/api/auth/change-password",
        json={"old_password": "admin123", "new_password": "newpass123"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    assert (await _login(client, password="newpass123")).status_code == 200
    assert (await _login(client, password="admin123")).status_code == 401


async def test_change_password_wrong_old(client, auth_headers):
    response = await client.post(
        "/api/auth/change-password",
        json={"old_password": "bad", "new_password": "newpass123"},
        headers=auth_headers,
    )
    assert response.status_code == 400


async def test_instance_crud(client, auth_headers):
    payload = {
        "name": "pg-prod-01",
        "db_type": "postgresql",
        "host": "127.0.0.1",
        "port": 55432,
        "database_name": "dbops",
        "username": "reader",
        "password": "secret-pass",
        "environment": "production",
        "enabled": True,
    }
    created = await client.post("/api/instances", json=payload, headers=auth_headers)
    assert created.status_code == 201, created.text
    body = created.json()
    instance_id = body["id"]
    assert body["name"] == "pg-prod-01"
    assert "password" not in body and "password_enc" not in body

    listed = await client.get("/api/instances", headers=auth_headers)
    assert listed.status_code == 200
    assert len(listed.json()) == 1
    assert listed.json()[0]["id"] == instance_id

    updated = await client.put(
        f"/api/instances/{instance_id}",
        json={"environment": "test", "port": 55432},
        headers=auth_headers,
    )
    assert updated.status_code == 200
    assert updated.json()["environment"] == "test"

    disabled = await client.put(
        f"/api/instances/{instance_id}/enabled", json={"enabled": False}, headers=auth_headers
    )
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False

    deleted = await client.delete(f"/api/instances/{instance_id}", headers=auth_headers)
    assert deleted.status_code == 204
    assert (await client.get(f"/api/instances/{instance_id}", headers=auth_headers)).status_code == 404


async def test_duplicate_instance_name_conflict(client, auth_headers):
    payload = {
        "name": "dup",
        "db_type": "mysql",
        "host": "127.0.0.1",
        "port": 3306,
        "database_name": "dup_db",
        "username": "u",
        "password": "p",
    }
    assert (await client.post("/api/instances", json=payload, headers=auth_headers)).status_code == 201
    duplicate = await client.post("/api/instances", json=payload, headers=auth_headers)
    assert duplicate.status_code == 409


async def test_instance_validation_rejects_bad_type(client, auth_headers):
    payload = {
        "name": "bad",
        "db_type": "mongodb",
        "host": "127.0.0.1",
        "port": 27017,
        "database_name": "bad_db",
        "username": "u",
        "password": "p",
    }
    response = await client.post("/api/instances", json=payload, headers=auth_headers)
    assert response.status_code == 422


async def test_credentials_encrypted_and_not_logged(client, auth_headers, api_settings, caplog):
    plain = "super-secret-password-123"
    payload = {
        "name": "enc-check",
        "db_type": "postgresql",
        "host": "127.0.0.1",
        "port": 55432,
        "database_name": "dbops_test",
        "username": "reader",
        "password": plain,
    }
    with caplog.at_level(logging.DEBUG):
        created = await client.post("/api/instances", json=payload, headers=auth_headers)
    assert created.status_code == 201
    assert plain not in created.text
    assert plain not in caplog.text

    app = client.app  # type: ignore[attr-defined]
    row = await app.state.storage.pool.fetchrow("SELECT password_enc FROM instances")
    assert row["password_enc"] != plain
    # 可解密回原文（说明密钥与密文匹配）
    assert app.state.cipher.decrypt(row["password_enc"]) == plain


async def test_instance_business_system_and_remark(client, auth_headers):
    """v1.2：业务系统 / 备注可空字段可保存并回显，不传时为 null。"""
    payload = {
        "name": "biz-inst",
        "db_type": "oracle",
        "host": "127.0.0.1",
        "port": 1521,
        "database_name": "ORCL",
        "username": "system",
        "password": "oracle-pass",
        "business_system": "订单中心",
        "remark": "核心交易库，变更需审批",
    }
    created = await client.post("/api/instances", json=payload, headers=auth_headers)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["business_system"] == "订单中心"
    assert body["remark"] == "核心交易库，变更需审批"
    instance_id = body["id"]

    detail = await client.get(f"/api/instances/{instance_id}", headers=auth_headers)
    assert detail.json()["business_system"] == "订单中心"

    listed = await client.get("/api/instances", headers=auth_headers)
    assert listed.json()[0]["business_system"] == "订单中心"
    assert listed.json()[0]["remark"] == "核心交易库，变更需审批"

    # 不传两字段时为 null（存量语义）
    minimal = await client.post(
        "/api/instances",
        json={
            "name": "no-biz",
            "db_type": "mysql",
            "host": "127.0.0.1",
            "port": 3306,
            "database_name": "shop",
            "username": "root",
            "password": "p",
        },
        headers=auth_headers,
    )
    assert minimal.status_code == 201, minimal.text
    assert minimal.json()["business_system"] is None
    assert minimal.json()["remark"] is None

    # 更新可写入备注而不影响其他字段
    patched = await client.put(
        f"/api/instances/{instance_id}",
        json={"remark": "已迁移至新机房"},
        headers=auth_headers,
    )
    assert patched.status_code == 200
    assert patched.json()["remark"] == "已迁移至新机房"
    assert patched.json()["business_system"] == "订单中心"


async def test_instance_database_name_and_password_required(client, auth_headers):
    """v1.2：数据库名与密码必填（创建 422、更新传空 422）。"""
    base = {
        "name": "required-check",
        "db_type": "oracle",
        "host": "127.0.0.1",
        "port": 1521,
        "database_name": "ORCL",
        "username": "system",
        "password": "secret",
    }

    no_dbname = {**base, "database_name": ""}
    response = await client.post("/api/instances", json=no_dbname, headers=auth_headers)
    assert response.status_code == 422

    missing_dbname = {k: v for k, v in base.items() if k != "database_name"}
    response = await client.post("/api/instances", json=missing_dbname, headers=auth_headers)
    assert response.status_code == 422

    no_password = {**base, "password": ""}
    response = await client.post("/api/instances", json=no_password, headers=auth_headers)
    assert response.status_code == 422

    blank_dbname = {**base, "database_name": "   "}
    response = await client.post("/api/instances", json=blank_dbname, headers=auth_headers)
    assert response.status_code == 422

    created = await client.post("/api/instances", json=base, headers=auth_headers)
    assert created.status_code == 201, created.text
    instance_id = created.json()["id"]

    # 更新时传空数据库名被拒绝
    response = await client.put(
        f"/api/instances/{instance_id}", json={"database_name": ""}, headers=auth_headers
    )
    assert response.status_code == 422

    # 更新时不传密码表示保留原密码（可正常解密）
    updated = await client.put(
        f"/api/instances/{instance_id}", json={"remark": "改备注"}, headers=auth_headers
    )
    assert updated.status_code == 200
    app = client.app  # type: ignore[attr-defined]
    row = await app.state.storage.pool.fetchrow(
        "SELECT password_enc FROM instances WHERE id = $1", instance_id
    )
    assert app.state.cipher.decrypt(row["password_enc"]) == "secret"


async def test_connection_test_real_postgres_success(client, auth_headers):
    """标准 2：连通性测试成功（使用本地真实 PostgreSQL）。"""
    response = await client.post(
        "/api/instances/test-connection",
        json={
            "db_type": "postgresql",
            "host": "127.0.0.1",
            "port": 55432,
            "database_name": "dbops_test",
            "username": "postgres",
            "password": "",
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True, body
    assert "PostgreSQL" in (body["version"] or "")


async def test_connection_test_network_failure(client, auth_headers):
    """标准 2：错误地址给出明确原因。"""
    response = await client.post(
        "/api/instances/test-connection",
        json={
            "db_type": "postgresql",
            "host": "127.0.0.1",
            "port": 1,
            "database_name": "x",
            "username": "u",
            "password": "p",
        },
        headers=auth_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["error_kind"] in ("network", "unknown")
    assert body["message"]


async def test_collect_now_with_real_instance(client, auth_headers):
    """M1-6：真实实例手动采集写入会话/指标。"""
    payload = {
        "name": "pg-local",
        "db_type": "postgresql",
        "host": "127.0.0.1",
        "port": 55432,
        "database_name": "dbops_test",
        "username": "postgres",
        "password": "postgres",
        "enabled": True,
    }
    created = await client.post("/api/instances", json=payload, headers=auth_headers)
    assert created.status_code == 201
    instance_id = created.json()["id"]

    response = await client.post(f"/api/instances/{instance_id}/collect", headers=auth_headers)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["metrics"] > 0

    app = client.app  # type: ignore[attr-defined]
    metrics = await app.state.storage.pool.fetchval(
        "SELECT count(*) FROM metrics WHERE instance_id = $1", instance_id
    )
    assert metrics > 0
    status = await app.state.storage.pool.fetchrow(
        "SELECT * FROM instance_status WHERE instance_id = $1", instance_id
    )
    assert status["total_collections"] == 1
    assert status["last_success_at"] is not None

    detail = await client.get(f"/api/instances/{instance_id}", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["last_success_at"] is not None


async def test_collect_now_missing_instance(client, auth_headers):
    response = await client.post("/api/instances/9999/collect", headers=auth_headers)
    assert response.status_code == 404


# ===== V3 A1：环境枚举收敛 =====


def _instance_payload(**overrides):
    payload = {
        "name": "env-probe",
        "db_type": "postgresql",
        "host": "127.0.0.1",
        "port": 5432,
        "database_name": "probe_db",
        "username": "u",
        "password": "p",
        "environment": "production",
    }
    payload.update(overrides)
    return payload


async def test_environment_defaults_to_production(client, auth_headers):
    payload = _instance_payload()
    payload.pop("environment")
    created = await client.post("/api/instances", json=payload, headers=auth_headers)
    assert created.status_code == 201, created.text
    assert created.json()["environment"] == "production"
    assert created.json()["environment_deprecated"] is False


async def test_environment_rejects_deprecated_values(client, auth_headers):
    for bad in ("staging", "development", "prod"):
        response = await client.post(
            "/api/instances", json=_instance_payload(environment=bad), headers=auth_headers
        )
        assert response.status_code == 422, f"environment={bad} -> {response.status_code}"


async def test_environment_update_only_accepts_production_or_test(client, auth_headers):
    created = await client.post("/api/instances", json=_instance_payload(), headers=auth_headers)
    assert created.status_code == 201
    instance_id = created.json()["id"]

    bad = await client.put(
        f"/api/instances/{instance_id}", json={"environment": "staging"}, headers=auth_headers
    )
    assert bad.status_code == 422

    ok = await client.put(
        f"/api/instances/{instance_id}", json={"environment": "test"}, headers=auth_headers
    )
    assert ok.status_code == 200
    assert ok.json()["environment"] == "test"


async def test_legacy_environment_marked_deprecated_without_rewriting(client, auth_headers):
    """存量非生产/测试值：不改库，只在响应里标记，提示管理员手工调整。"""
    created = await client.post("/api/instances", json=_instance_payload(), headers=auth_headers)
    instance_id = created.json()["id"]

    app = client.app  # type: ignore[attr-defined]
    await app.state.storage.pool.execute(
        "UPDATE instances SET environment = 'staging' WHERE id = $1", instance_id
    )

    listed = await client.get("/api/instances", headers=auth_headers)
    row = next(item for item in listed.json() if item["id"] == instance_id)
    assert row["environment"] == "staging"
    assert row["environment_deprecated"] is True

    detail = await client.get(f"/api/instances/{instance_id}", headers=auth_headers)
    assert detail.json()["environment_deprecated"] is True

    # 管理员改回合规值后标记消失
    fixed = await client.put(
        f"/api/instances/{instance_id}", json={"environment": "production"}, headers=auth_headers
    )
    assert fixed.status_code == 200
    assert fixed.json()["environment_deprecated"] is False
