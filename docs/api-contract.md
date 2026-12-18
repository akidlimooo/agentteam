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
| POST | `/reports` | 发起诊断，202，body `{"instance_id","start","end"}`；未配置模型返回 400，实例不存在 404 |
| GET | `/reports?limit=&offset=` | 报告数组（`limit` 1~200，默认 50；不含 `result.input`） |
| GET | `/reports/{id}` | 报告详情 |
| DELETE | `/reports/{id}` | 删除报告，204；不存在 404 |
| POST | `/test-provider` | 模型连通性测试，返回 `{"ok","message","provider","reply"}` |

报告对象：
```json
{"id":1,"instance_id":1,"instance_name":"prod-pg","start_ts":"...","end_ts":"...",
 "status":"done","provider":"cloud","model":"gpt-4o-mini","progress":100,
 "result":{"conclusion":"行锁等待","severity":"high",
   "evidence":[{"ts":"2026-11-10T07:36:50Z","type":"blocking",
                "detail":"会话 12345 被 12340 阻塞","session_id":"12345"}],
   "suggestions":["提交长事务"],
   "input":{"instance":{},"range":{},"metrics":[],"top_waits":[],"long_running":[],"blocked_sessions":[]}},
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

`PUT /settings` 可更新键同 [数据模型](数据模型.md#24-app_settings)；`sample_interval_s` 范围 5~300，`detail_retention_days` 1~90，`summary_retention_days` 30~1095，`aggregate_bucket_minutes` 5~60。

## 7. 健康检查

`GET /api/health` → `{"status":"ok","app":"AI数据库智能运维平台","time":"..."}`（无需认证）。
