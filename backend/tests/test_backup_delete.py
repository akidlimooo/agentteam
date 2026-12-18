"""1.2 P5：备份删除接口（G3 方案 A：先删文件、再删记录）。

覆盖：管理员成功删除（记录 + 文件）、只读用户 403、记录不存在 404、
文件不存在仍删记录、文件删除失败保留记录并报错、越界路径拒绝、操作日志。
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from app.core.config import Settings


async def _pool(client):
    return client.app.state.storage.pool  # type: ignore[attr-defined]


async def _create_backup(
    client,
    settings: Settings,
    *,
    filename: str = "dbops-backup-20260101-000000.tar.gz",
    path: str | None = None,
    create_file: bool = True,
    write_inside: bool = True,
) -> tuple[int, Path]:
    """插入一条备份记录，并在备份目录内创建对应文件。"""
    backup_dir = Path(settings.backup_dir)
    file_path = Path(path) if path is not None else backup_dir / filename
    if create_file:
        if write_inside:
            backup_dir.mkdir(parents=True, exist_ok=True)
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_bytes(b"backup-bytes")
        else:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_bytes(b"outside-bytes")
    pool = await _pool(client)
    backup_id = int(
        await pool.fetchval(
            "INSERT INTO backups (filename, path, size_bytes, includes_detail, kind) "
            "VALUES ($1, $2, 1024, false, 'manual') RETURNING id",
            filename,
            str(file_path),
        )
    )
    return backup_id, file_path


async def _viewer_headers(client, auth_headers) -> dict[str, str]:
    created = await client.post(
        "/api/users",
        json={"username": "viewer1", "password": "viewer123", "role": "viewer"},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    login = await client.post(
        "/api/auth/login", json={"username": "viewer1", "password": "viewer123"}
    )
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


async def test_admin_delete_removes_record_and_file(client, auth_headers, api_settings):
    backup_id, file_path = await _create_backup(client, api_settings)
    assert file_path.exists()

    response = await client.delete(f"/api/backups/{backup_id}", headers=auth_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "id": backup_id,
        "filename": "dbops-backup-20260101-000000.tar.gz",
        "file_deleted": True,
        "file_missing": False,
    }
    assert not file_path.exists()
    pool = await _pool(client)
    assert await pool.fetchval("SELECT count(*) FROM backups WHERE id = $1", backup_id) == 0

    listed = await client.get("/api/backups", headers=auth_headers)
    assert listed.status_code == 200
    assert all(item["id"] != backup_id for item in listed.json()["items"])


async def test_viewer_cannot_delete(client, auth_headers, api_settings):
    backup_id, file_path = await _create_backup(client, api_settings)
    viewer = await _viewer_headers(client, auth_headers)

    response = await client.delete(f"/api/backups/{backup_id}", headers=viewer)
    assert response.status_code == 403, response.text
    assert file_path.exists()
    pool = await _pool(client)
    assert await pool.fetchval("SELECT count(*) FROM backups WHERE id = $1", backup_id) == 1


async def test_unknown_backup_returns_404(client, auth_headers):
    response = await client.delete("/api/backups/999999", headers=auth_headers)
    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "备份不存在"


async def test_missing_file_still_deletes_record(client, auth_headers, api_settings):
    backup_id, file_path = await _create_backup(client, api_settings, create_file=False)
    assert not file_path.exists()

    response = await client.delete(f"/api/backups/{backup_id}", headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.json()["file_missing"] is True
    assert response.json()["file_deleted"] is False
    pool = await _pool(client)
    assert await pool.fetchval("SELECT count(*) FROM backups WHERE id = $1", backup_id) == 0


async def test_file_delete_failure_keeps_record(
    client, auth_headers, api_settings, monkeypatch
):
    backup_id, file_path = await _create_backup(client, api_settings)
    original_unlink = Path.unlink

    def _raise(self, *args, **kwargs):
        if self == file_path.resolve():
            raise OSError("permission denied")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _raise)

    response = await client.delete(f"/api/backups/{backup_id}", headers=auth_headers)
    assert response.status_code == 500, response.text
    assert "删除失败" in response.json()["detail"]
    assert file_path.exists()
    pool = await _pool(client)
    assert await pool.fetchval("SELECT count(*) FROM backups WHERE id = $1", backup_id) == 1


async def test_path_outside_backup_dir_is_rejected(
    client, auth_headers, api_settings, tmp_path
):
    outside = tmp_path / "outside" / "dbops-backup-evil.tar.gz"
    backup_id, file_path = await _create_backup(
        client,
        api_settings,
        filename="dbops-backup-evil.tar.gz",
        path=str(outside),
        write_inside=False,
    )
    assert file_path.exists()

    response = await client.delete(f"/api/backups/{backup_id}", headers=auth_headers)
    assert response.status_code == 400, response.text
    assert file_path.exists()
    pool = await _pool(client)
    assert await pool.fetchval("SELECT count(*) FROM backups WHERE id = $1", backup_id) == 1


async def test_filename_mismatch_is_rejected(client, auth_headers, api_settings):
    """记录文件名与磁盘文件不一致（手工改库/迁移残留）时拒绝删除，避免误删。"""
    other = Path(api_settings.backup_dir) / "other.tar.gz"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_bytes(b"x")
    pool = await _pool(client)
    backup_id = int(
        await pool.fetchval(
            "INSERT INTO backups (filename, path, size_bytes) VALUES ($1, $2, 1) RETURNING id",
            "dbops-backup-renamed.tar.gz",
            str(other),
        )
    )

    response = await client.delete(f"/api/backups/{backup_id}", headers=auth_headers)
    assert response.status_code == 400, response.text
    assert other.exists()


async def test_delete_logs_operator_and_result(
    client, auth_headers, api_settings, caplog
):
    backup_id, _ = await _create_backup(client, api_settings)
    with caplog.at_level(logging.INFO, logger="app.api.settings_api"):
        response = await client.delete(f"/api/backups/{backup_id}", headers=auth_headers)
    assert response.status_code == 200
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "备份删除 成功" in messages
    assert f"id={backup_id}" in messages
    assert "admin=admin" in messages
    assert "file=deleted" in messages


@pytest.mark.parametrize("method", ["delete"])
async def test_delete_requires_auth(client, method):
    response = await getattr(client, method)("/api/backups/1")
    assert response.status_code == 401
