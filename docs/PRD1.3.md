# PRD 1.3（数据容量治理：session_snapshots 分区与清理）

- 状态：待开发（纳入下一迭代 1.3）
- 日期：2026-12-18
- 来源：线上反馈「`session_snapshots` 两天增长到 100GB，查询随时间变慢」
- 关联：[数据模型.md](./数据模型.md)、[开发计划1.2.md](./开发计划1.2.md)、[验收清单1.2.md](./验收清单1.2.md)

## 1. 背景与现状

`session_snapshots` 为会话快照明细表，主键 `(instance_id, ts, session_id)`，当前存在 6 个二级索引：

| 索引 | 说明 |
| --- | --- |
| `idx_session_snapshots_event` | `(instance_id, wait_event, ts DESC)` |
| `idx_session_snapshots_wait_window` | `(instance_id, ts DESC) WHERE wait_event IS NOT NULL` |
| `idx_session_snapshots_template` | `(instance_id, sql_template_hash, ts DESC)` |
| `idx_session_snapshots_blocking` | `(instance_id, ts, blocking_session_id)` 部分索引 |
| `idx_session_snapshots_blocking_keys`（1.2 新增） | 同上 + `INCLUDE (session_id)`，与上一条**完全重叠** |
| `idx_session_snapshots_inst_ts_id` | `(instance_id, ts DESC, session_id)`，与主键仅逆序 |

现状问题：

1. 明细保留期默认 7 天（`detail_retention_days`，上限 7），按约 50GB/天写入，稳态将达 350GB 以上；
2. 清理走 `retention.purge_table` 的「每批 5000 行 `DELETE`」，在大表上耗时长、产生大量死元组与膨胀，且无法立即回收磁盘；
3. 索引数量多（PK + 6），其中 2 个与其它索引重复，写入放大与空间占用偏高；
4. 行宽较大：7 个 TEXT 字段（`session_id`、`db_user`、`client_addr`、`wait_event`、`wait_class`、`wait_resource`、`database_name`）；
5. 表未分区，查询与清理都只能靠 `ts` 条件扫单表。

## 2. 目标（可验收）

| 编号 | 目标 | 量化口径 |
| --- | --- | --- |
| G1 | 过期数据清理从「分钟~小时级 DELETE」变为「秒级 DDL」 | 单次清理 ≤5s，且不产生死元组 |
| G2 | 明细表日增与总占用可预测、可回收 | 分区 + 保留 N 天后，`pg_total_relation_size` 稳定在 N×日增量 ±20% |
| G3 | 清理后查询不退化 | 1.2 已验收的明细查询 P95 不上升超过 5% |
| G4 | 冗余索引消除 | `session_snapshots` 索引数由 7 降到 ≤5，索引总体积下降 ≥30% |
| G5 | 容量可视 | 设置页磁盘占用接口能给出分区明细与剩余可用天数 |

## 3. 需求

### R1 按天 RANGE 分区
- 以 `ts` 为分区键按天分区；主键已包含 `ts`，满足分区表约束，无需改主键结构。
- 启动时自动保证「当天 + 未来 1 天」分区存在；缺失时自动创建（幂等）。
- 查询 SQL 原则上不改，依赖分区裁剪；所有明细查询必须带 `ts` 范围条件。

### R2 过期清理改为 DROP/DETACH 分区
- `retention.purge_detail` 对 `session_snapshots` 改为：按分区边界判断，过期分区 `DROP TABLE`（或 `DETACH PARTITION CONCURRENTLY` 后异步删除）。
- `wait_events`、`metrics` 仍保留现有批删逻辑（本迭代不强制分区）。
- 清理需记录日志：分区名、行数、耗时；失败不影响主流程并告警。

### R3 冗余索引清理
- 建好 `idx_session_snapshots_blocking_keys` 后删除 `idx_session_snapshots_blocking`。
- 评估 `idx_session_snapshots_inst_ts_id`（与主键逆序等价）与 `idx_session_snapshots_wait_window` 的实际 `idx_scan`，低于阈值则迁移删除。
- 存量库提供 `CREATE/DROP INDEX CONCURRENTLY` 脚本，写入 [数据模型.md](./数据模型.md)。

### R4 保留期与冷热分层
- `detail_retention_days` 默认值由 7 调整为可配置的 2–3 天（保留上限不变，仍受 `clamp_days` 约束）。
- 会话维度增加 1 分钟/5 分钟聚合汇总（复用 `wait_summary`/`metric_summary` 模式），页面默认查汇总，明细仅查热窗口。
- 明确「热窗口（明细）/ 温窗口（汇总）/ 冷数据（导出）」的边界与保留时长。

### R5 行宽瘦身
- `client_addr` → `INET`；`status`、`wait_class` → `SMALLINT` 枚举；
- `wait_event`、`database_name` 等低基数字段改为字典表引用（或确认收益后保留）；
- 变更需提供数据迁移脚本与回退脚本。

### R6 容量监控与告警
- `/api/settings/storage` 增加分区级占用与「按当前日增可保留天数」；
- 超过阈值（如总占用 > 80% 预期容量）产生一次告警记录。

### R7 一次性收缩工具
- 提供脚本：建新表 → 按保留期导入 → 重命名替换 → 重建索引（`CONCURRENTLY`）；
- 支持演练模式（只统计不执行）。

## 4. 非目标

- 不更换时序数据库（不引入 TimescaleDB/ClickHouse/对象存储）；
- 不改采集频率与采集字段语义；
- 不做跨实例的容量配额与多租户隔离；
- 不重构前端页面布局。

## 5. 验收标准

1. 分区表自动建分区幂等，重复启动不报错；
2. 过期分区清理 ≤5s，`pg_stat_user_tables.n_dead_tup` 不因清理显著增长；
3. 1.2 的明细/汇总查询测试全部通过，P95 波动 ≤5%；
4. 索引数量与体积达到 G4；
5. 存量库迁移脚本、回退脚本、演练脚本齐备并在测试库验证；
6. 全量测试通过；新增分区与清理用例，不删除/跳过既有用例、不放宽阈值。

## 6. 风险与依赖

- **分区迁移需停机窗口或双写过渡**：历史数据导入耗时与磁盘余量需提前评估（100GB 级别需预留 ≥1.5 倍空间）。
- **分区裁剪失效**：查询若缺 `ts` 条件会扫描全部分区，需用测试固化「必须带时间窗」。
- **主键与分区约束**：后续若调整主键需保证包含 `ts`。
- **依赖**：PostgreSQL ≥ 11（`DETACH CONCURRENTLY` 需 ≥ 14，当前 16.4 满足）。

## 7. 待确认事项

1. 明细保留天数最终取值（2 天 / 3 天）；
2. 是否需要引入 `pg_partman` 自动管理分区，还是用应用内定时任务；
3. 历史明细是否需要冷存（导出 Parquet 等），还是直接过期丢弃；
4. 行宽瘦身是否在本迭代执行（涉及数据迁移，建议单独排期）。
