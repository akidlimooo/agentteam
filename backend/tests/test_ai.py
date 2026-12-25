"""M4 AI 诊断测试：脱敏、模型适配、报告生命周期、证据回跳与体积控制（验收标准 9、10）。"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from app.collectors.base import CollectionResult, MetricSample, SessionSnapshot, WaitSample, stable_sql_hash
from app.core.timeutil import align_to_interval, iso
from app.services import ai_service
from app.services import ai_provider
from app.services.ai_provider import (
    OllamaProvider,
    OpenAICompatibleProvider,
    ProviderConfig,
    ProviderError,
    build_messages,
    build_provider,
    parse_report,
)
from app.services.masking import mask_payload, mask_sql, truncate_payload

SNAPSHOT_COLUMNS = (
    "ts", "instance_id", "session_id", "db_user", "client_addr", "status",
    "wait_event", "wait_class", "wait_resource", "wait_ms", "blocking_session_id",
    "sql_hash", "run_time_s",
)


def base_ts() -> datetime:
    return align_to_interval(datetime.now(timezone.utc), 5) - timedelta(seconds=30)


# --------------------------------------------------------------------------- #
# 1. SQL 脱敏
# --------------------------------------------------------------------------- #


def test_mask_sql_replaces_string_literal():
    masked = mask_sql("SELECT * FROM users WHERE name = 'alice'")
    assert masked == "SELECT * FROM users WHERE name = ?"


def test_mask_sql_replaces_number_literal():
    masked = mask_sql("SELECT * FROM orders WHERE amount > 1234.5 AND qty = 3")
    assert masked == "SELECT * FROM orders WHERE amount > ? AND qty = ?"


def test_mask_sql_masks_sensitive_columns():
    masked = mask_sql("SELECT password, token FROM account WHERE mobile = 13800138000")
    assert "password" not in masked.lower()
    assert "token" not in masked.lower()
    assert "?column?" in masked


def test_mask_sql_truncates_long_in_list():
    values = ", ".join(str(i) for i in range(80))
    raw = f"SELECT * FROM t WHERE id IN ({values}) AND flag = 1"
    masked = mask_sql(raw)
    assert "IN (...)" in masked
    assert len(masked) < len(raw)


def test_mask_sql_handles_none_and_max_chars():
    assert mask_sql(None) is None
    masked = mask_sql("SELECT " + "col, " * 200 + "1 FROM t", max_chars=60)
    assert masked.endswith("[已截断]")
    assert len(masked) <= 60 + len(" ...[已截断]")


def test_mask_payload_masks_nested_sql():
    payload = {
        "sessions": [{"sql_text": "SELECT * FROM u WHERE email = 'a@b.com'"}],
        "long_running": [{"sql_text": "UPDATE t SET id_card = '110101199001011234'"}],
    }
    masked = mask_payload(payload, 3000)
    assert "a@b.com" not in json.dumps(masked, ensure_ascii=False)
    assert "110101199001011234" not in json.dumps(masked, ensure_ascii=False)


def test_truncate_payload_shrinks_lists():
    payload = {"samples": [{"v": i} for i in range(200)], "meta": {"keep": True}}
    size_before = len(json.dumps(payload))
    truncated = truncate_payload(payload, 2000)
    assert len(json.dumps(truncated)) <= 2000
    assert len(json.dumps(truncated)) < size_before
    assert truncated["meta"] == {"keep": True}


# --------------------------------------------------------------------------- #
# 2. 模型适配（mock HTTP，不依赖真实网络）
# --------------------------------------------------------------------------- #


def _patch_http(monkeypatch, handler):
    class _FakeClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(
        ai_provider,
        "httpx",
        SimpleNamespace(AsyncClient=_FakeClient, HTTPError=httpx.HTTPError),
    )


async def test_openai_provider_parses_response_with_auth_header(monkeypatch):
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "诊断结论"}}]})

    _patch_http(monkeypatch, handler)
    provider = OpenAICompatibleProvider(
        ProviderConfig(provider="cloud", base_url="https://api.example.com/v1", api_key="sk-test", model="gpt-x")
    )
    reply = await provider.chat([{"role": "user", "content": "hi"}])
    assert reply == "诊断结论"
    assert captured["url"] == "https://api.example.com/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-test"
    assert captured["body"]["model"] == "gpt-x"


async def test_openai_provider_raises_on_http_error(monkeypatch):
    _patch_http(monkeypatch, lambda request: httpx.Response(500, text="boom"))
    provider = OpenAICompatibleProvider(
        ProviderConfig(provider="cloud", base_url="https://api.example.com/v1", model="m")
    )
    with pytest.raises(ProviderError) as exc:
        await provider.chat([{"role": "user", "content": "hi"}])
    assert "500" in str(exc.value)


async def test_openai_provider_requires_base_url():
    provider = OpenAICompatibleProvider(ProviderConfig(provider="cloud", model="m"))
    with pytest.raises(ProviderError):
        await provider.chat([{"role": "user", "content": "hi"}])


async def test_ollama_provider_parses_response(monkeypatch):
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"message": {"content": "本地结论"}})

    _patch_http(monkeypatch, handler)
    provider = OllamaProvider(
        ProviderConfig(provider="local", local_url="http://127.0.0.1:11434", local_model="qwen2.5:7b")
    )
    reply = await provider.chat([{"role": "user", "content": "hi"}])
    assert reply == "本地结论"
    assert captured["url"] == "http://127.0.0.1:11434/api/chat"
    assert captured["body"]["model"] == "qwen2.5:7b"


def test_build_provider_selection():
    cloud = build_provider({"ai_provider": "cloud", "ai_base_url": "https://x/v1", "ai_model": "m"})
    assert isinstance(cloud, OpenAICompatibleProvider)
    local = build_provider({"ai_provider": "local", "ai_local_model": "qwen"})
    assert isinstance(local, OllamaProvider)
    with pytest.raises(ProviderError):
        build_provider({"ai_provider": "none"})


def test_parse_report_handles_json_fence_and_plain_text():
    data = parse_report('{"conclusion": "锁等待", "severity": "high"}')
    assert data["conclusion"] == "锁等待"
    assert data["evidence"] == [] and data["suggestions"] == []

    fenced = parse_report('```json\n{"conclusion": "CPU 抖动"}\n```')
    assert fenced["conclusion"] == "CPU 抖动"

    plain = parse_report("数据不足，无法判断")
    assert plain["conclusion"] == "数据不足，无法判断"
    assert plain["severity"] == "medium"


def test_build_messages_contains_system_prompt():
    messages = build_messages({"metrics": []})
    assert messages[0]["role"] == "system"
    assert "JSON" in messages[0]["content"]
    assert messages[1]["role"] == "user"
    assert "metrics" in messages[1]["content"]


# --------------------------------------------------------------------------- #
# 3. 报告生命周期（API + 桩模型）
# --------------------------------------------------------------------------- #


class StubProvider:
    name = "cloud"

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.messages: list[dict[str, str]] = []

    async def chat(self, messages: list[dict[str, str]]) -> str:
        self.messages = messages
        if self.error:
            raise self.error
        payload = json.loads(messages[-1]["content"].split("（JSON）：", 1)[1])
        blocked = payload["blocked_sessions"][0]
        return json.dumps(
            {
                "conclusion": "行锁等待导致会话阻塞",
                "severity": "high",
                "evidence": [
                    {
                        "ts": blocked["ts"],
                        "type": "blocking",
                        "detail": f"会话 {blocked['session_id']} 被 {blocked['blocking_session_id']} 阻塞",
                        "session_id": blocked["session_id"],
                    }
                ],
                "suggestions": ["定位并提交长事务", "为热点行增加重试"],
            },
            ensure_ascii=False,
        )

    async def test(self) -> str:
        return "pong"


def _chain(ticks: int = 4) -> list[tuple[datetime, CollectionResult]]:
    start = base_ts()
    frames = []
    for tick in range(ticks):
        sessions = [
            SessionSnapshot(session_id="A", db_user="app", client_addr="10.0.0.1",
                            status="active", run_time_s=120, sql_text="UPDATE t SET v=1"),
            SessionSnapshot(session_id="B", db_user="app", client_addr="10.0.0.2",
                            status="active", wait_event="enq: TX - row lock contention",
                            wait_class="LOCK", wait_resource="lock", wait_ms=6000 + tick * 1000,
                            blocking_session_id="A", run_time_s=60,
                            sql_text="UPDATE t SET v=2 WHERE email = 'b@example.com'"),
        ]
        waits = [
            WaitSample("B", "enq: TX - row lock contention", "LOCK", "lock", 6000 + tick * 1000),
        ]
        metrics = [MetricSample("qps", 100.0 + tick), MetricSample("sessions_active", 2.0)]
        frames.append((start + timedelta(seconds=tick * 5),
                       CollectionResult(sessions=sessions, waits=waits, metrics=metrics)))
    return frames


async def _seed_via_api(client, auth_headers, name="ai-inst"):
    created = await client.post(
        "/api/instances",
        json={
            "name": name, "db_type": "postgresql", "host": "127.0.0.1", "port": 55432,
            "database_name": "dbops_test", "username": "postgres", "password": "postgres",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    instance_id = created.json()["id"]
    storage = client.app.state.storage
    frames = _chain()
    for ts, result in frames:
        storage.enqueue(instance_id, ts, result)
    await storage.flush()
    return instance_id, frames[0][0], frames[-1][0] + timedelta(seconds=5)


async def _configure_ai(client, auth_headers, **overrides):
    payload = {
        "ai_provider": "cloud",
        "ai_base_url": "https://stub.example.com/v1",
        "ai_model": "stub-model",
        "ai_api_key": "sk-stub",
    }
    payload.update(overrides)
    response = await client.put("/api/settings", json=payload, headers=auth_headers)
    assert response.status_code == 200, response.text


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
    raise AssertionError("AI 报告未在超时时间内完成")


async def test_create_report_requires_provider(client, auth_headers):
    instance_id, start, end = await _seed_via_api(client, auth_headers)
    response = await client.post(
        "/api/ai/reports",
        json={"instance_id": instance_id, "start": iso(start), "end": iso(end)},
        headers=auth_headers,
    )
    assert response.status_code == 400
    assert "未启用" in response.json()["detail"]


async def test_create_report_validates_range_and_instance(client, auth_headers):
    await _configure_ai(client, auth_headers)
    instance_id, start, end = await _seed_via_api(client, auth_headers)
    bad_range = await client.post(
        "/api/ai/reports",
        json={"instance_id": instance_id, "start": iso(end), "end": iso(start)},
        headers=auth_headers,
    )
    assert bad_range.status_code == 400
    missing = await client.post(
        "/api/ai/reports",
        json={"instance_id": 999999, "start": iso(start), "end": iso(end)},
        headers=auth_headers,
    )
    assert missing.status_code == 404


async def test_report_lifecycle_done_with_evidence(client, auth_headers, monkeypatch):
    await _configure_ai(client, auth_headers)
    instance_id, start, end = await _seed_via_api(client, auth_headers)
    stub = StubProvider()
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)

    created = await client.post(
        "/api/ai/reports",
        json={"instance_id": instance_id, "start": iso(start), "end": iso(end)},
        headers=auth_headers,
    )
    assert created.status_code == 202, created.text
    report_id = created.json()["id"]
    assert created.json()["status"] == "pending"

    body = await _wait_report(client, auth_headers, report_id)
    assert body["status"] == "done", body
    assert body["progress"] == 100
    assert body["provider"] == "cloud"
    assert body["model"] == "stub-model"
    result = body["result"]
    assert result["conclusion"] == "行锁等待导致会话阻塞"
    assert result["severity"] == "high"
    assert result["suggestions"]

    evidence = result["evidence"][0]
    seeded_ts = {iso(ts) for ts, _ in _chain()}
    assert evidence["ts"] in seeded_ts
    assert evidence["session_id"] == "B"
    assert evidence["type"] == "blocking"

    # 输入证据可回跳：payload 中保留 session_id 与真实时间点
    sent = json.loads(stub.messages[-1]["content"].split("（JSON）：", 1)[1])
    assert sent["blocked_sessions"][0]["session_id"] == "B"
    assert sent["blocked_sessions"][0]["ts"] in seeded_ts


async def test_report_failure_is_recorded(client, auth_headers, monkeypatch):
    await _configure_ai(client, auth_headers)
    instance_id, start, end = await _seed_via_api(client, auth_headers)
    stub = StubProvider(error=ProviderError("云端 API 返回 502"))
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)

    created = await client.post(
        "/api/ai/reports",
        json={"instance_id": instance_id, "start": iso(start), "end": iso(end)},
        headers=auth_headers,
    )
    assert created.status_code == 202
    body = await _wait_report(client, auth_headers, created.json()["id"])
    assert body["status"] == "failed"
    assert "502" in body["error"]


async def test_list_and_delete_reports(client, auth_headers, monkeypatch):
    await _configure_ai(client, auth_headers)
    instance_id, start, end = await _seed_via_api(client, auth_headers)
    stub = StubProvider()
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)
    created = await client.post(
        "/api/ai/reports",
        json={"instance_id": instance_id, "start": iso(start), "end": iso(end)},
        headers=auth_headers,
    )
    await _wait_report(client, auth_headers, created.json()["id"])

    listed = await client.get("/api/ai/reports", headers=auth_headers)
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 1
    assert items[0]["result"] is not None
    assert "input" not in items[0]["result"]  # 列表不返回完整输入，控制体积

    deleted = await client.delete(f"/api/ai/reports/{items[0]['id']}", headers=auth_headers)
    assert deleted.status_code == 204
    missing = await client.get(f"/api/ai/reports/{items[0]['id']}", headers=auth_headers)
    assert missing.status_code == 404
    again = await client.delete(f"/api/ai/reports/{items[0]['id']}", headers=auth_headers)
    assert again.status_code == 404


async def test_test_provider_endpoint(client, auth_headers, monkeypatch):
    await _configure_ai(client, auth_headers)
    stub = StubProvider()
    monkeypatch.setattr(ai_provider, "build_provider", lambda settings_map, timeout=120.0: stub)
    monkeypatch.setattr("app.api.ai.build_provider", lambda settings_map, timeout=120.0: stub)
    response = await client.post("/api/ai/test-provider", headers=auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["reply"] == "pong"


# --------------------------------------------------------------------------- #
# 4. 诊断输入脱敏与体积控制（直接调用编排函数，校验实际发给模型的内容）
# --------------------------------------------------------------------------- #


async def _seed_direct(pool, count: int = 20) -> tuple[int, datetime, datetime]:
    instance_id = await pool.fetchval(
        """
        INSERT INTO instances (name, db_type, host, port, database_name, username, password_enc)
        VALUES ($1, 'postgresql', '127.0.0.1', 55432, 'dbops_test', 'postgres', 'x') RETURNING id
        """,
        f"direct-{time.monotonic_ns()}",
    )
    start = base_ts()
    records = []
    texts: dict[int, str] = {}
    for index in range(count):
        sql = (
            f"SELECT * FROM orders WHERE email = 'user{index}@example.com' "
            f"AND amount > {1000 + index} AND note = '{"x" * 300}'"
        )
        sql_hash = stable_sql_hash(sql)
        texts[sql_hash] = sql
        records.append(
            (
                start + timedelta(seconds=index * 5), instance_id, f"S{index}", "app", "10.0.0.1",
                "active", "enq: TX - row lock contention", "LOCK", "lock", 5000 + index,
                "S0" if index else None, sql_hash, 100.0 + index,
            )
        )
    await pool.executemany(
        "INSERT INTO sql_text (hash, text) VALUES ($1, $2) ON CONFLICT (hash) DO NOTHING",
        list(texts.items()),
    )
    await pool.copy_records_to_table("session_snapshots", records=records, columns=SNAPSHOT_COLUMNS)
    return instance_id, start, start + timedelta(seconds=count * 5)


def _settings_map(**overrides):
    base = {
        "ai_provider": "cloud",
        "ai_base_url": "https://stub.example.com/v1",
        "ai_api_key": "sk-stub",
        "ai_model": "stub-model",
        "ai_local_url": "http://127.0.0.1:11434",
        "ai_local_model": "qwen2.5:7b",
        "ai_mask_sql": True,
        "ai_max_sql_chars": 3000,
        "ai_max_input_chars": 60000,
    }
    base.update(overrides)
    return base


async def _run_direct(pool, settings_map, instance_id, start, end, monkeypatch):
    stub = StubProvider()
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)
    report_id = await ai_service.create_report(pool, instance_id, start, end)
    await ai_service.run_diagnosis(pool, None, settings_map, report_id, instance_id, start, end)
    row = await ai_service.fetch_report(pool, report_id)
    assert row is not None and row["status"] == "done", row
    sent = json.loads(stub.messages[-1]["content"].split("（JSON）：", 1)[1])
    return row, sent


async def test_diagnosis_masks_sql_before_sending(pool, monkeypatch):
    instance_id, start, end = await _seed_direct(pool, count=3)
    row, sent = await _run_direct(pool, _settings_map(), instance_id, start, end, monkeypatch)
    dumped = json.dumps(sent, ensure_ascii=False)
    assert "@example.com" not in dumped
    assert "amount > 1000" not in dumped
    assert sent["long_running"]
    assert row["result"]["input"] == sent


async def test_diagnosis_keeps_sql_when_masking_disabled(pool, monkeypatch):
    instance_id, start, end = await _seed_direct(pool, count=3)
    _, sent = await _run_direct(
        pool, _settings_map(ai_mask_sql=False), instance_id, start, end, monkeypatch
    )
    dumped = json.dumps(sent, ensure_ascii=False)
    assert "user0@example.com" in dumped


async def test_diagnosis_respects_input_size_limit(pool, monkeypatch):
    instance_id, start, end = await _seed_direct(pool, count=20)
    max_chars = 6000
    _, sent = await _run_direct(
        pool,
        _settings_map(ai_max_input_chars=max_chars, ai_max_sql_chars=600),
        instance_id,
        start,
        end,
        monkeypatch,
    )
    assert len(json.dumps(sent, ensure_ascii=False)) <= max_chars


# --------------------------------------------------------------------------- #
# 5. 1.3：AI 诊断关联日志（全局开关 + 本次勾选）
# --------------------------------------------------------------------------- #


class StubLogCollector:
    """桩日志采集器：返回时间窗内的日志行。"""

    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.calls = 0

    async def fetch_error_logs(self, max_lines: int = 500):
        self.calls += 1
        from app.collectors.base import LogFetchResult

        return LogFetchResult.success(self.lines)


def _no_log_fetch(monkeypatch):
    """若诊断流程调用日志拉取则直接失败（用于断言「不生效」路径）。"""

    async def boom(*args, **kwargs):
        raise AssertionError("全局关闭/未勾选时不应拉取日志")

    monkeypatch.setattr(ai_service.log_window, "fetch_log_window", boom)


async def test_create_report_default_no_logs(client, auth_headers, monkeypatch):
    """默认不勾选：不拉取日志，log_meta 为空，行为与现状一致。"""
    await _configure_ai(client, auth_headers)
    instance_id, start, end = await _seed_via_api(client, auth_headers, "ai-no-logs")
    stub = StubProvider()
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)
    _no_log_fetch(monkeypatch)

    created = await client.post(
        "/api/ai/reports",
        json={"instance_id": instance_id, "start": iso(start), "end": iso(end)},
        headers=auth_headers,
    )
    assert created.status_code == 202, created.text
    body = await _wait_report(client, auth_headers, created.json()["id"])

    assert body["status"] == "done"
    assert body["log_meta"] is None
    sent = json.loads(stub.messages[-1]["content"].split("（JSON）：", 1)[1])
    assert "logs" not in sent


async def test_create_report_include_logs_requires_global_switch(
    client, auth_headers, monkeypatch
):
    """全局开关关闭时，即使本次勾选也不拉取日志。"""
    await _configure_ai(client, auth_headers, ai_include_logs=False)
    instance_id, start, end = await _seed_via_api(client, auth_headers, "ai-logs-off")
    stub = StubProvider()
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)
    _no_log_fetch(monkeypatch)

    created = await client.post(
        "/api/ai/reports",
        json={
            "instance_id": instance_id,
            "start": iso(start),
            "end": iso(end),
            "include_logs": True,
        },
        headers=auth_headers,
    )
    assert created.status_code == 202, created.text
    body = await _wait_report(client, auth_headers, created.json()["id"])

    assert body["status"] == "done"
    assert body["log_meta"] is None


async def test_create_report_include_logs_enabled(client, auth_headers, monkeypatch):
    """全局开启 + 本次勾选：报告含日志摘要，且日志不落库。"""
    await _configure_ai(client, auth_headers, ai_include_logs=True)
    instance_id, start, end = await _seed_via_api(client, auth_headers, "ai-logs-on")
    stub = StubProvider()
    monkeypatch.setattr(ai_service, "build_provider", lambda settings_map, timeout=120.0: stub)
    inside = start + timedelta(seconds=1)
    collector = StubLogCollector(
        [
            f"{inside.strftime('%Y-%m-%d %H:%M:%S')} +00:00 ORA-00600 connect from 10.9.8.7",
            f"{inside.strftime('%Y-%m-%d %H:%M:%S')} +00:00 LOG 普通日志",
        ]
    )
    monkeypatch.setattr(ai_service, "build_collector", lambda *args, **kwargs: collector)

    pool = client.app.state.storage.pool
    before = await pool.fetchval("SELECT count(*) FROM log_entries")
    created = await client.post(
        "/api/ai/reports",
        json={
            "instance_id": instance_id,
            "start": iso(start),
            "end": iso(end),
            "include_logs": True,
        },
        headers=auth_headers,
    )
    assert created.status_code == 202, created.text
    body = await _wait_report(client, auth_headers, created.json()["id"])

    assert body["status"] == "done"
    assert collector.calls == 1
    meta = body["log_meta"]
    assert meta["enabled"] is True
    assert meta["lines"] == 2
    assert meta["levels"]["ERROR"] == 1
    sent = json.loads(stub.messages[-1]["content"].split("（JSON）：", 1)[1])
    assert sent["logs"]["matched"] == 2
    assert sent["logs"]["samples"]
    assert "10.9.8.7" not in json.dumps(sent, ensure_ascii=False)
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == before
