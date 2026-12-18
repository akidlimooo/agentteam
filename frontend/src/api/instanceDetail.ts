import { apiClient } from './client'
import type { RangeParams, TrendPoint } from './dashboard'

export interface SessionRow {
  session_id: string
  db_user?: string | null
  client_addr?: string | null
  status?: string | null
  wait_event?: string | null
  wait_class?: string | null
  wait_ms?: number
  blocking_session_id?: string | null
  run_time_s?: number | null
  sql_text?: string | null
  sql_hash?: number | null
}

export interface SessionsResponse {
  ts: string | null
  count: number
  blocking_total?: number
  snapshot_missing?: boolean
  sql_source_limit?: number | null
  items: SessionRow[]
}

export interface SessionFilters {
  db_user?: string
  client_addr?: string
  wait_class?: string
  wait_event?: string
  status?: string
  search?: string
  at?: string
  start?: string
  end?: string
  limit?: number
}

export interface WaitEventOption {
  event_name: string
  wait_class: string
  samples: number
}

export interface WaitEventsResponse {
  start: string
  end: string
  source: 'detail' | 'summary'
  items: WaitEventOption[]
}

export interface OverviewResponse {
  instance_id: number
  latest: Record<string, number>
  series: Record<string, TrendPoint[]>
  bucket_seconds: number
  start: string
  end: string
}

export interface WaitClassSummary {
  wait_class: string
  total_ms: number
  samples: number
}

export interface WaitTrendPoint {
  ts: string
  wait_class: string
  total_ms: number
}

export interface WaitsResponse {
  start: string
  end: string
  source: 'detail' | 'summary'
  sql_source_limit?: number | null
  top: {
    event_name: string
    wait_class: string
    total_ms: number
    samples: number
    sessions?: number | null
  }[]
  by_class: WaitClassSummary[]
  trend: WaitTrendPoint[]
}

export interface WaitSessionItem {
  ts: string
  session_id: string
  db_user?: string | null
  client_addr?: string | null
  wait_event?: string | null
  wait_class?: string | null
  wait_ms: number
  sql_text?: string | null
  sql_source_limit?: number | null
}

export interface WaitSessionParams {
  start?: string
  end?: string
  event?: string
  page?: number
  page_size?: number
  sort_by?: 'wait_ms' | 'ts'
  sort_order?: 'asc' | 'desc'
}

export interface WaitSessionsResponse {
  start: string
  end: string
  total: number
  page: number
  page_size: number
  sql_source_limit?: number | null
  items: WaitSessionItem[]
}

export interface UnsupportedField {
  field: string
  reason: string
}

export interface SessionSummaryItem {
  sql_text?: string | null
  database_name?: string | null
  /** v2.2：该分组内出现次数最多的等待事件 */
  wait_event?: string | null
  wait_count: number
  avg_wait_ms?: number | null
  max_wait_ms?: number | null
  min_wait_ms?: number | null
  avg_cpu_ms?: number | null
  max_cpu_ms?: number | null
  min_cpu_ms?: number | null
  avg_logical_reads?: number | null
  max_logical_reads?: number | null
  min_logical_reads?: number | null
  avg_physical_reads?: number | null
  max_physical_reads?: number | null
  min_physical_reads?: number | null
  avg_physical_writes?: number | null
  max_physical_writes?: number | null
  min_physical_writes?: number | null
  /** 1.2：下钻用 SQL 指纹；参数化归并时为 null（只能按时间窗 + 数据库下钻） */
  sql_hash?: number | null
  /** 1.2：该分组在窗口内的最早/最晚采样时刻（ISO） */
  first_ts?: string | null
  last_ts?: string | null
}

export interface SessionSummaryParams {
  start?: string
  end?: string
  page?: number
  page_size?: number
  sort_by?: string
  sort_order?: 'asc' | 'desc'
  db_user?: string
  client_addr?: string
  database_name?: string
  status?: string
  wait_event?: string
  wait_class?: string
  sql_keyword?: string
  /** v2.1：仅看活跃会话（按各数据库自身状态口径） */
  active_only?: boolean
  /** v2.4：是否按参数化 SQL 模板归并；默认 false（按当前 SQL 原样分组） */
  parameterize_sql?: boolean
  /** 1.2：汇总页「仅显示阻塞会话」，与原始页开关共用状态 */
  blocking_only?: boolean
}

export interface SessionSummaryResponse {
  start: string
  end: string
  total: number
  page: number
  page_size: number
  unsupported_fields: UnsupportedField[]
  sql_source_limit?: number | null
  items: SessionSummaryItem[]
}

export interface SessionRawItem {
  ts: string
  session_id: string
  database_name?: string | null
  status?: string | null
  wait_event?: string | null
  wait_resource?: string | null
  wait_ms?: number | null
  cpu_delta_ms?: number | null
  logical_reads_delta?: number | null
  blocker_session_id?: string | null
  blocker_sql?: string | null
  blocked_sessions?: string | null
  sql_text?: string | null
}

export interface SessionRawParams {
  start?: string
  end?: string
  /** v2.1：按快照时刻定位（趋势图点击跳转） */
  at?: string
  /** 与 at 配合：精确命中该时刻的快照 */
  exact?: boolean
  blocking_only?: boolean
  page?: number
  page_size?: number
  sort_by?: 'ts' | 'wait_ms'
  sort_order?: 'asc' | 'desc'
  db_user?: string
  client_addr?: string
  database_name?: string
  status?: string
  wait_event?: string
  wait_class?: string
  sql_keyword?: string
  /** v2.1：仅看活跃会话（按各数据库自身状态口径） */
  active_only?: boolean
  /** 1.2：汇总行下钻的精确 SQL 指纹 */
  sql_hash?: number
}

export interface SessionRawResponse {
  start: string
  end: string
  total: number
  /** 该快照内被阻塞会话数（blocking_session_id 非空） */
  blocking_total?: number
  /** v2.1：该时刻没有对应会话快照 */
  snapshot_missing?: boolean
  page: number
  page_size: number
  unsupported_fields: UnsupportedField[]
  sql_source_limit?: number | null
  items: SessionRawItem[]
}

/** 会话详情抽屉数据：在基础会话行上补充 v1.7 新字段。 */
export interface SessionDrawerData extends SessionRow {
  database_name?: string | null
  cpu_delta_ms?: number | null
  logical_reads_delta?: number | null
  blocker_session_id?: string | null
  blocker_sql?: string | null
  blocked_sessions?: string | null
}

export const instanceDetailApi = {
  overview: (id: number, params: RangeParams) =>
    apiClient.get<OverviewResponse>(`/instances/${id}/overview`, { params }),  sessions: (id: number, params: SessionFilters = {}) =>
    apiClient.get<SessionsResponse>(`/instances/${id}/sessions`, { params }),
  waits: (id: number, params: RangeParams & { event?: string }, limit = 10) =>
    apiClient.get<WaitsResponse>(`/instances/${id}/waits`, { params: { ...params, limit } }),
  waitEvents: (id: number, params: RangeParams & { limit?: number } = {}) =>
    apiClient.get<WaitEventsResponse>(`/instances/${id}/wait-events`, { params }),
  waitSessions: (id: number, params: WaitSessionParams = {}) =>
    apiClient.get<WaitSessionsResponse>(`/instances/${id}/wait-sessions`, { params }),
  sessionSummary: (id: number, params: SessionSummaryParams = {}) =>
    apiClient.get<SessionSummaryResponse>(`/instances/${id}/session-summary`, { params }),
  sessionRaw: (id: number, params: SessionRawParams = {}) =>
    apiClient.get<SessionRawResponse>(`/instances/${id}/session-raw`, { params }),
}
