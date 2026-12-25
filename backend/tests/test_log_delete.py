"""1.4 P5：删除采集记录（联动删除该批次入库的结构化日志）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import LogFetchResult

pytestmark = pytest.mark.asyncio

INSTANCE_PAYLOAD = {
    "name": "log-delete",
    "db_type": "postgresql",
    "host": "127.0.0.1",
    "port": 5432,
    "database_name": "postgres",
    "username": "reader",
    "password": "secret",
}


class FakeCollector:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines

    async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
        return LogFetchResult.success(self._lines)


def _lines(count: int, tag: str) -> list[str]:
    """生成 count 行内容互不相同、时间在保留期内的日志行。"""
    base = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
    return [
        f"{(base + timedelta(milliseconds=index)).isoformat()} ERROR ORA-00600 {tag}{index}行"
        for index in range(count)
    ]


async def _create_instance(client, auth_headers, name: str = "log-delete") -> int:
    created = await client.post(
        "/api/instances", json=dict(INSTANCE_PAYLOAD, name=name), headers=auth_headers
    )
    assert created.status_code == 201, created.text
    return int(created.json()["id"])


async def _collect(client, auth_headers, monkeypatch, instance_id: int, lines: list[str]) -> dict:
    monkeypatch.setattr(
        "app.api.logs.build_collector", lambda *args, **kwargs: FakeCollector(lines)
    )
    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_delete_collect_removes_its_entries(client, auth_headers, monkeypatch):
    """删第 1 次采集：只删该批次的日志行，第 2 次采集的行保留。"""
    pool = client.app.state.storage.pool
    instance_id = await _create_instance(client, auth_headers)
    first = await _collect(client, auth_headers, monkeypatch, instance_id, _lines(3, "第一批"))
    second = await _collect(client, auth_headers, monkeypatch, instance_id, _lines(2, "第二批"))
    assert int(await pool.fetchval("SELECT count(*) FROM log_entries")) == 5

    response = await client.delete(
        f"/api/instances/{instance_id}/logs/{first['id']}", headers=auth_headers
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == first["id"]
    assert body["deleted_entries"] == 3
    assert body["had_entries"] is True

    assert int(await pool.fetchval("SELECT count(*) FROM log_entries")) == 2
    remaining_collect_ids = {
        int(row["log_collect_id"])
        for row in await pool.fetch("SELECT log_collect_id FROM log_entries")
    }
    assert remaining_collect_ids == {second["id"]}
    listed = await client.get(f"/api/instances/{instance_id}/logs", headers=auth_headers)
    assert [row["id"] for row in listed.json()] == [second["id"]]


async def test_delete_collect_returns_deleted_count(client, auth_headers, monkeypatch):
    """返回的 deleted_entries 与实际删除行数一致。"""
    pool = client.app.state.storage.pool
    instance_id = await _create_instance(client, auth_headers)
    record = await _collect(client, auth_headers, monkeypatch, instance_id, _lines(5, "批次"))

    response = await client.delete(
        f"/api/instances/{instance_id}/logs/{record['id']}", headers=auth_headers
    )

    assert response.status_code == 200, response.text
    assert response.json()["deleted_entries"] == 5
    assert int(await pool.fetchval("SELECT count(*) FROM log_entries")) == 0


async def test_delete_legacy_collect_without_entries(client, auth_headers):
    """1.4 之前的老记录（日志行无批次归属）可删，并返回 had_entries=false。"""
    pool = client.app.state.storage.pool
    instance_id = await _create_instance(client, auth_headers)
    legacy_id = int(
        await pool.fetchval(
            "INSERT INTO log_collects (instance_id, status, lines, content) "
            "VALUES ($1, 'done', 1, 'old') RETURNING id",
            instance_id,
        )
    )
    await pool.execute(
        "INSERT INTO log_entries (instance_id, ts, level, source, message, raw, fingerprint) "
        "VALUES ($1, $2, 'ERROR', 'error', 'history', 'history', 'fp-history')",
        instance_id,
        datetime.now(timezone.utc),
    )

    response = await client.delete(
        f"/api/instances/{instance_id}/logs/{legacy_id}", headers=auth_headers
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["deleted_entries"] == 0
    assert body["had_entries"] is False
    # 无归属的历史日志不受影响
    assert int(await pool.fetchval("SELECT count(*) FROM log_entries")) == 1


async def test_delete_collect_not_found(client, auth_headers, monkeypatch):
    """不存在或不属于该实例的记录返回 404；重复删除第二次 404。"""
    instance_id = await _create_instance(client, auth_headers)
    other_id = await _create_instance(client, auth_headers, name="log-delete-other")
    record = await _collect(client, auth_headers, monkeypatch, instance_id, _lines(2, "批次"))

    missing = await client.delete(
        f"/api/instances/{instance_id}/logs/99999", headers=auth_headers
    )
    assert missing.status_code == 404

    wrong_instance = await client.delete(
        f"/api/instances/{other_id}/logs/{record['id']}", headers=auth_headers
    )
    assert wrong_instance.status_code == 404

    assert (
        await client.delete(
            f"/api/instances/{instance_id}/logs/{record['id']}", headers=auth_headers
        )
    ).status_code == 200
    assert (
        await client.delete(
            f"/api/instances/{instance_id}/logs/{record['id']}", headers=auth_headers
        )
    ).status_code == 404


async def test_delete_collect_requires_admin(client, auth_headers, monkeypatch):
    """只读用户不可删除采集记录。"""
    instance_id = await _create_instance(client, auth_headers)
    record = await _collect(client, auth_headers, monkeypatch, instance_id, _lines(2, "批次"))
    await client.post(
        "/api/users",
        json={"username": "viewer9", "password": "viewer123", "role": "viewer"},
        headers=auth_headers,
    )
    login = await client.post(
        "/api/auth/login", json={"username": "viewer9", "password": "viewer123"}
    )
    viewer_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    response = await client.delete(
        f"/api/instances/{instance_id}/logs/{record['id']}", headers=viewer_headers
    )

    assert response.status_code == 403
    assert int(await client.app.state.storage.pool.fetchval(
        "SELECT count(*) FROM log_collects"
    )) == 1


async def test_delete_collect_keeps_offset(client, auth_headers, monkeypatch):
    """删除记录不影响增量位点（下次采集继续增量）。"""
    pool = client.app.state.storage.pool
    instance_id = await _create_instance(client, auth_headers)
    record = await _collect(client, auth_headers, monkeypatch, instance_id, _lines(2, "批次"))
    before = await pool.fetchrow(
        "SELECT last_ts, last_offset, last_fingerprint FROM log_collect_state "
        "WHERE instance_id = $1",
        instance_id,
    )

    await client.delete(
        f"/api/instances/{instance_id}/logs/{record['id']}", headers=auth_headers
    )

    after = await pool.fetchrow(
        "SELECT last_ts, last_offset, last_fingerprint FROM log_collect_state "
        "WHERE instance_id = $1",
        instance_id,
    )
    assert after["last_ts"] == before["last_ts"]
    assert after["last_offset"] == before["last_offset"]
    assert after["last_fingerprint"] == before["last_fingerprint"]
