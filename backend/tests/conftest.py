"""测试夹具：使用本地 PostgreSQL 真实集成数据库（dbops_test）。"""

from __future__ import annotations

import os

import asyncpg
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.db.engine import make_engine, make_session_factory
from app.db.schema import init_schema
from app.main import create_app
from app.services import query_cache

TEST_DSN = os.environ.get(
    "DBOPS_TEST_DATABASE_URL", "postgresql+asyncpg://postgres@127.0.0.1:55432/dbops_test"
)

ALL_TABLES = (
    "session_snapshots",
    "wait_events",
    "metrics",
    "wait_summary",
    "metric_summary",
    "sql_text",
    "sql_templates",
    "ai_reports",
    "backups",
    "log_collects",
    "log_entries",
    "log_collect_state",
    "log_collect_runs",
    "asset_group_members",
    "asset_custom_instances",
    "asset_groups",
    "hosts",
    "instance_status",
    "instances",
    "users",
    "app_settings",
)


async def _truncate_all(cfg: Settings) -> None:
    engine = make_engine(cfg)
    await init_schema(engine)
    async with engine.begin() as conn:
        await conn.execute(
            text("TRUNCATE " + ", ".join(ALL_TABLES) + " RESTART IDENTITY CASCADE")
        )
    await init_schema(engine)
    await engine.dispose()


@pytest.fixture(autouse=True)
def clear_query_cache():
    """v2.5：进程内查询缓存为全局状态，逐用例清理避免跨用例串数据。"""
    query_cache.configure()
    query_cache.clear()
    yield
    query_cache.clear()


@pytest_asyncio.fixture
async def settings(tmp_path) -> Settings:
    cfg = Settings(
        database_url=TEST_DSN,
        data_dir=str(tmp_path / "data"),
        backup_dir=str(tmp_path / "data" / "backups"),
        jwt_secret="test-secret",
        enable_scheduler=False,
        enable_maintenance=False,
    )
    await _truncate_all(cfg)
    return cfg


@pytest_asyncio.fixture
async def engine(settings: Settings) -> AsyncEngine:
    eng = make_engine(settings)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def session_factory(engine: AsyncEngine):
    return make_session_factory(engine)


@pytest_asyncio.fixture
async def pool(settings: Settings):
    p = await asyncpg.create_pool(dsn=settings.async_dsn, min_size=1, max_size=10)
    yield p
    await p.close()


@pytest_asyncio.fixture
async def api_settings(tmp_path) -> Settings:
    cfg = Settings(
        database_url=TEST_DSN,
        data_dir=str(tmp_path / "data"),
        backup_dir=str(tmp_path / "data" / "backups"),
        jwt_secret="test-secret",
        # API 测试不启动后台调度：避免真实采集协程在用例执行期间写入额外快照，
        # 造成行数断言（如 session_snapshots）随机波动；手动采集接口仍可用。
        enable_scheduler=False,
        enable_maintenance=False,
        bootstrap_admin_user="admin",
        bootstrap_admin_password="admin123",
        min_sample_interval_s=5,
        schedule_concurrency=20,
    )
    await _truncate_all(cfg)
    return cfg


@pytest_asyncio.fixture
async def client(api_settings):
    app = create_app(api_settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
            http_client.app = app  # type: ignore[attr-defined]
            yield http_client


@pytest_asyncio.fixture
async def token(client) -> str:
    response = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "admin123"}
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


@pytest_asyncio.fixture
async def auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
