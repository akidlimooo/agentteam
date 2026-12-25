"""N4 AI 日志分析测试：输入组装、脱敏保留错误码、报告落库与证据行号。"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from app.services import ai_service
from app.services.ai_provider import ProviderError
from app.services.masking import mask_log_payload

SAMPLE_LOG = "\n".join(
    [
        "2026-11-17 10:00:00 CST [1234] LOG: database system is ready",
        "2026-11-17 10:00:05 CST [1235] FATAL: password authentication failed for user 'app'",
        "2026-11-17 10:00:09 CST [1236] ERROR: deadlock detected, process 1236 waits for lock",
        "2026-11-17 10:00:12 CST [1237] LOG: checkpoint complete",
    ]
)


async def _seed_instance(client, auth_headers, name: str = "log-ai") -> int:
    created = await client.post(
        "/api/instances",
        json={
            "name": name,
            "db_type": "postgresql",
            "host": "127.0.0.1",
            "port": 55432,
            "database_name": "dbops_test",
            "username": "postgres",
            "password": "postgres",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def _seed_collect(
    pool, instance_id: int, content: str = SAMPLE_LOG, status: str = "done"
) -> int:
    lines = len(content.splitlines())
    return int(
        await pool.fetchval(
            """
            INSERT INTO log_collects (instance_id, status, lines, content, error_kind, error_message)
            VALUES ($1, $2, $3, $4, $5, $6) RETURNING id
            """,
            instance_id,
            status,
            lines,
            content if status == "done" else "",
            None if status == "done" else "permission",
            None if status == "done" else "缺少 pg_read_server_files 权限",
        )
    )


async def _configure_ai(client, auth_headers):
    response = await client.put(
        "/api/settings",
        json={
            "ai_provider": "cloud",
            "ai_base_url": "https://stub.example.com/v1",
            "ai_model": "stub-model",
            "ai_api_key": "sk-stub",
        },
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text


class LogStubProvider:
    name = "cloud"

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.messages: list[dict[str, str]] = []

    async def chat(self, messages: list[dict[str, str]]) -> str:
        self.messages = messages
        if self.error:
            raise self.error
        payload = json.loads(messages[-1]["content"].split("）：", 1)[1])
        target = next(
            line for line in payload["log"]["content_lines"] if "FATAL" in line["text"]
        )
        return json.dumps(
            {
                "conclusion": "认证失败导致连接被拒绝",
                "severity": "high",
                "evidence": [
                    {
                        "line_no": target["no"],
                        "detail": "密码认证失败",
                        "log_type": "error",
                    }
                ],
                "suggestions": ["核对数据库账号密码", "确认 pg_hba.conf 认证方式"],
            },
            ensure_ascii=False,
        )

    async def test(self) -> str:
        return "pong"


async def _wait_report(client, auth_headers, report_id: int, timeout: float = 20.0) -> dict:
    tasks = list(getattr(client.app.state, "ai_tasks", set()))
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = await client.get(f"/api/ai/reports/{report_id}", headers=auth_headers)
        assert response.status_code == 200, response.text
        body = response.json()
        if body["status"] in ("done", "failed"):
            return body
        await asyncio.sleep(0.05)
    raise AssertionError("日志分析报告未在超时时间内完成")


# --------------------------------------------------------------------------- #
# 1. 输入组装与脱敏
# --------------------------------------------------------------------------- #


async def test_assemble_log_payload_keeps_original_line_numbers(pool):
    instance_id = await pool.fetchval(
        """
        INSERT INTO instances (name, db_type, host, port, database_name, username, password_enc)
        VALUES ('assemble-log', 'postgresql', '127.0.0.1', 55432, 'dbops_test', 'postgres', 'x')
        RETURNING id
        """
    )
    content = "\n".join(f"line-{index:04d} " + "x" * 50 for index in range(1, 401))
    collect_id = await _seed_collect(pool, instance_id, content=content)

    payload = await ai_service.assemble_log_payload(pool, collect_id, max_chars=3000)
    lines = payload["log"]["content_lines"]
    assert payload["log"]["total_lines"] == 400
    assert 1 < len(lines) < 400, "超出预算时应只取部分日志"
    # 行号必须是原始行号，且连续覆盖日志尾部
    assert lines[-1]["no"] == 400
    assert [item["no"] for item in lines] == list(range(lines[0]["no"], 401))
    assert lines[-1]["text"].startswith("line-0400")


async def test_assemble_log_payload_missing_collect_raises(pool):
    with pytest.raises(KeyError):
        await ai_service.assemble_log_payload(pool, 999999)


def test_mask_log_payload_keeps_error_codes_and_line_numbers():
    payload = {
        "log": {
            "content_lines": [
                {"no": 7, "text": "ERROR 1205 (HY000): Lock wait timeout for user 'bob'"},
                {"no": 8, "text": "ORA-00942: table or view does not exist"},
                {"no": 9, "text": "login failed for user 'app' password='p@ss'"},
            ]
        }
    }
    masked = mask_log_payload(payload, 60000)
    dumped = json.dumps(masked, ensure_ascii=False)
    assert "1205" in dumped and "ORA-00942" in dumped
    assert "bob" not in dumped
    assert "p@ss" not in dumped
    assert [item["no"] for item in masked["log"]["content_lines"]] == [7, 8, 9]
    assert masked["log"]["truncated"] is False


def test_mask_log_payload_truncates_when_too_large():
    payload = {
        "log": {
            "content_lines": [
                {"no": index, "text": "ERROR " + "y" * 200} for index in range(1, 201)
            ]
        }
    }
    masked = mask_log_payload(payload, 2000)
    lines = masked["log"]["content_lines"]
    assert len(lines) < 200
    assert masked["log"]["truncated"] is True
    # 保留最新日志，行号仍为原始行号
    assert lines[-1]["no"] == 200


# --------------------------------------------------------------------------- #
# 2. 分析与报告
# --------------------------------------------------------------------------- #


async def test_log_analysis_end_to_end_with_evidence_line(client, auth_headers, monkeypatch):
    await _configure_ai(client, auth_headers)
    pool = client.app.state.storage.pool
    instance_id = await _seed_instance(client, auth_headers)
    collect_id = await _seed_collect(pool, instance_id)
    stub = LogStubProvider()
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)

    created = await client.post(f"/api/logs/{collect_id}/analyze", headers=auth_headers)
    assert created.status_code == 202, created.text
    body = created.json()
    assert body["kind"] == "log_analysis"
    assert body["log_collect_id"] == collect_id
    report_id = body["id"]

    report = await _wait_report(client, auth_headers, report_id)
    assert report["status"] == "done", report
    assert report["progress"] == 100
    assert report["kind"] == "log_analysis"
    assert report["log_collect_id"] == collect_id
    result = report["result"]
    assert result["conclusion"] == "认证失败导致连接被拒绝"
    assert result["severity"] == "high"
    assert result["log_collect_id"] == collect_id

    evidence = result["evidence"][0]
    original = SAMPLE_LOG.splitlines()
    assert 1 <= evidence["line_no"] <= len(original)
    assert "FATAL" in original[evidence["line_no"] - 1]

    sent = json.loads(stub.messages[-1]["content"].split("）：", 1)[1])
    assert sent["log"]["collect_id"] == collect_id
    assert sent["instance"]["name"] == "log-ai"
    assert sent["log"]["content_lines"][0]["no"] == 1


async def test_log_analysis_failure_is_recorded(client, auth_headers, monkeypatch):
    await _configure_ai(client, auth_headers)
    pool = client.app.state.storage.pool
    instance_id = await _seed_instance(client, auth_headers, name="log-ai-fail")
    collect_id = await _seed_collect(pool, instance_id)
    stub = LogStubProvider(error=ProviderError("本地模型请求失败（请确认 Ollama 已启动）"))
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)

    created = await client.post(f"/api/logs/{collect_id}/analyze", headers=auth_headers)
    assert created.status_code == 202
    body = await _wait_report(client, auth_headers, created.json()["id"])
    assert body["status"] == "failed"
    assert "Ollama" in body["error"]


async def test_log_analysis_requires_provider(client, auth_headers):
    pool = client.app.state.storage.pool
    instance_id = await _seed_instance(client, auth_headers, name="log-ai-none")
    collect_id = await _seed_collect(pool, instance_id)
    response = await client.post(f"/api/logs/{collect_id}/analyze", headers=auth_headers)
    assert response.status_code == 400
    assert "未启用" in response.json()["detail"]


async def test_log_analysis_validates_collect(client, auth_headers, monkeypatch):
    await _configure_ai(client, auth_headers)
    pool = client.app.state.storage.pool
    missing = await client.post("/api/logs/999999/analyze", headers=auth_headers)
    assert missing.status_code == 404

    instance_id = await _seed_instance(client, auth_headers, name="log-ai-bad")
    failed_collect = await _seed_collect(pool, instance_id, status="failed")
    response = await client.post(f"/api/logs/{failed_collect}/analyze", headers=auth_headers)
    assert response.status_code == 400
    assert "没有可分析" in response.json()["detail"]


async def test_viewer_can_analyze_logs(client, auth_headers, monkeypatch):
    await _configure_ai(client, auth_headers)
    pool = client.app.state.storage.pool
    instance_id = await _seed_instance(client, auth_headers, name="log-ai-viewer")
    collect_id = await _seed_collect(pool, instance_id)
    created_user = await client.post(
        "/api/users",
        json={"username": "log-viewer", "password": "viewer123", "role": "viewer"},
        headers=auth_headers,
    )
    assert created_user.status_code in (200, 201), created_user.text
    login = await client.post(
        "/api/auth/login", json={"username": "log-viewer", "password": "viewer123"}
    )
    assert login.status_code == 200, login.text
    viewer_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    stub = LogStubProvider()
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)
    created = await client.post(f"/api/logs/{collect_id}/analyze", headers=viewer_headers)
    assert created.status_code == 202, created.text
    report = await _wait_report(client, auth_headers, created.json()["id"])
    assert report["status"] == "done"

    # 只读用户仍不能触发采集
    collect = await client.post(
        f"/api/instances/{instance_id}/logs/collect", headers=viewer_headers
    )
    assert collect.status_code == 403


async def test_report_list_filters_by_kind(client, auth_headers):
    pool = client.app.state.storage.pool
    instance_id = await _seed_instance(client, auth_headers, name="kind-filter")
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    await pool.execute(
        """
        INSERT INTO ai_reports (instance_id, instance_name, start_ts, end_ts, status, progress, kind)
        VALUES ($1, 'kind-filter', $2, $2, 'done', 100, 'diagnosis')
        """,
        instance_id,
        now,
    )
    collect_id = await _seed_collect(pool, instance_id)
    log_report_id = await ai_service.create_log_report(pool, collect_id)

    all_reports = await client.get("/api/ai/reports", headers=auth_headers)
    assert all_reports.status_code == 200
    assert len(all_reports.json()) == 2

    only_logs = await client.get("/api/ai/reports?kind=log_analysis", headers=auth_headers)
    assert only_logs.status_code == 200
    items = only_logs.json()
    assert len(items) == 1
    assert items[0]["id"] == log_report_id
    assert items[0]["kind"] == "log_analysis"
    assert items[0]["log_collect_id"] == collect_id

    only_diagnosis = await client.get("/api/ai/reports?kind=diagnosis", headers=auth_headers)
    assert len(only_diagnosis.json()) == 1
    assert only_diagnosis.json()[0]["kind"] == "diagnosis"

    invalid = await client.get("/api/ai/reports?kind=other", headers=auth_headers)
    assert invalid.status_code == 422


async def test_log_analysis_report_persists_input_payload(pool, monkeypatch):
    instance_id = await pool.fetchval(
        """
        INSERT INTO instances (name, db_type, host, port, database_name, username, password_enc)
        VALUES ('log-direct', 'postgresql', '127.0.0.1', 55432, 'dbops_test', 'postgres', 'x')
        RETURNING id
        """
    )
    collect_id = await _seed_collect(pool, instance_id)
    stub = LogStubProvider()
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)
    settings_map: dict[str, Any] = {
        "ai_provider": "cloud",
        "ai_base_url": "https://stub.example.com/v1",
        "ai_api_key": "sk-stub",
        "ai_model": "stub-model",
        "ai_mask_sql": True,
        "ai_max_sql_chars": 3000,
        "ai_max_input_chars": 60000,
    }
    report_id = await ai_service.create_log_report(pool, collect_id)
    await ai_service.run_log_analysis(pool, settings_map, report_id, collect_id)
    row = await ai_service.fetch_report(pool, report_id)
    assert row is not None and row["status"] == "done", row
    assert row["kind"] == "log_analysis"
    assert row["result"]["input"]["log"]["content_lines"]


# --------------------------------------------------------------------------- #
# 3. 1.3：诊断关联日志（直接调用编排函数，校验 payload 与降级）
# --------------------------------------------------------------------------- #


class _DiagStubProvider:
    name = "cloud"

    def __init__(self) -> None:
        self.messages: list[dict[str, str]] = []

    async def chat(self, messages: list[dict[str, str]]) -> str:
        self.messages = messages
        return json.dumps(
            {"conclusion": "诊断完成", "severity": "low", "evidence": [], "suggestions": []},
            ensure_ascii=False,
        )


class _StubLogCollector:
    def __init__(self, lines: list[str] | None = None, failure=None) -> None:
        from app.collectors.base import LogFetchResult

        self.lines = lines or []
        self.failure = failure
        self._success = LogFetchResult

    async def fetch_error_logs(self, max_lines: int = 500):
        if self.failure is not None:
            return self.failure
        return self._success.success(self.lines)


async def _seed_diag(pool, name: str) -> tuple[int, Any, Any]:
    from datetime import datetime, timedelta, timezone

    instance_id = int(
        await pool.fetchval(
            "INSERT INTO instances (name, db_type, host, port, username, password_enc) "
            "VALUES ($1, 'oracle', '127.0.0.1', 1521, 'system', 'x') RETURNING id",
            name,
        )
    )
    start = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)
    return instance_id, start, start + timedelta(minutes=2)


def _diag_settings() -> dict[str, Any]:
    return {
        "ai_provider": "cloud",
        "ai_base_url": "https://stub.example.com/v1",
        "ai_api_key": "sk-stub",
        "ai_model": "stub-model",
        "ai_mask_sql": True,
        "ai_max_sql_chars": 3000,
        "ai_max_input_chars": 60000,
        "ai_include_logs": True,
    }


async def test_diagnosis_with_logs_payload_shape(pool, monkeypatch):
    """开启关联日志时 payload["logs"] 字段齐全，log_meta 记录行数与级别分布。"""
    from datetime import timedelta

    instance_id, start, end = await _seed_diag(pool, "diag-logs")
    stub = _DiagStubProvider()
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)
    inside = start + timedelta(seconds=30)
    collector = _StubLogCollector(
        [
            f"{inside.strftime('%Y-%m-%d %H:%M:%S')} +00:00 ORA-00600 internal error",
            f"{inside.strftime('%Y-%m-%d %H:%M:%S')} +00:00 ORA-01555 snapshot too old",
            f"{inside.strftime('%Y-%m-%d %H:%M:%S')} +00:00 LOG checkpoint complete",
        ]
    )

    report_id = await ai_service.create_report(pool, instance_id, start, end, include_logs=True)
    await ai_service.run_diagnosis(
        pool,
        None,
        _diag_settings(),
        report_id,
        instance_id,
        start,
        end,
        include_logs=True,
        collector_factory=lambda row: collector,
    )

    row = await ai_service.fetch_report(pool, report_id)
    assert row is not None and row["status"] == "done", row
    logs = row["result"]["input"]["logs"]
    for key in ("range", "total", "matched", "levels", "top_codes", "samples"):
        assert key in logs
    assert logs["matched"] == 3
    assert logs["levels"]["ERROR"] == 2
    meta = row["log_meta"]
    assert meta["enabled"] is True
    assert meta["lines"] == 3
    assert meta["levels"]["ERROR"] == 2
    assert "error" not in meta


async def test_diagnosis_continues_when_log_fetch_fails(pool, monkeypatch):
    """日志拉取失败不阻断诊断：报告仍生成，log_meta 记录失败原因。"""
    from app.collectors.base import LogFetchResult

    instance_id, start, end = await _seed_diag(pool, "diag-logs-fail")
    stub = _DiagStubProvider()
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)
    collector = _StubLogCollector(
        failure=LogFetchResult.failure("auth", "认证失败：用户名或密码错误")
    )

    report_id = await ai_service.create_report(pool, instance_id, start, end, include_logs=True)
    await ai_service.run_diagnosis(
        pool,
        None,
        _diag_settings(),
        report_id,
        instance_id,
        start,
        end,
        include_logs=True,
        collector_factory=lambda row: collector,
    )

    row = await ai_service.fetch_report(pool, report_id)
    assert row is not None and row["status"] == "done", row
    assert row["result"]["input"]["logs"]["error"]
    assert "认证失败" in row["log_meta"]["error"]
    assert row["result"]["conclusion"]
