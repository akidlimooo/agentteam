"""数据库结构与初始化。

- 配置类数据使用普通表；
- 时序类数据（会话快照 / 等待事件 / 指标）在 TimescaleDB 可用时创建 hypertable，
  否则降级为普通 PostgreSQL 表（应用层负责清理与聚合），保证本机无扩展时同样可运行。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

logger = logging.getLogger(__name__)

SCHEMA_SQL: str = """
CREATE TABLE IF NOT EXISTS users (
    id BIGSERIAL PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'admin' CHECK (role IN ('admin', 'viewer')),
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 老库升级：补齐只读用户所需字段（幂等）
-- role/enabled 由 ALTER 保证老库可用
ALTER TABLE users ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'admin';
ALTER TABLE users ADD COLUMN IF NOT EXISTS enabled BOOLEAN NOT NULL DEFAULT TRUE;

CREATE TABLE IF NOT EXISTS instances (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    db_type TEXT NOT NULL CHECK (db_type IN ('oracle', 'mysql', 'postgresql', 'sqlserver')),
    host TEXT NOT NULL,
    port INTEGER NOT NULL,
    database_name TEXT,
    username TEXT NOT NULL,
    password_enc TEXT NOT NULL,
    environment TEXT NOT NULL DEFAULT 'production',
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS instance_status (
    instance_id BIGINT PRIMARY KEY REFERENCES instances(id) ON DELETE CASCADE,
    last_collect_at TIMESTAMPTZ,
    last_success_at TIMESTAMPTZ,
    last_error TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    current_interval_s INTEGER NOT NULL DEFAULT 5,
    total_collections BIGINT NOT NULL DEFAULT 0,
    total_failures BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- v2.4：采集阶段耗时与跳 tick 观测（幂等迁移）
ALTER TABLE instance_status ADD COLUMN IF NOT EXISTS last_queue_ms INTEGER;
ALTER TABLE instance_status ADD COLUMN IF NOT EXISTS last_connect_ms INTEGER;
ALTER TABLE instance_status ADD COLUMN IF NOT EXISTS last_collect_ms INTEGER;
ALTER TABLE instance_status ADD COLUMN IF NOT EXISTS last_stage_timings JSONB;
ALTER TABLE instance_status ADD COLUMN IF NOT EXISTS skipped_ticks BIGINT NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS ai_reports (
    id BIGSERIAL PRIMARY KEY,
    instance_id BIGINT REFERENCES instances(id) ON DELETE SET NULL,
    instance_name TEXT,
    start_ts TIMESTAMPTZ NOT NULL,
    end_ts TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    provider TEXT,
    model TEXT,
    progress INTEGER NOT NULL DEFAULT 0,
    result JSONB,
    error TEXT,
    kind TEXT NOT NULL DEFAULT 'diagnosis' CHECK (kind IN ('diagnosis', 'log_analysis')),
    log_collect_id BIGINT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_ai_reports_created ON ai_reports (created_at DESC);
ALTER TABLE ai_reports ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'diagnosis';
ALTER TABLE ai_reports ADD COLUMN IF NOT EXISTS log_collect_id BIGINT;
-- 1.3：诊断关联日志的元信息（是否关联、时段、行数、级别分布、失败原因）
ALTER TABLE ai_reports ADD COLUMN IF NOT EXISTS log_meta JSONB;

CREATE TABLE IF NOT EXISTS backups (
    id BIGSERIAL PRIMARY KEY,
    filename TEXT NOT NULL,
    path TEXT NOT NULL,
    size_bytes BIGINT NOT NULL DEFAULT 0,
    includes_detail BOOLEAN NOT NULL DEFAULT FALSE,
    kind TEXT NOT NULL DEFAULT 'manual',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS sql_text (
    hash BIGINT PRIMARY KEY,
    text TEXT NOT NULL,
    first_seen TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- v1.7：参数化 SQL 模板（常量替换为 ?），作为会话汇总归并键
CREATE TABLE IF NOT EXISTS sql_templates (
    hash BIGINT PRIMARY KEY,
    text TEXT NOT NULL,
    first_seen TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS session_snapshots (
    ts TIMESTAMPTZ NOT NULL,
    instance_id BIGINT NOT NULL,
    session_id TEXT NOT NULL,
    db_user TEXT,
    client_addr TEXT,
    status TEXT,
    wait_event TEXT,
    wait_class TEXT,
    wait_resource TEXT,
    wait_ms BIGINT,
    blocking_session_id TEXT,
    sql_hash BIGINT,
    run_time_s DOUBLE PRECISION,
    database_name TEXT,
    cpu_time_ms BIGINT,
    logical_reads BIGINT,
    physical_reads BIGINT,
    physical_writes BIGINT,
    cpu_delta_ms BIGINT,
    logical_reads_delta BIGINT,
    physical_reads_delta BIGINT,
    physical_writes_delta BIGINT,
    sql_template_hash BIGINT,
    PRIMARY KEY (instance_id, ts, session_id)
) PARTITION BY RANGE (ts);

-- v1.7：会话采集扩展字段（幂等；升级前数据保持 NULL，不回填）
ALTER TABLE session_snapshots ADD COLUMN IF NOT EXISTS database_name TEXT;
ALTER TABLE session_snapshots ADD COLUMN IF NOT EXISTS cpu_time_ms BIGINT;
ALTER TABLE session_snapshots ADD COLUMN IF NOT EXISTS logical_reads BIGINT;
ALTER TABLE session_snapshots ADD COLUMN IF NOT EXISTS physical_reads BIGINT;
ALTER TABLE session_snapshots ADD COLUMN IF NOT EXISTS physical_writes BIGINT;
ALTER TABLE session_snapshots ADD COLUMN IF NOT EXISTS cpu_delta_ms BIGINT;
ALTER TABLE session_snapshots ADD COLUMN IF NOT EXISTS logical_reads_delta BIGINT;
ALTER TABLE session_snapshots ADD COLUMN IF NOT EXISTS physical_reads_delta BIGINT;
ALTER TABLE session_snapshots ADD COLUMN IF NOT EXISTS physical_writes_delta BIGINT;
ALTER TABLE session_snapshots ADD COLUMN IF NOT EXISTS sql_template_hash BIGINT;

CREATE TABLE IF NOT EXISTS wait_events (
    ts TIMESTAMPTZ NOT NULL,
    instance_id BIGINT NOT NULL,
    session_id TEXT,
    event_name TEXT NOT NULL,
    wait_class TEXT NOT NULL,
    wait_resource TEXT,
    wait_ms BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (instance_id, ts, session_id, event_name)
);

CREATE TABLE IF NOT EXISTS metrics (
    ts TIMESTAMPTZ NOT NULL,
    instance_id BIGINT NOT NULL,
    metric_name TEXT NOT NULL,
    value DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (instance_id, ts, metric_name)
);

CREATE TABLE IF NOT EXISTS wait_summary (
    bucket_ts TIMESTAMPTZ NOT NULL,
    instance_id BIGINT NOT NULL,
    wait_class TEXT NOT NULL,
    event_name TEXT NOT NULL,
    sample_count BIGINT NOT NULL DEFAULT 0,
    total_ms BIGINT NOT NULL DEFAULT 0,
    max_ms BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket_ts, instance_id, wait_class, event_name)
);

CREATE TABLE IF NOT EXISTS metric_summary (
    bucket_ts TIMESTAMPTZ NOT NULL,
    instance_id BIGINT NOT NULL,
    metric_name TEXT NOT NULL,
    avg_value DOUBLE PRECISION NOT NULL,
    max_value DOUBLE PRECISION NOT NULL,
    min_value DOUBLE PRECISION NOT NULL,
    sample_count BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (bucket_ts, instance_id, metric_name)
);

CREATE TABLE IF NOT EXISTS log_collects (
    id BIGSERIAL PRIMARY KEY,
    instance_id BIGINT NOT NULL REFERENCES instances(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'done',
    lines INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL DEFAULT '',
    error_kind TEXT,
    error_message TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_log_collects_inst ON log_collects (instance_id, created_at DESC);

-- ===== 1.2 日志明细（按天 RANGE 分区）与采集位点 =====
-- log_entries：结构化日志行；ts 为主键的一部分，满足分区表约束
CREATE TABLE IF NOT EXISTS log_entries (
    id BIGSERIAL,
    instance_id BIGINT NOT NULL REFERENCES instances(id) ON DELETE CASCADE,
    ts TIMESTAMPTZ NOT NULL,
    level TEXT NOT NULL DEFAULT 'UNKNOWN',
    error_code TEXT,
    source TEXT NOT NULL,
    message TEXT NOT NULL,
    raw TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (id, ts),
    UNIQUE (instance_id, ts, fingerprint)
) PARTITION BY RANGE (ts);
CREATE INDEX IF NOT EXISTS idx_log_entries_inst_ts ON log_entries (instance_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_log_entries_inst_level_ts ON log_entries (instance_id, level, ts DESC);
-- 1.4：日志行归属的采集批次（历史行为 NULL，不参与删除采集记录时的联动删除）
ALTER TABLE log_entries ADD COLUMN IF NOT EXISTS log_collect_id BIGINT;
CREATE INDEX IF NOT EXISTS idx_log_entries_collect ON log_entries (instance_id, log_collect_id);

-- 每实例一行：增量位点与采集开关（默认关闭）
CREATE TABLE IF NOT EXISTS log_collect_state (
    instance_id BIGINT PRIMARY KEY REFERENCES instances(id) ON DELETE CASCADE,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    interval_seconds INTEGER NOT NULL DEFAULT 300,
    last_ts TIMESTAMPTZ,
    last_offset BIGINT,
    last_fingerprint TEXT,
    last_collected_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_log_state_enabled ON log_collect_state (enabled);

-- 1.3：实例级采集筛选（行数模式，默认 500）
ALTER TABLE log_collect_state ADD COLUMN IF NOT EXISTS filter_lines INTEGER NOT NULL DEFAULT 500;
-- 1.4：时段模式下线，删除相关四列（幂等；执行前备份见 docs/开发计划1.4.md 附录 B）
ALTER TABLE log_collect_state DROP CONSTRAINT IF EXISTS ck_log_state_filter_mode;
ALTER TABLE log_collect_state DROP COLUMN IF EXISTS filter_mode;
ALTER TABLE log_collect_state DROP COLUMN IF EXISTS filter_start;
ALTER TABLE log_collect_state DROP COLUMN IF EXISTS filter_end;
ALTER TABLE log_collect_state DROP COLUMN IF EXISTS filter_reset_at;

-- 每次采集的结果（成功/失败、行数、失败原因）
CREATE TABLE IF NOT EXISTS log_collect_runs (
    id BIGSERIAL PRIMARY KEY,
    instance_id BIGINT NOT NULL REFERENCES instances(id) ON DELETE CASCADE,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'running',
    lines INTEGER NOT NULL DEFAULT 0,
    error_kind TEXT,
    error_message TEXT
);
CREATE INDEX IF NOT EXISTS idx_log_runs_inst ON log_collect_runs (instance_id, started_at DESC);

-- ===== V3 资产管理（V3.1：组 → 主机成员 → 实例） =====
-- 主机（OS）：CPU/内存/license 全部登记在主机层；一台主机全平台只登记一次，可被多个资产组共用
CREATE TABLE IF NOT EXISTS hosts (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    ip TEXT NOT NULL UNIQUE,
    cpu_cores INTEGER NOT NULL DEFAULT 0,
    memory_gb INTEGER NOT NULL DEFAULT 0,
    license_count INTEGER NOT NULL DEFAULT 0,
    remark TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 资产组：数据库类型 + 集群 / 主从 / 单机三种形态（V4.0 起类型与架构都挂在组上）
CREATE TABLE IF NOT EXISTS asset_groups (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    db_type TEXT NOT NULL DEFAULT 'oracle',
    form TEXT NOT NULL CHECK (form IN ('cluster', 'master_slave', 'standalone')),
    remark TEXT NOT NULL DEFAULT '',
    -- v2.1：同一「数据库类型 + 形态」分区内的展示顺序（拖拽排序持久化）
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_asset_groups_db_type
        CHECK (db_type IN ('oracle', 'mysql', 'postgresql', 'sqlserver'))
);

-- 成员=主机：角色（RAC 节点/MGR 节点/主库/备库/单机）挂在主机上
CREATE TABLE IF NOT EXISTS asset_group_members (
    id BIGSERIAL PRIMARY KEY,
    group_id BIGINT NOT NULL REFERENCES asset_groups(id) ON DELETE CASCADE,
    host_id BIGINT NOT NULL REFERENCES hosts(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ck_asset_members_role
        CHECK (role IN ('rac_node', 'mgr_node', 'primary', 'standby', 'standalone'))
);

-- 存量升级（幂等）：V3.0 成员以实例为单位、license 在实例层；V3.1 改为成员=主机、license 上移
ALTER TABLE hosts ADD COLUMN IF NOT EXISTS license_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE asset_group_members DROP COLUMN IF EXISTS instance_id;
ALTER TABLE asset_group_members ADD COLUMN IF NOT EXISTS host_id BIGINT REFERENCES hosts(id) ON DELETE CASCADE;
ALTER TABLE instances ADD COLUMN IF NOT EXISTS asset_member_id BIGINT REFERENCES asset_group_members(id) ON DELETE SET NULL;
ALTER TABLE instances DROP COLUMN IF EXISTS host_id;
ALTER TABLE instances DROP COLUMN IF EXISTS license_count;
-- v1.2：实例登记维度扩展（业务系统 / 备注），可空，存量数据不回填
ALTER TABLE instances ADD COLUMN IF NOT EXISTS business_system TEXT;
ALTER TABLE instances ADD COLUMN IF NOT EXISTS remark TEXT;
-- v2.5：实例级采样间隔（秒），为空时沿用全局 sample_interval_s
ALTER TABLE instances ADD COLUMN IF NOT EXISTS sample_interval_s INTEGER;

-- 存量升级（幂等，V4.0）：资产组增加数据库类型；按组内挂载实例类型回填，空组默认 Oracle
ALTER TABLE asset_groups ADD COLUMN IF NOT EXISTS db_type TEXT;
UPDATE asset_groups g SET db_type = COALESCE(
    (SELECT i.db_type FROM instances i
       JOIN asset_group_members m ON i.asset_member_id = m.id
      WHERE m.group_id = g.id
      ORDER BY i.id LIMIT 1),
    'oracle')
WHERE g.db_type IS NULL;
ALTER TABLE asset_groups DROP CONSTRAINT IF EXISTS ck_asset_groups_db_type;
ALTER TABLE asset_groups ADD CONSTRAINT ck_asset_groups_db_type
    CHECK (db_type IN ('oracle', 'mysql', 'postgresql', 'sqlserver'));

-- 存量升级（幂等，V4.0）：成员角色新增 mgr_node（MySQL / PostgreSQL MGR 节点）
ALTER TABLE asset_group_members DROP CONSTRAINT IF EXISTS asset_group_members_role_check;
ALTER TABLE asset_group_members DROP CONSTRAINT IF EXISTS ck_asset_members_role;
ALTER TABLE asset_group_members ADD CONSTRAINT ck_asset_members_role
    CHECK (role IN ('rac_node', 'mgr_node', 'primary', 'standby', 'standalone'));

-- 存量升级（幂等，v2.1）：资产组排序字段与分区索引
ALTER TABLE asset_groups ADD COLUMN IF NOT EXISTS sort_order INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_asset_groups_order ON asset_groups (db_type, form, sort_order);

-- v2.1：资产组自定义录入实例（纯文本记录，不进入实例管理、不采集、不监控）
CREATE TABLE IF NOT EXISTS asset_custom_instances (
    id BIGSERIAL PRIMARY KEY,
    group_id BIGINT NOT NULL REFERENCES asset_groups(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    db_type TEXT NOT NULL CHECK (db_type IN ('oracle', 'mysql', 'postgresql', 'sqlserver')),
    host TEXT NOT NULL,
    port INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535),
    database_name TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_asset_custom_group ON asset_custom_instances (group_id);

CREATE INDEX IF NOT EXISTS idx_asset_members_group ON asset_group_members (group_id);
-- 同一台主机可入多个组，但同组内不能重复
CREATE UNIQUE INDEX IF NOT EXISTS idx_asset_members_group_host ON asset_group_members (group_id, host_id);
-- 实例挂载到"组内主机成员"：一个实例最多挂载一次
CREATE INDEX IF NOT EXISTS idx_instances_asset_member ON instances (asset_member_id);
"""

# 大表索引：由运维在升级窗口手工创建；应用启动只做兜底（已存在即跳过），不清空数据
TIMESERIES_INDEXES: dict[str, str] = {
    "idx_session_snapshots_event": (
        "CREATE INDEX IF NOT EXISTS idx_session_snapshots_event "
        "ON session_snapshots (instance_id, wait_event, ts DESC)"
    ),
    "idx_wait_events_event_ts": (
        "CREATE INDEX IF NOT EXISTS idx_wait_events_event_ts "
        "ON wait_events (instance_id, event_name, ts DESC)"
    ),
    "idx_session_snapshots_wait_window": (
        "CREATE INDEX IF NOT EXISTS idx_session_snapshots_wait_window "
        "ON session_snapshots (instance_id, ts DESC) WHERE wait_event IS NOT NULL"
    ),
    "idx_session_snapshots_template": (
        "CREATE INDEX IF NOT EXISTS idx_session_snapshots_template "
        "ON session_snapshots (instance_id, sql_template_hash, ts DESC)"
    ),
    # 1.2：阻塞键集合（只扫阻塞行）覆盖 session_id，避免逐行回表；
    # 原 idx_session_snapshots_blocking 与本索引完全重叠，已删除
    "idx_session_snapshots_blocking_keys": (
        "CREATE INDEX IF NOT EXISTS idx_session_snapshots_blocking_keys "
        "ON session_snapshots (instance_id, ts, blocking_session_id) INCLUDE (session_id) "
        "WHERE blocking_session_id IS NOT NULL"
    ),
    "idx_metrics_inst_name_ts": (
        "CREATE INDEX IF NOT EXISTS idx_metrics_inst_name_ts "
        "ON metrics (instance_id, metric_name, ts DESC)"
    ),
    "idx_metrics_inst_ts": (
        "CREATE INDEX IF NOT EXISTS idx_metrics_inst_ts ON metrics (instance_id, ts)"
    ),
    "idx_wait_summary_inst": (
        "CREATE INDEX IF NOT EXISTS idx_wait_summary_inst "
        "ON wait_summary (instance_id, bucket_ts DESC)"
    ),
}

# 需要在 TimescaleDB 中转为 hypertable 的时序表
HYPERTABLE_TABLES: dict[str, str] = {
    "session_snapshots": "1 day",
    "wait_events": "1 day",
    "metrics": "1 day",
}

DEFAULT_SETTINGS: dict[str, Any] = {
    "sample_interval_s": 5,
    "detail_retention_days": 3,
    "summary_retention_days": 7,
    "aggregate_bucket_minutes": 30,
    "ai_provider": "none",
    "ai_base_url": "",
    "ai_api_key": "",
    "ai_model": "",
    "ai_local_url": "http://127.0.0.1:11434",
    "ai_local_model": "qwen2.5:7b",
    "ai_mask_sql": True,
    "ai_max_sql_chars": 3000,
    "ai_max_input_chars": 60000,
    "backup_auto_enabled": True,
    "backup_keep": 7,
    "backup_include_detail": False,
}


async def detect_timescale(engine: AsyncEngine) -> bool:
    async with engine.connect() as conn:
        result = await conn.execute(
            text("SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
        )
        return result.scalar() is not None


async def _try_execute(conn: Any, label: str, statement: str) -> None:
    """启动期清理类 SQL：限制锁等待，失败只告警，不阻断启动。"""
    try:
        async with conn.begin_nested():
            await conn.execute(text("SET LOCAL lock_timeout = '3s'"))
            await conn.execute(text(statement))
    except Exception as exc:  # noqa: BLE001 - 清理失败不应阻止服务启动
        logger.warning("%s未完成（已忽略）：%s", label, exc)


async def init_schema(engine: AsyncEngine) -> dict[str, Any]:
    """幂等建表 + 初始化默认配置，返回结构信息（是否启用 TimescaleDB）。

    v2.7：启动不清空任何时序表；9 个大表索引只做 IF NOT EXISTS 兜底。
    """
    async with engine.begin() as conn:
        for statement in [s.strip() for s in SCHEMA_SQL.split(";") if s.strip()]:
            await conn.execute(text(statement))
        # v2.7：站内告警功能下线，清理历史表与阈值配置（幂等；索引随表删除）。
        # 旧实例可能仍持有表锁：限制锁等待并允许失败，避免清理拖死启动。
        await _try_execute(conn, "删除历史告警表", "DROP TABLE IF EXISTS system_alerts")
        await _try_execute(
            conn, "清理历史告警配置", "DELETE FROM app_settings WHERE key LIKE 'alert\\_%'"
        )
        # V3.1 升级：V3.0 的成员以实例为单位，升级后没有主机归属，按 PRD3 决策清空重录
        await conn.execute(text("DELETE FROM asset_group_members WHERE host_id IS NULL"))
        await conn.execute(
            text("ALTER TABLE asset_group_members ALTER COLUMN host_id SET NOT NULL")
        )
        # V4.0 升级：db_type 回填完成后收紧为非空，并补默认值（新组不传类型时按 Oracle）
        await conn.execute(
            text("ALTER TABLE asset_groups ALTER COLUMN db_type SET NOT NULL")
        )
        await conn.execute(
            text("ALTER TABLE asset_groups ALTER COLUMN db_type SET DEFAULT 'oracle'")
        )
        # v2.1 排序初始化：仅当某分区内所有组 sort_order 均为 0（历史数据）时按 id 生成连续序号；
        # 已有非 0 顺序的分区不做任何改动，避免覆盖用户拖拽结果。
        await conn.execute(
            text(
                """
                WITH ranked AS (
                    SELECT id,
                           ROW_NUMBER() OVER (PARTITION BY db_type, form ORDER BY id) - 1 AS rn
                    FROM asset_groups
                )
                UPDATE asset_groups g
                SET sort_order = ranked.rn
                FROM ranked
                WHERE g.id = ranked.id
                  AND ranked.rn > 0
                  AND NOT EXISTS (
                      SELECT 1 FROM asset_groups x
                      WHERE x.db_type = g.db_type
                        AND x.form = g.form
                        AND x.sort_order <> 0
                  )
                """
            )
        )

    # v2.7：索引兜底——已存在即跳过，缺失才创建；不清空任何业务数据
    async with engine.begin() as conn:
        for statement in TIMESERIES_INDEXES.values():
            await conn.execute(text(statement))

    timescale = await detect_timescale(engine)
    if timescale:
        async with engine.begin() as conn:
            for table, chunk in HYPERTABLE_TABLES.items():
                # 1.2：已改为原生分区表的表不再转 hypertable（二者互斥）
                relkind = await conn.execute(
                    text("SELECT relkind FROM pg_class WHERE relname = :name"),
                    {"name": table},
                )
                if relkind.scalar() == "p":
                    continue
                existing = await conn.execute(
                    text(
                        "SELECT 1 FROM timescaledb_information.hypertables "
                        "WHERE hypertable_name = :name"
                    ),
                    {"name": table},
                )
                if existing.scalar() is None:
                    await conn.execute(
                        text(
                            f"SELECT create_hypertable('{table}', 'ts', "
                            f"chunk_time_interval => INTERVAL '{chunk}', if_not_exists => TRUE)"
                        )
                    )

    async with engine.begin() as conn:
        for key, value in DEFAULT_SETTINGS.items():
            await conn.execute(
                text(
                    "INSERT INTO app_settings (key, value) VALUES (:key, CAST(:value AS JSONB)) "
                    "ON CONFLICT (key) DO NOTHING"
                ),
                {"key": key, "value": json.dumps(value)},
            )
        # v2.7：历史库中大于 7 天的保留配置统一收紧，避免超期数据滞留
        await conn.execute(
            text(
                "UPDATE app_settings SET value = '7'::jsonb, updated_at = now() "
                "WHERE key IN ('detail_retention_days', 'summary_retention_days') "
                "AND (value::text)::int > 7"
            )
        )
    return {"timescale_enabled": timescale}
