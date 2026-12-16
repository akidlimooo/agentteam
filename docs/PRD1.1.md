# PRD 1.1（实例详情性能优化、磁盘占用修复、下钻时间同步）

- 日期：2026-12-15
- 状态：待开发（验收数值与下钻明细口径见第 7 节，开发前无异议即按默认执行）
- 基线：`268f743`（唯一提交，`APP_VERSION = 1.0.0`）
- 关联：[PRD3.0.md](./PRD3.0.md)、[验收清单3.0.md](./验收清单3.0.md)、[数据模型.md](./数据模型.md)、[api-contract.md](./api-contract.md)

## 1. 背景

平台基础功能已完成，1.0 版本已在单机 systemd + PostgreSQL 形态下运行。近期反馈三个具体问题：

1. 实例详情页「概览」打开缓慢，进入页面后要等待较长时间才能看到图表；
2. 系统设置「备份与存储」页面的磁盘占用区域显示 `no data`，看不到任何占用数据；
3. 实例详情「概览」的指标趋势支持点击下钻，但点击某个快照时间点（例如 15:44:35）后，页面顶部时间筛选栏仍停留在原来的区间，没有同步到被点击的快照时间。

本版本只解决这三项，不做架构与容量治理。

## 2. 问题定位（代码证据）

### 2.1 概览加载慢

| 环节 | 位置 | 说明 |
| --- | --- | --- |
| 页面初始化 | `frontend/src/views/InstanceDetailView.vue:47-77` | 初始化 `timeRange`、默认 `overview` tab、loading 与请求序号状态 |
| 首屏请求 | `frontend/src/views/InstanceDetailView.vue:252-272` | `loadOverview()` 固定携带 `points: 'raw'`，按当前时间范围请求全部原始点 |
| 接口定义 | `frontend/src/api/instanceDetail.ts:53-60`、`245-258` | `GET /instances/{id}/overview`，响应含 `latest`、`series`、`bucket_seconds` |
| 后端入口 | `backend/app/api/instance_detail.py:76-121` | 解析时间窗、生成缓存 key、`refresh` 绕过缓存、记录慢查询 |
| 数据加载 | `backend/app/api/instance_detail.py:124-152` | `points == "raw"` 时走原始快照查询，否则走桶聚合 |
| 最新值查询 | `backend/app/services/analytics.py:378-404` | **（T1 修正）** 已是 `unnest + LATERAL` 单条查询，不是逐指标 N+1；实测 1ms |
| 缓存 | `backend/app/services/query_cache.py:47-78` | 短期缓存，同键并发合并为一次 loader |

**T1 实测结论（1 实例 × 7 天 × 5 秒，`points=raw`，`refresh=true`，5 次）**

| 指标 | 数值 |
| --- | --- |
| 接口 P50 / P95 | 186ms / 332ms（首次含冷缓存 332ms） |
| `total_ms` / `db_ms` | 122–296ms / 118–293ms |
| 响应体 | 243,540 字节（约 238KB，未压缩） |
| `latest_metrics` | 1ms（单条 SQL，已无 N+1） |
| `metric_series_raw` | 110–113ms（含 EXISTS 探测 + 抽稀取点 + 精确取数三次往返） |
| `align_raw_session_series` | 4–10ms |

结论（修正）：真正耗时在原始序列查询 `metric_series_raw`（约 110ms，三次数据库往返）与应用层序列化，`latest` 不是瓶颈；
`_load_overview` 内 `latest` 与 `series` 串行执行、可并发合并。优化方向为并发、减少往返、缓存与压缩，不是"消除 N+1"。

### 2.2 磁盘占用显示 no data

| 环节 | 位置 | 说明 |
| --- | --- | --- |
| 前端加载 | `frontend/src/views/SettingsView.vue:84-94` | `loadStorage()` 调用 `settingsApi.storage()`，失败只提示 API 错误，`storage` 保持空 |
| 前端展示 | `frontend/src/views/SettingsView.vue:440-524` | 标题取 `storage?.database_size_bytes`，表格取 `tableSizes`，无显式“加载失败/未知”状态 |
| 类型定义 | `frontend/src/api/settings.ts:28-37` | 期望 `database_size_bytes`、`tables`、`row_counts` |
| 缓存 | `frontend/src/api/settings.ts:72-85` | `GET /settings/storage`，前端缓存 30 秒 |
| 后端接口 | `backend/app/api/settings_api.py:72-79` | 调用 `retention.storage_usage` 与 `retention.counts` 合并返回 |
| 占用计算 | `backend/app/services/retention.py:72-84` | `pg_database_size(current_database())` + `pg_total_relation_size(relid)` |
| 行数统计 | `backend/app/services/retention.py:87-91` | 8 张表**串行** `count(*)` 全表扫描，与占用同接口、无超时保护 |
| 数据库超时 | `backend/app/db/engine.py:38-44` | asyncpg 池 `command_timeout=30`，任一 `count(*)` 超时即抛 `TimeoutError` |

**T1 实测与根因（本地真实数据复现）**

| 场景 | 结果 |
| --- | --- |
| 7 天单实例（metrics 120.96 万行 / session_snapshots 24.19 万行） | 接口 200，178–199ms；`storage_usage` 35ms；`count(*)` metrics 55ms、session_snapshots 50ms |
| `session_snapshots` 被排他锁占用（模拟大表/锁等待） | `count(*)` 超过 `command_timeout=30s` → 未处理 `TimeoutError` → **HTTP 500** |
| 前端收到 500 | `loadStorage()` 只弹错误提示，`storage` 保持 `null`；标题 `磁盘占用（-）`、表格走 Element Plus 空态显示 `No Data` |

结论（根因）：`GET /settings/storage` 把「占用 + 8 个全表 `count(*)`」绑在一个请求里且**没有分项容错**，
任一子项超时/异常即整体 500；前端又没有失败态，只能退化成整块 `no data`。
同时占用口径只有数据库表，缺少备份目录与服务器磁盘容量，0 值与失败态无法区分。

### 2.3 下钻时间未同步

| 环节 | 位置 | 说明 |
| --- | --- | --- |
| 图表点击 | `frontend/src/components/TrendChart.vue:58-82` | `convertFromPixel` 定位最近时间点，触发 `point-click`，参数为 `{ ts, values }` |
| 下钻处理 | `frontend/src/views/InstanceDetailView.vue:456-470` | 设置 `snapshotAt`，切换到会话原始数据页，URL 带 `tab=sessions&view=raw&at=...`，**未更新时间筛选栏** |
| 时间栏 | `frontend/src/components/TimeRangeBar.vue:22-56` | 快捷项与手动修改都会校验区间并回写 `modelValue` |
| 时间状态 | `frontend/src/composables/usePageTimeRange.ts:15-60` | `setValue` / `updateBoundary` 维护起止 ISO 时间 |
| 下钻请求 | `frontend/src/api/instanceDetail.ts:197-203`、`frontend/src/views/InstanceDetailView.vue:342-366` | 会话明细用 `{ at, exact: true }` 精确命中快照，忽略普通时间窗 |

结论：下钻只传递了单点快照参数，时间栏与页面时间状态未参与，因此时间栏不会变化。

## 3. 已确认口径

| 项 | 口径 |
| --- | --- |
| 下钻后的时间栏 | 开始 = 快照时刻 −5 秒，结束 = 快照时刻 +5 秒，精确到秒 |
| 磁盘占用展示范围 | 数据库表占用 + 备份目录占用 + 服务器磁盘总量/已用/剩余 |
| 概览优化手段 | 仅后端与传输层：SQL 改写、索引、缓存、压缩、合并查询；不改前端交互、不改数据粒度、不改默认时间范围 |

## 4. 需求

### A. 概览加载性能（仅后端与传输层）

- **A1 消除最新值 N+1**：把逐指标查询合并为单次查询（如 `DISTINCT ON` 或窗口函数），返回结构与字段含义不变。
- **A2 概览内部并发**：latest 与 series 等相互独立的查询并发执行，缩短总等待时间。
- **A3 索引命中核查**：用真实数据执行计划确认概览查询命中 `metrics(instance_id, metric_name, ts)` 相关索引；仅在确有需要时补索引，并评估写入放大。
- **A4 缓存复用**：latest 等重复读使用现有缓存层短缓存并保留并发合并语义；`refresh` 行为保持不变。
- **A5 传输层优化**：调整响应压缩等级、避免重复序列化、精简冗余字段（不删除既有字段、不改变数据粒度）。
- **A6 有据可依**：用现有慢日志与 `X-Elapsed-Ms` 分别记录 `db_ms` 与 `total_ms`，优化前后各留一份对比数据。

约束：不做首屏降采样、不做图表懒加载、不缩短默认时间范围、不改前端请求参数与交互。

### B. 磁盘占用数据修复

- **B1 复现与根因**：在本地按真实数据复现 `no data`，确认属于接口报错、字段缺失、表列表为空中的哪一种，并记录证据。
- **B2 扩充数据项**：接口返回数据库表占用、备份目录占用、服务器磁盘总量/已用/剩余；备份目录不存在时按“未配置/不存在”处理，不影响其余项。
- **B3 失败隔离**：返回结果按分项带状态（成功/失败/原因），任一子项失败只影响该子项，不再整体失败。
- **B4 前端三态**：区分加载中、数值为 0（正常显示 `0 B`）、加载失败（显示具体原因），并提供重试。
- **B5 性能与安全**：备份目录统计在线程中执行并设超时，不阻塞事件循环；不跟随符号链接；结果缓存 60 秒。
- **B6 降级兜底**：数据库权限不足、备份目录不可读、磁盘信息不可得等场景均有明确文案，禁止出现整块空白。

### C. 指标趋势下钻时间同步

- **C1 统一下钻入口**：所有支持下钻的图表共用一套处理逻辑：点击数据点后，把页面时间范围设置为 `快照 ±5 秒`，同时保留 URL 中的快照参数。
- **C2 时间栏同步**：通过页面时间状态（`usePageTimeRange`）写入起止时间，时间栏显示同步变化；刷新页面、浏览器前进/后退后仍保持一致。
- **C3 全场景覆盖**：指标趋势、等待事件、会话等所有可点击下钻的图表行为一致。
- **C4 边界处理**：时间按 ISO 带时区、秒级对齐；区间校验允许 10 秒窗口；跨天、跨时区不出现偏移。
- **C5 会话明细**：默认仍按被点击快照精确查询（单快照），时间栏变化不改变明细命中逻辑（见第 7 节待确认）。

## 5. 非目标

- 不做前端渲染优化：不引入虚拟滚动、图表懒加载、首屏降采样，不修改默认时间范围与页面交互。
- 不修改既有接口字段、含义与返回数据粒度，只新增分项状态等字段。
- 不调整采集频率、采样周期、数据库连接与内核参数。
- 不改备份策略、备份格式与恢复流程。
- 不做数据分区、冷热分层、归档等容量治理（另行立项）。
- 不重做设置页布局与视觉，只改磁盘占用的数据展示与异常提示。
- 不新增第三方组件或监控系统。

## 6. 验收标准

1. **概览性能**：7 天规模数据下，`/instances/{id}/overview` P95 ≤500ms，首屏可交互 ≤2s；页面功能、请求参数与返回数据粒度与优化前一致（新增字段除外）。
2. **磁盘占用**：正常环境同时展示表占用、备份目录占用、磁盘总量/已用/剩余；人为使其中一项失败时，仅该项显示失败原因，其余正常展示；任何情况下不再出现整块 `no data`。
3. **下钻同步**：点击任意可下钻图表的数据点后，时间栏起止分别等于快照时刻 −5s / +5s（显示到秒）；所有可下钻图表一致；刷新与前进/后退后保持。
4. **回归**：后端全量测试、前端测试与构建全部通过；不删除测试、不跳过测试、不放宽既有断言。

## 7. 待确认事项（结论已回填，见 [验收清单1.1.md](./验收清单1.1.md)）

1. 验收数值采用「接口 P95 ≤500ms、首屏 ≤2s」——**已确认并执行**：7 天 raw 概览 P95 实测 353ms（首请求冷启动），稳态 126–128ms。
2. 下钻后会话明细仍精确显示被点击的那一个快照，而不是 ±5 秒内的多个快照——**已确认并执行**：会话明细仍用 `at + exact=true`，时间栏仅用于页面时间状态展示，不参与明细命中。

## 8. 风险与依赖

- **仅后端优化的上限**：如果实测显示耗时主要来自 JSON 序列化或浏览器渲染，后端与传输层之外的手段被排除，可能无法达到 2 秒目标，需要重新评估范围。
- **索引代价**：新增索引会放大 `metrics` 写入成本，必须用真实规模数据验证收益后再保留。
- **目录统计开销**：备份目录文件数量大时遍历较慢，必须依赖线程化、超时与缓存，否则会把设置页拖慢。
- **采样周期匹配**：采集周期为 5 秒，`±5 秒`窗口通常只有 1–3 个快照点，属预期现象。
- **环境依赖**：性能与磁盘占用的验收需要可用的 PostgreSQL 实例与真实规模种子数据；本次验收的本地实例监听 5432，通过 `DBOPS_TEST_DATABASE_URL` 指向该端口（项目默认文档端口为 55432）。

## 9. 附录：现有可复用能力

- 请求耗时中间件：`backend/app/core/request_timing.py`（`X-Elapsed-Ms`、慢请求 WARNING）。
- 查询缓存与并发合并：`backend/app/services/query_cache.py`。
- 概览/会话慢查询日志：`backend/app/api/instance_detail.py`（`db_ms`、`total_ms`）。
- 性能种子数据脚本：`backend/scripts/seed_perf_data.py`。
- 性能用例：`backend/tests/test_overview_performance.py`、`test_session_performance.py`、`test_wait_sessions_performance.py`、`test_filter_performance.py`。
