"""v2.7：监控数据（明细 + 汇总）统一保留 7 天。"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.db.schema import init_schema
from app.services import retention

pytestmark = pytest.mark.asyncio


async def test_defaults_are_3_days(client, auth_headers):
    """PRD1.2 R4：明细默认保留期由 7 天调整为 3 天，汇总仍为 7 天，上限不变。"""
    response = await client.get("/api/settings", headers=auth_headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["detail_retention_days"] == 3
    assert body["summary_retention_days"] == 7


async def test_save_8_days_rejected(client, auth_headers):
    for payload in (
        {"detail_retention_days": 8},
        {"summary_retention_days": 8},
        {"detail_retention_days": 0},
    ):
        response = await client.put("/api/settings", json=payload, headers=auth_headers)
        assert response.status_code == 422, f"{payload} -> {response.status_code}"


async def test_save_7_days_ok(client, auth_headers):
    response = await client.put(
        "/api/settings",
        json={"detail_retention_days": 7, "summary_retention_days": 7},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["detail_retention_days"] == 7
    assert body["summary_retention_days"] == 7


async def test_existing_large_values_clamped_on_startup(settings, engine):
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO app_settings (key, value) VALUES "
                "('detail_retention_days', '30'::jsonb), ('summary_retention_days', '365'::jsonb) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            )
        )

    await init_schema(engine)

    async with engine.connect() as conn:
        detail = await conn.scalar(
            text("SELECT (value::text)::int FROM app_settings WHERE key = 'detail_retention_days'")
        )
        summary = await conn.scalar(
            text("SELECT (value::text)::int FROM app_settings WHERE key = 'summary_retention_days'")
        )
    assert (detail, summary) == (7, 7)


async def test_purge_detail_boundary(pool):
    await pool.execute(
        "INSERT INTO metrics (ts, instance_id, metric_name, value) VALUES "
        "(now() - interval '8 days', 1, 'cpu', 1.0), (now() - interval '6 days', 1, 'cpu', 2.0)"
    )

    # 即使配置被改成 30 天，也必须按 7 天口径清理
    deleted = await retention.purge_detail(pool, retention.clamp_days(30))

    assert deleted["metrics"] == 1
    remaining = await pool.fetchval("SELECT count(*) FROM metrics")
    assert remaining == 1


async def test_purge_summary_boundary(pool):
    await pool.execute(
        "INSERT INTO wait_summary (bucket_ts, instance_id, wait_class, event_name) VALUES "
        "(now() - interval '8 days', 1, 'User I/O', 'e1'), "
        "(now() - interval '6 days', 1, 'User I/O', 'e2')"
    )
    await pool.execute(
        "INSERT INTO metric_summary "
        "(bucket_ts, instance_id, metric_name, avg_value, max_value, min_value) VALUES "
        "(now() - interval '8 days', 1, 'cpu', 1, 1, 1), "
        "(now() - interval '6 days', 1, 'cpu', 2, 2, 2)"
    )

    result = await retention.purge_summary(pool, retention.clamp_days(365))

    assert result["wait_summary"] == 1
    assert result["metric_summary"] == 1
    assert await pool.fetchval("SELECT count(*) FROM wait_summary") == 1
    assert await pool.fetchval("SELECT count(*) FROM metric_summary") == 1
