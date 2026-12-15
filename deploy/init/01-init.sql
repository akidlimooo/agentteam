-- TimescaleDB 首次初始化：仅启用扩展。
-- 业务表结构由后端启动时 app.db.schema.init_schema 幂等创建，
-- 检测到 timescaledb 扩展后自动转为 hypertable（见 docs/数据模型.md）。
CREATE EXTENSION IF NOT EXISTS timescaledb;

-- 采集写入以「实例 + 时间」为主查询路径，交由应用层建索引；
-- 保留策略由应用层定时任务执行（无扩展环境同样可用）。
