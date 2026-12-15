"""数据库连接：SQLAlchemy 异步引擎（配置数据）+ asyncpg 连接池（时序批量写入）。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

import asyncpg
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings


def make_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        settings.database_url,
        pool_size=10,
        max_overflow=20,
        # v2.6：池等待显式超时，避免配置库锁等待时请求永久挂起
        pool_timeout=settings.db_pool_timeout_s,
        pool_pre_ping=True,
        # 建连与单条命令均限时，慢查询不会长期占用连接
        connect_args={"timeout": 10, "command_timeout": 30},
        future=True,
    )


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@asynccontextmanager
async def session_scope(factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with factory() as session:
        yield session


async def make_asyncpg_pool(settings: Settings, max_size: int = 20) -> asyncpg.Pool:
    return await asyncpg.create_pool(
        dsn=settings.async_dsn,
        min_size=2,
        max_size=max_size,
        command_timeout=30,
    )
