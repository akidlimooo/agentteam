"""日志采集：解析、错误分类、API 与保留策略测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import InstanceConn, LogFetchResult, classify_log_error
from app.collectors.mysql import MySQLCollector
from app.collectors.oracle import OracleCollector
from app.collectors.postgresql import PostgreSQLCollector
from app.collectors.sqlserver import SQLServerCollector
from app.services import retention

CONN = InstanceConn(
    host="127.0.0.1", port=5432, database="db", username="reader", password="secret"
)

INSTANCE_PAYLOAD = {
    "name": "log-probe",
    "db_type": "postgresql",
    "host": "127.0.0.1",
    "port": 5432,
    "database_name": "postgres",
    "username": "reader",
    "password": "secret",
    "environment": "test",
}


class FakeCollector:
    def __init__(self, result: LogFetchResult) -> None:
        self._result = result
        self.closed = False

    async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
        return self._result

    async def close(self) -> None:
        self.closed = True


# ---- 纯解析 / 错误分类 ----
def test_pg_parse_log_lines_keeps_tail_and_drops_blank():
    content = "l1\n\nl2\nl3\n"
    assert PostgreSQLCollector.parse_log_lines(content, 2) == ["l2", "l3"]


def test_mysql_format_row():
    line = MySQLCollector.format_log_row(
        {
            "logged": "2026-11-17 10:00:00",
            "PRIORITY": "ERROR",
            "ERROR_CODE": "MY-000113",
            "SUBSYSTEM": "InnoDB",
            "DATA": "deadlock detected",
        }
    )
    assert "[ERROR]" in line and "MY-000113" in line and "deadlock detected" in line


def test_sqlserver_format_row():
    line = SQLServerCollector.format_log_row(
        {"logdate": "2026-11-17 10:00:00", "processinfo": "spid51", "text": "login failed"}
    )
    assert "spid51" in line and "login failed" in line


async def test_oracle_log_lines_are_chronological(monkeypatch):
    collector = OracleCollector(CONN, timeout_s=5.0)

    async def fake_fetch(sql: str):
        assert "v$diag_alert_ext" in sql
        assert "ROWNUM <= 2" in sql
        return [
            {"log_ts": "t2", "level": 1, "text": "ORA-00600"},
            {"log_ts": "t1", "level": 1, "text": "ORA-01555"},
        ]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    lines = await collector._fetch_error_log_lines(2)
    assert lines[0].startswith("t1") and lines[1].startswith("t2")


async def test_mysql_log_lines_are_chronological(monkeypatch):
    collector = MySQLCollector(CONN, timeout_s=5.0)

    async def fake_fetch(sql: str, params=None):
        assert "performance_schema.error_log" in sql
        return [
            {"logged": "b", "PRIORITY": "ERROR", "ERROR_CODE": "1", "SUBSYSTEM": "s", "DATA": "x"},
            {"logged": "a", "PRIORITY": "WARNING", "ERROR_CODE": "2", "SUBSYSTEM": "s", "DATA": "y"},
        ]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    lines = await collector._fetch_error_log_lines(10)
    assert lines[0].startswith("a")


async def test_sqlserver_log_lines_tail(monkeypatch):
    collector = SQLServerCollector(CONN, timeout_s=5.0)

    async def fake_fetch(sql: str):
        assert "sp_readerrorlog" in sql
        return [
            {"logdate": "t1", "processinfo": "p", "text": "one"},
            {"logdate": "t2", "processinfo": "p", "text": "two"},
        ]

    monkeypatch.setattr(collector, "_fetch", fake_fetch)
    lines = await collector._fetch_error_log_lines(1)
    assert len(lines) == 1 and "two" in lines[0]


@pytest.mark.parametrize(
    ("db_type", "message", "expected_kind"),
    [
        ("postgresql", "permission denied for function pg_read_file", "permission"),
        ("postgresql", "must be superuser or have privileges of pg_read_server_files", "permission"),
        ("oracle", "ORA-00942: table or view does not exist", "permission"),
        ("mysql", "SELECT command denied to user 'reader'@'%' for table 'error_log'", "permission"),
        ("sqlserver", "The SELECT permission was denied on the object 'errorlog'", "permission"),
        ("mysql", "Table 'performance_schema.error_log' doesn't exist", "version_unsupported"),
    ],
)
def test_classify_log_error(db_type: str, message: str, expected_kind: str):
    kind, text = classify_log_error(db_type, RuntimeError(message))
    assert kind == expected_kind
    assert text


async def test_pg_missing_logging_collector_is_actionable(monkeypatch):
    collector = PostgreSQLCollector(CONN, timeout_s=5.0)

    async def fake_fetch(sql: str, *args):
        return [{"path": None}]

    monkeypatch.setattr(collector, "_fetch_with_args", fake_fetch)
    result = await collector.fetch_error_logs(10)
    assert result.ok is False
    assert result.error_kind == "unsupported"
    assert "logging_collector" in result.message


async def test_fetch_error_logs_returns_structured_failure(monkeypatch):
    collector = PostgreSQLCollector(CONN, timeout_s=5.0)

    async def boom(max_lines: int):
        raise RuntimeError("permission denied for function pg_read_file")

    monkeypatch.setattr(collector, "_fetch_error_log_lines", boom)
    result = await collector.fetch_error_logs(10)
    assert result.ok is False
    assert result.error_kind == "permission"
    assert "pg_read_server_files" in result.message


# ---- API ----
async def _create_instance(client, auth_headers) -> int:
    created = await client.post("/api/instances", json=INSTANCE_PAYLOAD, headers=auth_headers)
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def test_collect_logs_success_and_view(client, auth_headers, monkeypatch):
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(
            LogFetchResult.success(["ERROR: relation does not exist", "WARNING: slow query"])
        ),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect?max_lines=100", headers=auth_headers
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "done"
    assert body["lines"] == 2
    assert body["instance_name"] == "log-probe"
    assert body["db_type"] == "postgresql"
    collect_id = body["id"]

    listed = await client.get(f"/api/instances/{instance_id}/logs", headers=auth_headers)
    assert listed.status_code == 200
    assert len(listed.json()) == 1
    assert "content" not in listed.json()[0]

    detail = await client.get(f"/api/logs/{collect_id}", headers=auth_headers)
    assert detail.status_code == 200
    assert "relation does not exist" in detail.json()["content"]


async def test_collect_logs_failure_recorded_with_hint(client, auth_headers, monkeypatch):
    instance_id = await _create_instance(client, auth_headers)
    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(
            LogFetchResult.failure("permission", "权限不足：需授予 pg_read_server_files 角色")
        ),
    )

    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert body["error_kind"] == "permission"
    assert "pg_read_server_files" in body["error_message"]

    detail = await client.get(f"/api/logs/{body['id']}", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["status"] == "failed"


async def test_collect_logs_requires_admin(client, auth_headers, monkeypatch):
    instance_id = await _create_instance(client, auth_headers)
    await client.post(
        "/api/users",
        json={"username": "viewer1", "password": "viewer123", "role": "viewer"},
        headers=auth_headers,
    )
    login = await client.post(
        "/api/auth/login", json={"username": "viewer1", "password": "viewer123"}
    )
    viewer_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    blocked = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=viewer_headers
    )
    assert blocked.status_code == 403

    monkeypatch.setattr(
        "app.api.logs.build_collector",
        lambda *args, **kwargs: FakeCollector(LogFetchResult.success(["x"])),
    )
    collect_id = (
        await client.post(f"/api/instances/{instance_id}/logs/collect", headers=auth_headers)
    ).json()["id"]

    assert (
        await client.get(f"/api/instances/{instance_id}/logs", headers=viewer_headers)
    ).status_code == 200
    assert (await client.get(f"/api/logs/{collect_id}", headers=viewer_headers)).status_code == 200


async def test_collect_logs_instance_not_found(client, auth_headers):
    response = await client.post("/api/instances/99999/logs/collect", headers=auth_headers)
    assert response.status_code == 404


async def test_collect_logs_disabled_instance(client, auth_headers):
    instance_id = await _create_instance(client, auth_headers)
    await client.put(
        f"/api/instances/{instance_id}/enabled", json={"enabled": False}, headers=auth_headers
    )
    response = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=auth_headers
    )
    assert response.status_code == 400


async def test_get_log_detail_not_found(client, auth_headers):
    assert (await client.get("/api/logs/99999", headers=auth_headers)).status_code == 404


async def test_purge_logs_removes_expired(pool):
    instance = await pool.fetchrow(
        """
        INSERT INTO instances (name, db_type, host, port, database_name, username,
                               password_enc, environment, enabled)
        VALUES ('keep-me', 'postgresql', '127.0.0.1', 5432, 'postgres', 'u', 'x', 'test', TRUE)
        RETURNING id
        """
    )
    instance_id = int(instance["id"])
    old = datetime.now(timezone.utc) - timedelta(days=30)
    await pool.execute(
        "INSERT INTO log_collects (instance_id, status, lines, content, created_at) "
        "VALUES ($1, 'done', 1, 'old', $2)",
        instance_id,
        old,
    )
    await pool.execute(
        "INSERT INTO log_collects (instance_id, status, lines, content) "
        "VALUES ($1, 'done', 1, 'new')",
        instance_id,
    )

    deleted = await retention.purge_logs(pool, 7)
    assert deleted == 1
    remaining = await pool.fetchval("SELECT count(*) FROM log_collects")
    assert int(remaining) == 1
