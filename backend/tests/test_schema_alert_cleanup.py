"""v2.7：站内告警功能下线后，启动建表需清理历史告警表与 alert_* 配置。"""

from __future__ import annotations

from sqlalchemy import text

from app.db.schema import init_schema


async def test_init_schema_drops_alert_table_and_settings(engine) -> None:
    # 预置 2.6 遗留结构：告警表 + 未确认告警 + alert_* 阈值配置
    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS system_alerts (
                    id BIGSERIAL PRIMARY KEY,
                    code TEXT NOT NULL,
                    level TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    instance_id BIGINT,
                    detail JSONB,
                    status TEXT NOT NULL DEFAULT 'open',
                    occurrences INT NOT NULL DEFAULT 1,
                    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    resolved_at TIMESTAMPTZ
                )
                """
            )
        )
        await conn.execute(
            text(
                "INSERT INTO system_alerts (code, level, title, message) "
                "VALUES ('legacy', 'warning', '历史告警', '升级前残留')"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO app_settings (key, value) VALUES "
                "('alert_loop_lag_ms', '2000'::jsonb), "
                "('alert_recover_streak', '5'::jsonb) "
                "ON CONFLICT (key) DO NOTHING"
            )
        )
        await conn.execute(
            text(
                "INSERT INTO app_settings (key, value) VALUES ('aggregate_bucket_minutes', '15'::jsonb) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            )
        )

    result = await init_schema(engine)
    assert "timescale_enabled" in result

    async with engine.connect() as conn:
        table_exists = await conn.scalar(text("SELECT to_regclass('system_alerts')"))
        assert table_exists is None

        alert_keys = (
            await conn.execute(
                text("SELECT key FROM app_settings WHERE key LIKE 'alert\\_%'")
            )
        ).scalars().all()
        assert alert_keys == []

        # 非告警配置不受影响（且 VALUES 未被重启覆盖）
        kept = await conn.scalar(
            text("SELECT value #>> '{}' FROM app_settings WHERE key = 'aggregate_bucket_minutes'")
        )
        assert kept == "15"
