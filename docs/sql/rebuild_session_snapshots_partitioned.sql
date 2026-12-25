-- 1.4.1：把 session_snapshots 重建为原生分区表（RANGE(ts)，按天分区）
-- 适用：1.1 及更早版本创建的存量库（session_snapshots 是普通表，relkind = 'r'）
-- 影响：会清空现有会话明细（用户已确认可丢弃）；不影响实例、指标、告警、日志
-- 步骤：
--   1) 停止 dbops 服务（避免写入冲突）
--   2) 执行本文件
--   3) 重启 dbops 服务（启动时会自动补建当天/次日分区与索引）

-- ========== 一、重建表结构 ==========
BEGIN;

DROP TABLE IF EXISTS session_snapshots;

CREATE TABLE session_snapshots (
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

COMMIT;

-- ========== 二、创建日分区（按 UTC 日界） ==========
-- 只建当天与次日即可，之后由平台每次启动/写入自动补建
CREATE TABLE IF NOT EXISTS session_snapshots_p20261224
    PARTITION OF session_snapshots
    FOR VALUES FROM ('2026-12-24T00:00:00+00:00') TO ('2026-12-25T00:00:00+00:00');

CREATE TABLE IF NOT EXISTS session_snapshots_p20261225
    PARTITION OF session_snapshots
    FOR VALUES FROM ('2026-12-25T00:00:00+00:00') TO ('2026-12-26T00:00:00+00:00');

-- ========== 三、索引（与 1.2 线上定义一致，缺一不可） ==========
CREATE INDEX IF NOT EXISTS idx_session_snapshots_event
    ON session_snapshots (instance_id, wait_event, ts DESC);

CREATE INDEX IF NOT EXISTS idx_session_snapshots_wait_window
    ON session_snapshots (instance_id, ts DESC)
    WHERE wait_event IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_session_snapshots_template
    ON session_snapshots (instance_id, sql_template_hash, ts DESC);

CREATE INDEX IF NOT EXISTS idx_session_snapshots_blocking_keys
    ON session_snapshots (instance_id, ts, blocking_session_id) INCLUDE (session_id)
    WHERE blocking_session_id IS NOT NULL;

-- ========== 四、统计信息 ==========
ANALYZE session_snapshots;

-- ========== 校验 ==========
-- relkind 期望为 'p'（分区父表）
SELECT relkind FROM pg_class WHERE relname = 'session_snapshots';
-- 期望 2 行（当天 + 次日）
SELECT child.relname
FROM pg_inherits i
JOIN pg_class child ON child.oid = i.inhrelid
JOIN pg_class parent ON parent.oid = i.inhparent
WHERE parent.relname = 'session_snapshots'
ORDER BY 1;
