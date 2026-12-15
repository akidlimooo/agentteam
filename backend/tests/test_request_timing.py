"""T6：接口耗时观测与慢请求日志。"""

from __future__ import annotations

import contextlib
import logging

import httpx

from app.main import create_app

TIMING_LOGGER = "app.core.request_timing"
DETAIL_LOGGER = "app.api.instance_detail"


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@contextlib.contextmanager
def capture_logs(name: str):
    """直接挂在目标 logger 上：create_app 会重建 root handlers，caplog 无法捕获。"""
    handler = _Capture()
    target = logging.getLogger(name)
    target.addHandler(handler)
    try:
        yield handler.records
    finally:
        target.removeHandler(handler)


async def _client(cfg):
    app = create_app(cfg)
    context = app.router.lifespan_context(app)
    await context.__aenter__()
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    return app, context, client


async def test_api_response_contains_elapsed_header(client) -> None:
    response = await client.get("/api/health")
    assert response.status_code == 200
    header = response.headers.get("X-Elapsed-Ms")
    assert header is not None, "API 响应必须带耗时头"
    assert float(header) >= 0


async def test_slow_request_logged_as_warning(api_settings) -> None:
    cfg = api_settings.model_copy(update={"slow_request_ms": 0})
    app, context, client = await _client(cfg)
    try:
        with capture_logs(TIMING_LOGGER) as records:
            response = await client.get("/api/health?probe=1")
        assert response.status_code == 200
        assert records, "超过阈值必须记录慢请求日志"
        message = records[0].getMessage()
        assert "/api/health" in message
        assert "status=200" in message
        assert "elapsed=" in message
        assert "probe" in message
    finally:
        await client.aclose()
        await context.__aexit__(None, None, None)


async def test_static_request_not_logged(api_settings) -> None:
    cfg = api_settings.model_copy(update={"slow_request_ms": 0})
    app, context, client = await _client(cfg)
    try:
        with capture_logs(TIMING_LOGGER) as records:
            response = await client.get("/")
        assert response.status_code == 404
        assert response.headers.get("X-Elapsed-Ms") is None
        assert records == []
    finally:
        await client.aclose()
        await context.__aexit__(None, None, None)


async def test_session_query_logs_db_timing(api_settings) -> None:
    cfg = api_settings.model_copy(update={"slow_request_ms": 0})
    app, context, client = await _client(cfg)
    try:
        login = await client.post(
            "/api/auth/login", json={"username": "admin", "password": "admin123"}
        )
        assert login.status_code == 200, login.text
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        created = await client.post(
            "/api/instances",
            json={
                "name": "timing-pg",
                "db_type": "postgresql",
                "host": "127.0.0.1",
                "port": 55432,
                "database_name": "dbops_test",
                "username": "postgres",
                "password": "postgres",
            },
            headers=headers,
        )
        assert created.status_code == 201, created.text
        instance_id = created.json()["id"]

        with capture_logs(DETAIL_LOGGER) as records:
            response = await client.get(
                f"/api/instances/{instance_id}/session-summary", headers=headers
            )
        assert response.status_code == 200, response.text
        assert records, "慢查询必须记录分段耗时"
        message = records[0].getMessage()
        assert "db_ms" in message and "total_ms" in message
        assert "page_size" in message
    finally:
        await client.aclose()
        await context.__aexit__(None, None, None)
