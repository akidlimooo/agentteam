"""前端静态托管测试：单端口部署时的 SPA 回退与 API 隔离。"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.core.static_site import mount_static_site, resolve_static_dir


def _make_site(tmp_path: Path) -> Path:
    site = tmp_path / "static"
    (site / "assets").mkdir(parents=True)
    (site / "index.html").write_text("<html><body>dbops-spa</body></html>", encoding="utf-8")
    (site / "assets" / "app.js").write_text("console.log('dbops')", encoding="utf-8")
    (site / "favicon.ico").write_bytes(b"ico")
    return site


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def test_mount_returns_false_without_index(tmp_path):
    app = FastAPI()
    assert mount_static_site(app, tmp_path / "missing") is False


async def test_root_serves_index(tmp_path):
    app = FastAPI()
    assert mount_static_site(app, _make_site(tmp_path)) is True

    async with _client(app) as http:
        response = await http.get("/")
    assert response.status_code == 200
    assert "dbops-spa" in response.text
    assert "text/html" in response.headers["content-type"]


async def test_spa_route_falls_back_to_index(tmp_path):
    app = FastAPI()
    mount_static_site(app, _make_site(tmp_path))
    async with _client(app) as http:
        response = await http.get("/instances/12/detail")
    assert response.status_code == 200
    assert "dbops-spa" in response.text


async def test_built_assets_are_served_directly(tmp_path):
    app = FastAPI()
    mount_static_site(app, _make_site(tmp_path))
    async with _client(app) as http:
        asset = await http.get("/assets/app.js")
        icon = await http.get("/favicon.ico")
    assert asset.status_code == 200 and "console.log" in asset.text
    assert icon.status_code == 200 and icon.content == b"ico"


async def test_unknown_api_path_stays_404_json(tmp_path):
    app = FastAPI()

    @app.get("/api/health")
    async def health():  # noqa: ANN202
        return {"status": "ok"}

    mount_static_site(app, _make_site(tmp_path))
    async with _client(app) as http:
        health_resp = await http.get("/api/health")
        missing = await http.get("/api/not-exists")
    assert health_resp.json() == {"status": "ok"}
    assert missing.status_code == 404
    assert missing.json()["detail"] == "接口不存在"


async def test_path_traversal_does_not_escape_static_root(tmp_path):
    app = FastAPI()
    mount_static_site(app, _make_site(tmp_path))
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")
    async with _client(app) as http:
        response = await http.get("/../secret.txt")
    assert "top-secret" not in response.text


def test_resolve_static_dir_prefers_configured(tmp_path):
    assert resolve_static_dir("/default/path") == Path("/default/path")
    assert resolve_static_dir("/default/path", str(tmp_path)) == tmp_path
