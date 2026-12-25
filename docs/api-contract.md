# API 契约（v1）

- Base URL：`/api`
- 认证：除 `POST /api/auth/login` 外全部需要 `Authorization: Bearer <JWT>`；登出后 token 立即失效。
- 错误格式：`{"detail": "可读错误信息"}`，HTTP 400/401/404/409/422。
- 时间：全部 ISO-8601（UTC，带 `Z` 或 `+00:00`）；快照时刻按 5s 对齐。

## 1. 认证 `/api/auth`

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| POST | `/login` | `{"username","password"}` | `{"access_token","token_type":"bearer"}` |
| POST | `/logout` | — | `{"ok": true}`，当前 token 加入黑名单 |
| GET | `/me` | — | `{"username"}` |
| POST | `/change-password` | `{"old_password","new_password"}` | `{"ok": true}` |

首次启动自动创建引导管理员（默认 `admin/admin123`，可由 `DBOPS_BOOTSTRAP_ADMIN_*` 覆盖）。

## 2. 实例 `/api/instances`

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `` | 实例列表（含采集状态、健康标记） |
| POST | `` | 新建实例，201 |
| GET | `/{id}` | 实例详情 |
| PUT | `/{id}` | 更新实例（password 为空表示不修改） |
| DELETE | `/{id}` | 删除实例，204 |
| PUT | `/{id}/enabled` | `{"enabled": bool}` 启停采集 |
| POST | `/test-connection` | 未保存凭据的连通性测试 |
| POST | `/{id}/test-connection` | 已保存实例的连通性测试 |
| POST | `/{id}/collect` | 立即采集一次并落库 |

实例对象：
```json
{
  "id": 1, "name": "prod-pg", "db_type": "postgresql",
  "host": "10.0.0.10", "port": 5432, "database_name": "app",
  "username": "monitor", "environment": "production", "enabled": true,
  "last_collect_at": "2026-11-10T07:36:50Z", "last_success_at": "2026-11-10T07:36:50Z",
  "last_error": null, "consecutive_failures": 0, "current_interval_s": 5,
  "total_collections": 1024, "total_failures": 0
}
```
`password_enc` 与明文密码永不出现在任何响应或日志中。

连通性测试响应：`{"ok": true, "message": "连接成功", "version": "PostgreSQL 16.4", "latency_ms": 12, "error_type": null}`；失败时 `ok=false`，`error_type` ∈ `network/auth/permission/unknown`。

## 3. 仪表盘 `/api/dashboard`

时间范围参数（趋势/Top 等待接口通用）：`range` ∈ `15m|1h|6h|24h`，或 `start`+`end` 自定义；二选一，优先级自定义。

| 方法 | 路径 | 响应 |
|---|---|---|
| GET | `/kpi` | `{"instances_total","instances_normal","sessions_active","blocking_total","abnormal_instances"}` |
| GET | `/session-trend?range=6h&group_by_type=true` | `{"start","end","bucket_seconds","series":[{"ts","db_type","value"}]}`；`group_by_type=false` 时返回 `points:[{"ts","value"}]` |
| GET | `/top-waits?range=1h&limit=10` | `{"items":[{"event_name","wait_class","total_ms","samples","sessions"}]}` |
| GET | `/instance-health` | `{"items":[{"id","name","db_type","host","port","environment","enabled","abnormal","sessions_active","blocking_sessions","last_collect_at","last_error"}]}` |

`abnormal` 为异常判定结果（连续失败 ≥3 次或超过 3 倍采样间隔无成功快照）；列表按异常优先、阻塞数倒序排序。

## 4. 实例详情 `/api/instances/{id}`

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/overview?range=1h` | `{"instance_id","latest","series","bucket_seconds","start","end"}`；`latest` 为 10 项指标最新值，`series` 为 `{metric_name:[{"ts","value"}]}` |
| GET | `/sessions` | 最新或 `at=<ts>` 时刻的会话快照；无快照时 `at` 返回 404 |
| GET | `/blocking` | 阻塞森林（树），含 `ts` |
| GET | `/waits?range=1h` | `{"start","end","source","top","by_class","trend"}`；`source` ∈ `detail|summary`，跨度 >6h 自动走汇总表 |
| GET | `/replay/timeline?range=24h` | 时间轴刻度与阻塞区间（5s 步长） |
| GET | `/replay/at?ts=<ts>` | 指定时刻的快照（会话+阻塞+等待） |

会话筛选参数：`db_user`、`client_addr`、`wait_class`、`status`、`search`、`at`、`limit`（默认 500，最大 5000）。
响应：
```json
{"ts":"2026-11-10T07:36:50Z","count":3,"items":[{
  "session_id":"12345","db_user":"app","client_addr":"10.0.0.1","status":"active",
  "wait_event":"enq: TX - row lock contention","wait_class":"LOCK",
  "wait_ms":5200,"blocking_session_id":"12340","run_time_s":61.2,
  "sql_text":"UPDATE t SET v = ?"
}]}
```

阻塞森林：
```json
{"ts":"2026-11-10T07:36:50Z","roots":["12340"],"blocked_count":2,"max_depth":2,
 "nodes":[{"session_id":"12345","blocking_session_id":"12340","depth":1,"is_root":false,
           "children":["12346"],"orphan":false,"wait_ms":5200,
           "wait_event":"...","wait_class":"LOCK","sql_text":"...","run_time_s":61.2}]}
```

时间轴：
```json
{"start":"...","end":"...","step_seconds":5,
 "points":[{"ts":"...","sessions":10,"blocked":2}],
 "blocked_intervals":[{"start":"...","end":"...","blocked_sessions":2}]}
```

指定时刻回放：
```json
{"requested_ts":"...","ts":"...","sessions":[...],
 "blocking":{"roots":[],"nodes":[],"blocked_count":0,"max_depth":0},
 "waits":[{"event_name":"...","wait_class":"...","total_ms":0,"samples":0}]}
```

## 5. AI 诊断 `/api/ai`

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/reports` | 发起诊断，202，body `{"instance_id","start","end","include_logs"}`；未配置模型返回 400，实例不存在 404 |
| GET | `/reports?limit=&offset=&kind=` | 报告数组（`limit` 1~200，默认 50；不含 `result.input`；`kind` 可筛 `diagnosis`/`log_analysis`） |
| GET | `/reports/{id}` | 报告详情 |
| DELETE | `/reports/{id}` | 删除报告，204；不存在 404 |
| POST | `/test-provider` | 模型连通性测试，返回 `{"ok","message","provider","reply"}` |

**1.3 关联日志**：`include_logs`（默认 false）与全局开关 `ai_include_logs`（默认 false）取「与」，全局关闭时即使勾选也不拉取。开启后日志按诊断时间窗实时拉取、脱敏去重并错误优先抽样（最多 500 行），**不写 `log_entries`**；拉取失败不影响诊断，原因写入 `log_meta.error`。

报告对象：
```json
{"id":1,"instance_id":1,"instance_name":"prod-pg","start_ts":"...","end_ts":"...",
 "status":"done","provider":"cloud","model":"gpt-4o-mini","progress":100,
 "log_meta":{"enabled":true,"start":"...","end":"...","lines":12,
             "levels":{"ERROR":5,"WARN":7},"top_codes":[{"code":"ORA-00600","count":3}],
             "error":null},
 "result":{"conclusion":"行锁等待","severity":"high",
   "evidence":[{"ts":"2026-11-10T07:36:50Z","type":"blocking",
                "detail":"会话 12345 被 12340 阻塞","session_id":"12345"}],
   "suggestions":["提交长事务"],
   "input":{"instance":{},"range":{},"metrics":[],"top_waits":[],"long_running":[],"blocked_sessions":[],
            "logs":{"range":{},"total":500,"matched":12,"levels":{},"top_codes":[],"samples":[]}}},
 "error":null,"created_at":"...","finished_at":"..."}
```
`status` ∈ `pending|running|done|failed`；失败时 `error` 给出原因。前端依据 `evidence[].ts` + `session_id` 跳转实例详情回放。

## 6. 设置与数据管理

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/settings` | 全部配置；`ai_api_key` 脱敏为 `******` |
| PUT | `/settings` | 局部更新（`SettingsUpdate`，未知键 422）；采集间隔热更新 |
| GET | `/settings/storage` | `{"database_size_bytes","tables":[{"table","size_bytes"}],"row_counts":{...}}` |
| POST | `/settings/purge` | 立即按保留期清理明细，返回各表删除行数 |
| POST | `/backups` | 生成备份并登记，返回 `{"id","filename","size_bytes","includes_detail","manifest","pruned"}` |
| GET | `/backups` | `{"items":[{"id","filename","size_bytes","includes_detail","kind","created_at"}]}` |
| GET | `/backups/{id}/download` | 下载 `.tar.gz`；不存在或文件丢失返回 404 |
| POST | `/backups/restore?overwrite=false` | 上传 `.tar.gz` 恢复，返回 `{"inserted","manifest","verified","verified_ok","verified_failed"}`；非 `.tar.gz` 或包无效返回 400 |
| DELETE | `/backups/{id}` | 永久删除备份（记录 + 磁盘文件），仅管理员；见下方说明 |

**1.2 备份删除（G3 方案 A）**

- 权限：仅管理员（`current_admin`），只读用户 403「只读用户无权执行该操作」；未登录 401；
- 顺序：先删磁盘文件，再删记录；
- 文件不存在：仍删除记录，返回 200 且 `file_missing=true`；
- 文件删除失败：保留记录，返回 500「备份文件删除失败，记录已保留：<原因>」；
- 记录不存在：404「备份不存在」；
- 越界路径或文件名与记录不一致：400「备份文件路径非法，已拒绝删除」，不删任何文件；
- 成功响应：`{"id","filename","file_deleted":true,"file_missing":false}`；
- 日志：`备份删除 成功 admin=<操作人> id=<备份ID> filename=<文件名> file=deleted|missing`，失败与越界分别记录 `result=file_unlink_failed`、`reason=path_outside_backup_dir`；
- 成功后失效磁盘占用缓存（`settings:storage`），下次进入设置页重新统计备份目录大小。

`PUT /settings` 可更新键同 [数据模型](数据模型.md#24-app_settings)；`sample_interval_s` 范围 5~300，`detail_retention_days` 1~90，`summary_retention_days` 30~1095，`log_retention_days` 1~30（默认 7），`aggregate_bucket_minutes` 5~60；1.3 新增 `ai_include_logs`（bool，AI 诊断关联日志全局开关，默认 false）。

## 7. 健康检查

`GET /api/health` → `{"status":"ok","app":"AI数据库智能运维平台","time":"..."}`（无需认证）。

## 8. 日志采集与检索（1.4）

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| POST | `/api/instances/{id}/logs/collect?max_lines=` | 管理员 | 手动采集；`max_lines` **可省略**（省略时按实例采集行数），范围 1~10000 |
| GET | `/api/instances/{id}/logs?limit=` | 登录用户 | 采集历史（不含 `content`）；实例不存在 404 |
| GET | `/api/logs/{collect_id}` | 登录用户 | 单次采集详情（含 `content`） |
| DELETE | `/api/instances/{instance_id}/logs/{collect_id}` | 管理员 | 删除采集记录并联动删除该批次结构化日志，见下 |
| GET | `/api/logs?instance_id=&start=&end=&level=&q=&cursor=&limit=` | 登录用户 | 结构化日志检索（keyset 分页） |
| POST | `/api/logs/{collect_id}/analyze` | 登录用户 | 对某次采集发起 AI 日志分析 |
| GET | `/api/instances/{id}/logs/settings` | 登录用户 | 采集开关、间隔与**采集行数** |
| PUT | `/api/instances/{id}/logs/settings` | 管理员 | 更新开关/间隔/采集行数（局部更新） |
| POST | `/api/instances/{id}/logs/settings/reset` | 管理员 | 恢复默认：每次采集最近 500 行 |

**采集响应（`LogCollectOut`，201）**

```json
{"id":1,"instance_id":1,"instance_name":"prod-pg","db_type":"postgresql",
 "status":"done","lines":100,"error_kind":null,"error_message":null,
 "created_at":"..."}
```

- 采集失败**不返回 5xx**：`status=failed` + `error_kind` ∈ `auth|permission|network|timeout|version_unsupported|unsupported|driver|config|storage|unknown`，`error_message` 为中文可读原因，并在末尾附「（原始错误：驱动原文）」，便于定位真实的 `ORA-`/`DPI-` 编号；
- 1.4.1：SQL 执行超时（Oracle `DPI-1067`/`ORA-01013`/`ORA-03136`、`asyncio` 等待超时）统一归类为 `timeout`，不再显示为「连接超时」；Oracle 日志采集预算为 建连 10s + 读取 15s/30s，ADR 告警日志按 7 天时间窗读取（驱动级超时自动收窄到 1 天重试）；
- `lines` 为本次入库行数（与 `log_collect_runs.lines` 一致；去重后可能少于拉取行数）；
- 1.4 起采集记录由服务层先落库（`status=running`），结束时统一改为 `done/failed`；响应 `id` 即该批次 ID，日志行 `log_entries.log_collect_id` 指向它。

**采集设置（`GET/PUT .../logs/settings`）**

```json
{"instance_id":1,"enabled":false,"interval_seconds":300,"last_collected_at":null,
 "last_run":null,"filter_lines":500}
```

`PUT` 请求体（字段均可选，局部更新）：`{"enabled","interval_seconds","filter_lines"}`

- `filter_lines` 只允许 `500/1000/5000`（默认 500），其它值 422；
- 1.4 起时段模式已下线：`filter_mode/filter_start/filter_end/filter_reset_at` 字段与数据库列都已删除，提交这些字段会被忽略；
- 未配置过的实例按 500 行返回（升级兼容）；库中残留的非三档历史值按 500 执行。

**删除采集记录（1.4）**

```
DELETE /api/instances/1/logs/12   →  200
{"id":12,"deleted_entries":980,"had_entries":true}
```

- 联动删除 `log_entries WHERE instance_id=$1 AND log_collect_id=$2`，再删记录本身；
- 记录不存在或不属于该实例 → 404（重复删除第二次 404）；只读用户 403；
- 1.4 之前采集的老记录（日志行无批次归属）可删，返回 `deleted_entries=0`、`had_entries=false`；
- 删除不影响 `log_collect_state` 的增量位点。
