"""数据库结构迁移测试（P6）。

验证 init_schema 可重复执行，且 v2.4 新增的采集观测列已就位。
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.db.schema import init_schema

pytestmark = pytest.mark.asyncio

NEW_STATUS_COLUMNS = {
    "last_queue_ms",
    "last_connect_ms",
    "last_collect_ms",
    "last_stage_timings",
    "skipped_ticks",
}


async def test_init_schema_is_idempotent(engine):
    await init_schema(engine)
    await init_schema(engine)

    async with engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'instance_status'"
            )
        )
        names = {row[0] for row in result}

    assert NEW_STATUS_COLUMNS <= names


async def test_new_status_columns_have_expected_types(engine):
    await init_schema(engine)

    async with engine.connect() as conn:
        result = await conn.execute(
            text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name = 'instance_status'"
            )
        )
        types = {row[0]: row[1] for row in result}

    assert types["last_queue_ms"] == "integer"
    assert types["last_connect_ms"] == "integer"
    assert types["last_collect_ms"] == "integer"
    assert types["last_stage_timings"] == "jsonb"
    assert types["skipped_ticks"] == "bigint"
