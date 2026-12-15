"""3.0：接口耗时观测与慢请求日志。

只观测 /api/*：记录方法、路径、状态码、耗时与查询参数名（不记录参数值，避免泄露敏感信息）。
超过 slow_request_ms（默认 1000ms）时写一条 WARNING，便于现场定位慢接口。
"""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import parse_qsl

from starlette.datastructures import MutableHeaders

logger = logging.getLogger(__name__)

SLOW_REQUEST_MS = 1000


def _query_keys(scope: dict[str, Any]) -> str:
    raw = scope.get("query_string", b"")
    if not raw:
        return "-"
    keys = [key for key, _ in parse_qsl(raw.decode("latin-1"))]
    return ",".join(keys) if keys else "-"


class RequestTimingMiddleware:
    """纯 ASGI 中间件：增加 X-Elapsed-Ms 响应头，并对慢请求写日志。"""

    def __init__(self, app: Any, *, slow_request_ms: int = SLOW_REQUEST_MS) -> None:
        self.app = app
        self.slow_request_ms = slow_request_ms

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        if scope.get("type") != "http" or not str(scope.get("path", "")).startswith("/api/"):
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        status_code = 500

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                elapsed_ms = (time.perf_counter() - started) * 1000
                headers = MutableHeaders(scope=message)
                headers["X-Elapsed-Ms"] = f"{elapsed_ms:.0f}"
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            total_ms = (time.perf_counter() - started) * 1000
            if total_ms >= self.slow_request_ms:
                logger.warning(
                    "慢请求 %s %s status=%s elapsed=%.0fms query_keys=%s",
                    scope.get("method"),
                    scope.get("path"),
                    status_code,
                    total_ms,
                    _query_keys(scope),
                )
