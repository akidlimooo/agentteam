"""只读用户（viewer）与用户管理接口测试。"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.asyncio

INSTANCE_PAYLOAD = {
    "name": "viewer-probe",
    "db_type": "postgresql",
    "host": "127.0.0.1",
    "port": 5432,
    "database_name": "postgres",
    "username": "reader",
    "password": "secret",
    "environment": "test",
}


async def _create_viewer(client, auth_headers, username: str = "viewer1", password: str = "viewer123"):
    response = await client.post(
        "/api/users",
        json={"username": username, "password": password, "role": "viewer"},
        headers=auth_headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _login(client, username: str, password: str) -> str:
    response = await client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


async def test_admin_creates_viewer_and_viewer_can_login(client, auth_headers):
    created = await _create_viewer(client, auth_headers)
    assert created["role"] == "viewer"
    assert created["enabled"] is True
    assert "password_hash" not in created

    token = await _login(client, "viewer1", "viewer123")
    me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    body = me.json()
    assert body["username"] == "viewer1"
    assert body["role"] == "viewer"
    assert body["is_admin"] is False


async def test_admin_me_reports_admin_role(client, auth_headers):
    me = await client.get("/api/auth/me", headers=auth_headers)
    assert me.status_code == 200
    assert me.json()["role"] == "admin"
    assert me.json()["is_admin"] is True


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("post", "/api/instances", {"json": INSTANCE_PAYLOAD}),
        ("put", "/api/instances/1", {"json": {"name": "renamed"}}),
        ("delete", "/api/instances/1", {}),
        ("put", "/api/instances/1/enabled", {"json": {"enabled": False}}),
        ("post", "/api/instances/1/collect", {}),
        ("post", "/api/instances/1/test-connection", {}),
        ("put", "/api/settings", {"json": {}}),
        ("post", "/api/settings/purge", {}),
        ("post", "/api/backups", {}),
        ("post", "/api/backups/restore", {"files": {"file": ("b.tar.gz", b"x")}}),
        ("delete", "/api/ai/reports/1", {}),
        ("post", "/api/users", {"json": {"username": "x", "password": "123456"}}),
    ],
)
async def test_viewer_blocked_on_write_endpoints(
    client, auth_headers, method: str, path: str, kwargs: dict
):
    await _create_viewer(client, auth_headers)
    token = await _login(client, "viewer1", "viewer123")
    headers = {"Authorization": f"Bearer {token}"}

    response = await client.request(method.upper(), path, headers=headers, **kwargs)

    # 连接测试与写操作的区别：test-connection 属只读探测，viewer 允许
    if path.endswith("/test-connection"):
        assert response.status_code != 403, response.text
        return
    assert response.status_code == 403, f"{method} {path} -> {response.status_code}"


async def test_viewer_can_read_monitoring_data(client, auth_headers):
    await _create_viewer(client, auth_headers)
    token = await _login(client, "viewer1", "viewer123")
    headers = {"Authorization": f"Bearer {token}"}

    for path in ("/api/instances", "/api/settings", "/api/settings/storage", "/api/auth/me"):
        response = await client.get(path, headers=headers)
        assert response.status_code == 200, f"{path} -> {response.status_code}: {response.text}"


async def test_viewer_cannot_access_user_management(client, auth_headers):
    await _create_viewer(client, auth_headers)
    token = await _login(client, "viewer1", "viewer123")
    headers = {"Authorization": f"Bearer {token}"}

    response = await client.get("/api/users", headers=headers)
    assert response.status_code == 403


async def test_disabled_viewer_token_rejected_and_login_denied(client, auth_headers):
    created = await _create_viewer(client, auth_headers)
    token = await _login(client, "viewer1", "viewer123")
    headers = {"Authorization": f"Bearer {token}"}
    assert (await client.get("/api/auth/me", headers=headers)).status_code == 200

    patched = await client.patch(
        f"/api/users/{created['id']}", json={"enabled": False}, headers=auth_headers
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["enabled"] is False

    stale = await client.get("/api/auth/me", headers=headers)
    assert stale.status_code == 401

    denied = await client.post(
        "/api/auth/login", json={"username": "viewer1", "password": "viewer123"}
    )
    assert denied.status_code == 403


async def test_admin_cannot_disable_self_or_bootstrap_admin(client, auth_headers):
    users = await client.get("/api/users", headers=auth_headers)
    assert users.status_code == 200
    admin_row = next(row for row in users.json() if row["username"] == "admin")

    response = await client.patch(
        f"/api/users/{admin_row['id']}", json={"enabled": False}, headers=auth_headers
    )
    assert response.status_code == 400
    assert "停用" in response.json()["detail"]


async def test_duplicate_username_rejected(client, auth_headers):
    await _create_viewer(client, auth_headers)
    response = await client.post(
        "/api/users",
        json={"username": "viewer1", "password": "another123", "role": "viewer"},
        headers=auth_headers,
    )
    assert response.status_code == 409


async def test_reset_password_then_login_with_new_password(client, auth_headers):
    created = await _create_viewer(client, auth_headers)

    patched = await client.patch(
        f"/api/users/{created['id']}", json={"password": "newpass123"}, headers=auth_headers
    )
    assert patched.status_code == 200, patched.text

    old = await client.post(
        "/api/auth/login", json={"username": "viewer1", "password": "viewer123"}
    )
    assert old.status_code == 401

    new = await client.post(
        "/api/auth/login", json={"username": "viewer1", "password": "newpass123"}
    )
    assert new.status_code == 200
