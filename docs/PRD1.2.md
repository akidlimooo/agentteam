# PRD 1.2（数据库 alert 日志采集与检索 + 数据容量治理）

- 状态：口径已确认，待开发（迭代 1.2，系统版本 **1.2.0**）
- 日期：2026-12-21
- 合并来源：原 `PRD1.3.md`（日志能力）、原 `PRD1.4.md`（容量治理），二者合并为本文件并删除原文件
- 关联：[开发计划1.2.md](./开发计划1.2.md)、[验收清单1.2.md](./验收清单1.2.md)、[数据模型.md](./数据模型.md)、[api-contract.md](./api-contract.md)、[采集视图清单.md](./采集视图清单.md)

## 0. 版本与范围

- 本迭代系统版本统一为 **1.2.0**，需同步：`backend/app/core/version.py`、`backend/app/__init__.py`、`frontend/package.json`、`frontend/package-lock.json`、`deploy/build_binary.sh`。
- 本文件只描述**尚未开发**的两组需求：
  - **需求组一**：数据库 alert 日志采集与检索（方案 A：轻量增强）
  - **需求组二**：`session_snapshots` 数据容量治理（按天分区与分区级清理）
- 迭代 1.2 中已交付的两项（阻塞语句查询超时修复、备份删除）不在本文重复，见 [开发计划1.2.md](./开发计划1.2.md) 与 [验收清单1.2.md](./验收清单1.2.md)。
- 两组需求共用同一套「按天分区 + 到期 DROP 分区」能力，建议一次实现、两处复用。

## 1. 背景

### 1.1 日志能力现状

平台已支持读取四种数据库的 alert/error 日志（均为按需手动触发）：

| 数据库 | 现有实现 | 位置 |
| --- | --- | --- |
| Oracle | 查询 `v$diag_alert_ext` 取 alert log 尾部 | `backend/app/collectors/oracle.py:81` |
| PostgreSQL | `pg_current_logfile()` + `pg_stat_file` + `pg_read_file()` 读尾部 400KB | `backend/app/collectors/postgresql.py:72-75` |
| MySQL | `performance_schema.error_log` 取最近 N 行 | `backend/app/collectors/mysql.py:118` |
| SQL Server | `sys.sp_readerrorlog` | `backend/app/collectors/sqlserver.py:77` |

接口在 `backend/app/api/logs.py`：手动触发、最多 2000 行、整段文本存入 `content`、可生成 AI 分析报告。

与「日志易」类产品的差距：

| 能力 | 现状 | 本迭代目标 |
| --- | --- | --- |
| 采集 | 手动点一次 | 定时增量、断点续采、去重 |
| 解析 | 整段原文 | 结构化字段 + 保留原文 |
| 检索 | 只能整段查看 | 时间/实例/级别/关键词检索、分页、高亮 |
| 生命周期 | 无 | 按天分区 + 到期清理 |

选型结论：方案 B（对接日志易产品）依赖商业授权与独立集群，方案 C（自研完整日志平台）投入产出比过低，均不采用。

### 1.2 容量现状

`session_snapshots` 为会话快照明细表，主键 `(instance_id, ts, session_id)`，当前存在 6 个二级索引：

| 索引 | 说明 |
| --- | --- |
| `idx_session_snapshots_event` | `(instance_id, wait_event, ts DESC)` |
| `idx_session_snapshots_wait_window` | `(instance_id, ts DESC) WHERE wait_event IS NOT NULL` |
| `idx_session_snapshots_template` | `(instance_id, sql_template_hash, ts DESC)` |
| `idx_session_snapshots_blocking` | `(instance_id, ts, blocking_session_id)` 部分索引 |
| `idx_session_snapshots_blocking_keys` | 同上 + `INCLUDE (session_id)`，与上一条**完全重叠** |
| `idx_session_snapshots_inst_ts_id` | `(instance_id, ts DESC, session_id)`，与主键仅逆序 |

问题：

1. 明细保留期默认 7 天（`detail_retention_days`，上限 7），按约 50GB/天写入，稳态将达 350GB 以上；
2. 清理走 `retention.purge_table` 的「每批 5000 行 `DELETE`」，大表上耗时长、产生死元组与膨胀，无法立即回收磁盘；
3. 索引数量多（PK + 6），其中 2 个与其它索引重复，写入放大与空间占用偏高；
4. 行宽较大：7 个 TEXT 字段（`session_id`、`db_user`、`client_addr`、`wait_event`、`wait_class`、`wait_resource`、`database_name`）；
5. 表未分区，查询与清理都只能靠 `ts` 条件扫单表。

## 2. 已确认口径

| 项 | 口径 |
| --- | --- |
| 日志功能范围 | 采集 + 结构化 + 检索；**不含任何自动告警/通知/规则引擎** |
| 日志采集间隔 | 默认 5 分钟，可配置 |
| 日志保留期 | 默认 7 天，可配置 1–30 天 |
| 日志实例开关 | 每实例单独开关，**默认关闭**，由管理员开启 |
| 日志原文 | 保留（结构化字段之外），压缩存储 |
| 日志存储 | 自带按天分区与到期清理，不依赖容量治理进度 |
| 日志覆盖范围 | Oracle / PostgreSQL / MySQL / SQL Server 四种库，沿用现有 SQL 读取，不新增采集代理 |
| 容量清理方式 | 过期分区 `DROP`/`DETACH`，替代批量 `DELETE` |
| 容量索引策略 | 删除与其它索引重复/等价的两条索引，索引数由 7 降到 ≤5 |
| 系统版本 | 1.2.0 |

## 3. 需求组一：数据库 alert 日志采集与检索

### L1 定时增量采集
- 按实例、按间隔（默认 5 分钟）拉取 alert/error 日志；仅入库"新行"。
- 以「上次读取位置（offset/时间）+ 行指纹」双重判重，保证不重复、不漏行。
- 处理日志轮转：文件切换、被截断、视图结果顺序变化时能从正确位置继续。
- 采集失败不得影响其它实例，也不得中断主流程。

### L2 结构化解析
- 每行解析出：`ts`（日志时间）、`level`（INFO/WARN/ERROR/FATAL）、`error_code`（如 `ORA-00600`、`08006`）、`source`（alert/error log 类型）。
- 解析失败的行仍入库，`level` 标记为 `UNKNOWN`，不得丢弃原文。
- 同时保存原文，供排查与后续重新解析。

### L3 检索与查看
- 条件：时间范围 + 实例 + 级别 + 关键词（错误码/文本）。
- 按时间倒序分页，使用游标（keyset）翻页，深翻页不退化。
- 关键词高亮；显示命中条数与时间分布概览。

### L4 实例开关与手动采集
- 每个实例可启停自动采集，页面可见当前状态与最近采集时间。
- 管理员可手动"立即采集一次"，行为与定时采集一致（同样去重）。
- 既有手动采集接口与返回字段保持兼容。

### L5 脱敏
- 入库前对 IP、用户名等敏感内容做掩码，复用 `backend/app/services/masking.py`。
- 原文同样脱敏，避免二次泄露。

### L6 保留与清理
- 日志表按天分区；超过保留期的分区整段删除（DROP），不产生大量死元组。
- 清理失败只记录告警日志，不阻塞采集。

### L7 失败隔离与可见
- 采集/解析/清理任一步失败，只影响对应实例或对应分区，并在页面显示具体原因（沿用 `error_kind`/`error_message` 风格）。
- 权限不足、文件不可读、日志路径取不到等场景必须有明确文案，禁止整块空白。

### L8 权限
- 开启/关闭采集、手动采集：仅管理员。
- 查看与检索日志：登录用户可用。

### L9 数据模型与接口草案

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `log_entries` | `id, instance_id, ts, level, error_code, source, message, raw, fingerprint` | 按 `ts` 按天分区；`fingerprint` 去重；`raw` 压缩 |
| `log_collect_state` | `instance_id, last_ts, last_offset, last_fingerprint, enabled, updated_at` | 每实例一行，增量位点与开关 |
| `log_collect_runs` | `id, instance_id, started_at, finished_at, status, lines, error_kind, error_message` | 采集记录，供页面展示最近结果 |

索引：`(instance_id, ts DESC)`、`(instance_id, level, ts DESC)`；关键词检索使用 `pg_trgm` 或 `tsvector`（按实测选择，数据量大时优先 `tsvector` + GIN）。

接口：沿用并扩展现有日志接口路径，**不删除既有字段**；列表检索新增 `instance_id`、`start`、`end`、`level`、`q`、`cursor`、`limit`；新增实例级采集配置读写接口；返回带 `status`/`error_kind`/`error_message`/`last_collected_at`。

## 4. 需求组二：session_snapshots 数据容量治理

### 目标

| 编号 | 目标 | 量化口径 |
| --- | --- | --- |
| G1 | 过期数据清理由「分钟~小时级 DELETE」变为「秒级 DDL」 | 单次清理 ≤5s，且不产生死元组 |
| G2 | 明细表日增与总占用可预测、可回收 | 分区 + 保留 N 天后，`pg_total_relation_size` 稳定在 N×日增量 ±20% |
| G3 | 清理后查询不退化 | 1.2 已验收的明细查询 P95 上升不超过 5% |
| G4 | 冗余索引消除 | 索引数由 7 降到 ≤5，索引总体积下降 ≥30% |
| G5 | 容量可视 | 设置页能给出分区明细与按当前日增可保留天数 |

### R1 按天 RANGE 分区
- 以 `ts` 为分区键按天分区；主键已含 `ts`，满足分区表约束，无需改主键结构。
- 启动时自动保证「当天 + 未来 1 天」分区存在，缺失时幂等创建。
- 查询 SQL 原则上不改，依赖分区裁剪；所有明细查询必须带 `ts` 范围条件。

### R2 过期清理改为 DROP/DETACH 分区
- `retention.purge_detail` 对 `session_snapshots` 改为按分区边界判断，过期分区 `DROP TABLE`（或 `DETACH PARTITION CONCURRENTLY` 后异步删除）。
- `wait_events`、`metrics` 保留现有批删逻辑（本迭代不强制分区）。
- 清理记录日志：分区名、行数、耗时；失败不影响主流程并告警。

### R3 冗余索引清理
- 建好 `idx_session_snapshots_blocking_keys` 后删除 `idx_session_snapshots_blocking`。
- 评估 `idx_session_snapshots_inst_ts_id`（与主键逆序等价）、`idx_session_snapshots_wait_window` 的实际 `idx_scan`，低于阈值则迁移删除。
- 存量库提供 `CREATE/DROP INDEX CONCURRENTLY` 脚本，写入 [数据模型.md](./数据模型.md)。

### R4 保留期与冷热分层
- `detail_retention_days` 默认由 7 调整为 2–3 天（上限仍受 `clamp_days` 约束）。
- 会话维度增加 1 分钟/5 分钟聚合汇总（复用 `wait_summary`/`metric_summary` 模式），页面默认查汇总，明细仅查热窗口。
- 明确热窗口（明细）/温窗口（汇总）/冷数据（导出）的边界与保留时长。

### R5 行宽瘦身
- `client_addr` → `INET`；`status`、`wait_class` → `SMALLINT` 枚举；
- `wait_event`、`database_name` 等低基数字段改为字典表引用（或确认收益后保留）；
- 变更需提供数据迁移脚本与回退脚本。

### R6 容量监控与告警
- `/api/settings/storage` 增加分区级占用与「按当前日增可保留天数」；
- 超过阈值（如总占用 > 80% 预期容量）产生一次告警记录（仅记录，不对外通知）。

### R7 一次性收缩工具
- 提供脚本：建新表 → 按保留期导入 → 重命名替换 → 重建索引（`CONCURRENTLY`）；
- 支持演练模式（只统计不执行）。

## 5. 非目标

- 不做日志自动告警、通知、规则引擎、指纹抑制；
- 不采集操作系统日志、应用日志、网络设备日志；
- 不做日志仪表盘、趋势统计、TopN 报表；
- 不做秒级实时 tail；
- 不做自定义解析脚本 DSL、复杂检索语法、独立倒排索引集群；
- 不做日志冷热分层与历史导出；
- 不改现有四种采集器的读取方式，不新增采集代理；
- 不更换时序数据库（不引入 TimescaleDB/ClickHouse/对象存储）；
- 不改采集频率与采集字段语义；
- 不做跨实例容量配额与多租户隔离；
- 不重构前端页面布局。

## 6. 验收标准

### 日志（需求组一）

1. 打开实例日志页可见最近 7 天日志，按时间倒序、可翻页；
2. 按关键词（如 `ORA-00600`）检索只返回命中行并高亮；
3. 同一条日志不重复入库；数据库新增日志后一个采集周期内可见；
4. 单实例权限不足时仅该实例显示失败原因，其它实例正常；
5. 关闭采集后不再新增，历史日志仍可查看；
6. 超过保留期的日志自动消失，磁盘占用不随时长无限增长；
7. 页面不出现明文 IP 与用户名；
8. 既有日志接口与 AI 分析功能不回归。

### 容量治理（需求组二）

1. 分区表自动建分区幂等，重复启动不报错；
2. 过期分区清理 ≤5s，`n_dead_tup` 不因清理显著增长；
3. 既有明细/汇总查询测试全部通过，P95 波动 ≤5%；
4. 索引数量与体积达到 G4；
5. 迁移脚本、回退脚本、演练脚本齐备并在测试库验证；
6. `/api/settings/storage` 能看到分区占用与可保留天数。

### 通用

- 后端全量测试、前端测试与构建全部通过；不删除测试、不跳过测试、不放宽既有断言。

## 7. 风险与依赖

- **账号权限**：PG 需超级用户或 `pg_read_server_files`；Oracle 需 `v$diag_alert_ext` 权限；MySQL 5.7 需读错误日志文件。权限不足按 L7 显式报错。
- **日志轮转与解析差异**：各库格式随版本变化，解析模板需可维护；解析失败不丢数据。
- **检索性能**：关键词检索不能走 `LIKE '%x%'` 全表扫描，必须用索引方案并配合分区裁剪。
- **分区迁移**：历史数据导入耗时与磁盘余量需评估（100GB 级需预留 ≥1.5 倍空间）；需停机窗口或双写过渡。
- **分区裁剪失效**：查询缺 `ts` 条件会扫全部分区，需用测试固化「必须带时间窗」。
- **主键变更约束**：后续调整主键必须包含 `ts`。
- **无告警的后果**：日志出现严重错误不会主动通知，需用户主动查看。
- **依赖**：PostgreSQL ≥ 14（`DETACH CONCURRENTLY`），当前 16.4 满足。

## 8. 待确认事项

1. 日志与明细各保留几天（当前默认：日志 7 天、明细 2–3 天）；
2. 是否引入 `pg_partman` 管理分区，或用应用内定时任务；
3. 历史明细是否需要冷存（导出 Parquet 等），还是直接过期丢弃；
4. 行宽瘦身是否与分区改造同迭代执行（涉及数据迁移）。
