"""M5 备份/恢复/连通性校验测试（验收标准 12、13）。"""

from __future__ import annotations

import asyncio
import io
import tarfile
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest

from app.core.crypto import CredentialCipher
from app.core.timeutil import align_to_interval
from app.services.maintenance import auto_backup as _auto_backup
from app.services import backup as backup_service
from app.services.backup import (
    CONFIG_TABLES,
    DATA_TABLES,
    DETAIL_TABLES,
    build_backup,
    prune_backups,
    read_manifest,
    restore_backup,
    verify_instances,
)


async def _seed_instance(
    pool: asyncpg.Pool,
    cipher: CredentialCipher,
    name: str = "backup-pg",
    password: str = "postgres",
    host: str = "127.0.0.1",
    port: int = 55432,
) -> int:
    return int(
        await pool.fetchval(
            """
            INSERT INTO instances (name, db_type, host, port, database_name, username, password_enc)
            VALUES ($1, 'postgresql', $2, $3, 'dbops_test', 'postgres', $4)
            RETURNING id
            """,
            name,
            host,
            port,
            cipher.encrypt(password),
        )
    )


async def _seed_detail(pool: asyncpg.Pool, instance_id: int) -> None:
    ts = align_to_interval(datetime.now(timezone.utc), 5) - timedelta(seconds=30)
    await pool.execute(
        "INSERT INTO session_snapshots (ts, instance_id, session_id, db_user, status) "
        "VALUES ($1, $2, 'S1', 'app', 'active')",
        ts,
        instance_id,
    )
    await pool.execute(
        "INSERT INTO wait_events (ts, instance_id, session_id, event_name, wait_class, wait_ms) "
        "VALUES ($1, $2, 'S1', 'ClientRead', 'NETWORK', 10)",
        ts,
        instance_id,
    )
    await pool.execute(
        "INSERT INTO metrics (ts, instance_id, metric_name, value) VALUES ($1, $2, 'qps', 12.5)",
        ts,
        instance_id,
    )
    await pool.execute(
        "INSERT INTO sql_text (hash, text) VALUES (1, 'SELECT 1') ON CONFLICT DO NOTHING"
    )


async def test_build_backup_default_excludes_detail(pool, settings):
    cipher = CredentialCipher(settings.master_key_file)
    instance_id = await _seed_instance(pool, cipher)
    await _seed_detail(pool, instance_id)

    result = await build_backup(pool, settings.backup_path, include_detail=False)
    assert result["size_bytes"] > 0
    manifest = read_manifest(settings.backup_path / result["filename"])
    assert manifest["includes_detail"] is False
    assert set(manifest["tables"]) == set(CONFIG_TABLES + DATA_TABLES)
    assert manifest["tables"]["instances"] == 1

    with tarfile.open(settings.backup_path / result["filename"], "r:gz") as tar:
        names = set(tar.getnames())
    assert "manifest.json" in names
    assert "instances.json" in names
    for table in DETAIL_TABLES:
        assert f"{table}.json" not in names


async def test_build_backup_includes_detail_when_requested(pool, settings):
    cipher = CredentialCipher(settings.master_key_file)
    instance_id = await _seed_instance(pool, cipher)
    await _seed_detail(pool, instance_id)

    result = await build_backup(pool, settings.backup_path, include_detail=True)
    manifest = read_manifest(settings.backup_path / result["filename"])
    assert manifest["includes_detail"] is True
    assert set(manifest["tables"]) == set(CONFIG_TABLES + DATA_TABLES + DETAIL_TABLES)
    assert manifest["tables"]["session_snapshots"] == 1
    assert manifest["tables"]["wait_events"] == 1
    assert manifest["tables"]["metrics"] == 1


async def test_prune_backups_keeps_newest(pool, settings):
    cipher = CredentialCipher(settings.master_key_file)
    await _seed_instance(pool, cipher)
    for index in range(3):
        await build_backup(
            pool, settings.backup_path, include_detail=False,
            filename=f"dbops-backup-2026010{index + 1}-000000.tar.gz",
        )
        await asyncio.sleep(0.02)  # 保证 mtime 递增
    removed = prune_backups(settings.backup_path, keep=2)
    assert removed == ["dbops-backup-20260101-000000.tar.gz"]
    remaining = sorted(p.name for p in settings.backup_path.glob("dbops-backup-*.tar.gz"))
    assert remaining == ["dbops-backup-20260102-000000.tar.gz", "dbops-backup-20260103-000000.tar.gz"]


async def test_restore_merge_brings_back_deleted_instance(pool, settings):
    cipher = CredentialCipher(settings.master_key_file)
    instance_id = await _seed_instance(pool, cipher, name="merge-target")
    await _seed_detail(pool, instance_id)
    result = await build_backup(pool, settings.backup_path, include_detail=True)

    await pool.execute("DELETE FROM instances WHERE id = $1", instance_id)
    assert await pool.fetchval("SELECT count(*) FROM instances") == 0

    restored = await restore_backup(pool, settings.backup_path / result["filename"])
    assert restored["inserted"]["instances"] == 1
    assert restored["inserted"]["session_snapshots"] == 1
    row = await pool.fetchrow("SELECT * FROM instances WHERE name = 'merge-target'")
    assert row is not None
    assert cipher.decrypt(row["password_enc"]) == "postgres"


async def test_restore_overwrite_removes_extra_config(pool, settings):
    cipher = CredentialCipher(settings.master_key_file)
    await _seed_instance(pool, cipher, name="kept")
    result = await build_backup(pool, settings.backup_path, include_detail=False)

    await _seed_instance(pool, cipher, name="extra")
    restored = await restore_backup(pool, settings.backup_path / result["filename"], overwrite=True)
    assert restored["inserted"]["instances"] == 1
    names = [r["name"] for r in await pool.fetch("SELECT name FROM instances ORDER BY id")]
    assert names == ["kept"]


async def test_restore_rejects_invalid_archive(pool, settings, tmp_path):
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        data = b"not a backup"
        info = tarfile.TarInfo("readme.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    with pytest.raises(KeyError):
        await restore_backup(pool, bad)

    garbage = tmp_path / "garbage.tar.gz"
    garbage.write_bytes(b"totally not a tarball")
    with pytest.raises(Exception):
        read_manifest(garbage)


async def test_verify_instances_reports_success_and_decrypt_failure(pool, settings, tmp_path):
    cipher = CredentialCipher(settings.master_key_file)
    await _seed_instance(pool, cipher, name="verify-ok")
    other_cipher = CredentialCipher(tmp_path / "other" / "master.key")
    await pool.execute(
        "INSERT INTO instances (name, db_type, host, port, database_name, username, password_enc) "
        "VALUES ('verify-bad-key', 'postgresql', '127.0.0.1', 55432, 'dbops_test', 'postgres', $1)",
        other_cipher.encrypt("postgres"),
    )

    results = await verify_instances(pool, cipher, timeout_s=3.0)
    by_name = {item["name"]: item for item in results}
    assert by_name["verify-ok"]["ok"] is True
    assert by_name["verify-bad-key"]["ok"] is False
    assert "密钥" in by_name["verify-bad-key"]["message"]


async def test_verify_instances_marks_unreachable(pool, settings):
    cipher = CredentialCipher(settings.master_key_file)
    await _seed_instance(pool, cipher, name="unreachable", host="127.0.0.1", port=1)
    results = await verify_instances(pool, cipher, timeout_s=0.5)
    assert results[0]["ok"] is False
    assert results[0]["message"]


# --------------------------------------------------------------------------- #
# API 层：备份列表 / 下载 / 恢复上传 / 自动备份
# --------------------------------------------------------------------------- #


async def _api_instance(client, auth_headers, name="api-backup-pg"):
    response = await client.post(
        "/api/instances",
        json={
            "name": name, "db_type": "postgresql", "host": "127.0.0.1", "port": 55432,
            "database_name": "dbops_test", "username": "postgres", "password": "postgres",
        },
        headers=auth_headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def test_backup_api_full_flow(client, auth_headers):
    instance_id = await _api_instance(client, auth_headers)
    created = await client.post("/api/backups", headers=auth_headers)
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["filename"].endswith(".tar.gz")
    assert body["manifest"]["tables"]["instances"] == 1
    backup_id = body["id"]

    listed = await client.get("/api/backups", headers=auth_headers)
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert len(items) == 1
    assert items[0]["kind"] == "manual"

    download = await client.get(f"/api/backups/{backup_id}/download", headers=auth_headers)
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/gzip"
    archive_bytes = download.content
    assert len(archive_bytes) > 0

    deleted = await client.delete(f"/api/instances/{instance_id}", headers=auth_headers)
    assert deleted.status_code == 204

    restore = await client.post(
        "/api/backups/restore",
        files={"file": ("upload.tar.gz", archive_bytes, "application/gzip")},
        headers=auth_headers,
    )
    assert restore.status_code == 200, restore.text
    restored = restore.json()
    assert restored["inserted"]["instances"] == 1
    assert restored["verified_ok"] == 1
    assert restored["verified_failed"] == 0

    instances = await client.get("/api/instances", headers=auth_headers)
    assert instances.json()[0]["name"] == "api-backup-pg"


async def test_backup_api_rejects_bad_upload(client, auth_headers):
    wrong_ext = await client.post(
        "/api/backups/restore",
        files={"file": ("backup.zip", b"data", "application/zip")},
        headers=auth_headers,
    )
    assert wrong_ext.status_code == 400

    bad_archive = io.BytesIO()
    with tarfile.open(fileobj=bad_archive, mode="w:gz") as tar:
        data = b"hello"
        info = tarfile.TarInfo("only.txt")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    invalid = await client.post(
        "/api/backups/restore",
        files={"file": ("invalid.tar.gz", bad_archive.getvalue(), "application/gzip")},
        headers=auth_headers,
    )
    assert invalid.status_code == 400
    assert "无效" in invalid.json()["detail"]


async def test_auto_backup_runs_once_per_day(client, auth_headers):
    await _api_instance(client, auth_headers)
    await _auto_backup(client.app.state)
    await _auto_backup(client.app.state)  # 当天重复调用不应重复生成

    listed = await client.get("/api/backups", headers=auth_headers)
    items = listed.json()["items"]
    assert len(items) == 1
    assert items[0]["kind"] == "auto"


# --------------------------------------------------------------------------- #
# T5：流式备份与完整性
# --------------------------------------------------------------------------- #


class _FakeTransaction:
    async def __aenter__(self) -> "_FakeTransaction":
        return self

    async def __aexit__(self, *exc) -> bool:
        return False


class _BatchCursor:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = list(rows)
        self.batch_sizes: list[int] = []

    async def fetch(self, size: int) -> list[dict]:
        batch, self.rows = self.rows[:size], self.rows[size:]
        self.batch_sizes.append(len(batch))
        return batch


class _BatchConn:
    def __init__(self, rows: list[dict]) -> None:
        self.cursor_obj = _BatchCursor(rows)

    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction()

    async def cursor(self, sql: str) -> _BatchCursor:  # noqa: ARG002
        return self.cursor_obj


async def test_backup_writes_in_batches() -> None:
    """单表按批读取，内存中同时保留的行数不超过 BATCH_ROWS。"""
    conn = _BatchConn([{"id": index} for index in range(11)])
    batches = [
        batch
        async for batch in backup_service.iter_table_batches(conn, "demo", batch_rows=3)
    ]
    assert sum(len(batch) for batch in batches) == 11
    assert max(len(batch) for batch in batches) <= 3
    assert max(conn.cursor_obj.batch_sizes) <= 3


async def test_backup_manifest_counts_match(pool, settings):
    """manifest 行数必须与表实际行数一致。"""
    cipher = CredentialCipher(settings.master_key_file)
    instance_id = await _seed_instance(pool, cipher)
    await _seed_detail(pool, instance_id)

    result = await build_backup(pool, settings.backup_path, include_detail=True)
    manifest = result["manifest"]
    for table in ("instances", "session_snapshots", "wait_events", "metrics", "sql_text"):
        actual = await pool.fetchval(f"SELECT count(*) FROM {table}")
        assert manifest["tables"][table] == actual, f"{table} 行数不一致"


class _HangingCursor:
    async def fetch(self, size: int) -> list[dict]:  # noqa: ARG002
        await asyncio.Event().wait()
        return []


class _HangingConn:
    def transaction(self) -> _FakeTransaction:
        return _FakeTransaction()

    async def cursor(self, sql: str) -> _HangingCursor:  # noqa: ARG002
        return _HangingCursor()


class _HangingPool:
    def __init__(self) -> None:
        self.conn = _HangingConn()

    async def acquire(self) -> _HangingConn:
        return self.conn

    async def release(self, conn: _HangingConn) -> None:  # noqa: ARG002
        return None


async def test_backup_cancel_leaves_no_partial_archive(tmp_path):
    """任务被取消后不得留下 .tar.gz 或 .part 半成品。"""
    task = asyncio.create_task(build_backup(_HangingPool(), tmp_path, filename="cancel.tar.gz"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(tmp_path.iterdir()) == []


async def test_backup_restore_roundtrip(pool, settings):
    """备份 → 清空明细 → 恢复后关键表行数一致。"""
    cipher = CredentialCipher(settings.master_key_file)
    instance_id = await _seed_instance(pool, cipher)
    await _seed_detail(pool, instance_id)
    before = {
        table: await pool.fetchval(f"SELECT count(*) FROM {table}")
        for table in ("instances", "session_snapshots", "wait_events", "metrics")
    }

    result = await build_backup(pool, settings.backup_path, include_detail=True)
    await pool.execute("DELETE FROM session_snapshots")
    await pool.execute("DELETE FROM wait_events")
    await pool.execute("DELETE FROM metrics")
    await pool.execute("DELETE FROM instances")

    await restore_backup(pool, settings.backup_path / result["filename"])
    after = {
        table: await pool.fetchval(f"SELECT count(*) FROM {table}")
        for table in before
    }
    assert after == before
