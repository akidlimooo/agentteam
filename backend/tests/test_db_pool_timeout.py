"""v2.6：配置库连接池等待必须有上限，不能永久挂起。"""

from __future__ import annotations

import asyncio
import time

import pytest
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as SATimeoutError
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.engine import make_engine


def test_make_engine_sets_pool_timeout(settings):
    engine = make_engine(settings)
    try:
        # pool_timeout 已显式配置，避免锁等待时请求永久排队
        assert engine.pool._timeout == settings.db_pool_timeout_s
    finally:
        engine.sync_engine.dispose()


async def test_pool_wait_times_out_instead_of_hanging(settings):
    """连接被占满时，后续请求在 pool_timeout 后抛错而不是永久等待。"""
    engine = create_async_engine(
        settings.database_url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=1.0,
        connect_args={"timeout": 10, "command_timeout": 30},
    )
    try:
        holder = await engine.connect()
        try:
            await holder.execute(text("SELECT 1"))
            started = time.perf_counter()
            with pytest.raises((asyncio.TimeoutError, TimeoutError, SATimeoutError)):
                async with engine.connect() as second:
                    await second.execute(text("SELECT 1"))
            elapsed = time.perf_counter() - started
            assert elapsed < 5.0
        finally:
            await holder.close()
    finally:
        await engine.dispose()
