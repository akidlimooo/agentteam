import { apiClient } from './client'
import { dedupeRequest } from '@/utils/requestCache'

export interface DashboardKpi {
  instances_total: number
  instances_normal: number
  sessions_active: number
  blocking_total: number
  abnormal_instances: number
}

export interface TrendPoint {
  ts: string
  value: number
}

export interface TrendSeriesPoint {
  ts: string
  db_type: string
  value: number
}

export interface SessionTrendResponse {
  start: string
  end: string
  bucket_seconds: number
  points?: TrendPoint[]
  series?: TrendSeriesPoint[]
}

export interface TopWaitItem {
  event_name: string
  wait_class: string
  total_ms: number
  samples: number
  sessions?: number | null
}

export interface TopWaitsResponse {
  items: TopWaitItem[]
}

export interface InstanceHealthItem {
  id: number
  name: string
  db_type: string
  host: string
  port: number
  environment: string
  enabled: boolean
  abnormal: boolean
  sessions_active: number
  blocking_sessions: number
  last_collect_at: string | null
  last_error: string | null
}

export interface InstanceHealthResponse {
  items: InstanceHealthItem[]
}

export type RangeParams = Record<string, string>

export const dashboardApi = {
  kpi: () => apiClient.get<DashboardKpi>('/dashboard/kpi'),
  // 时间范围切换可能触发并发重载，同参数只发一次
  sessionTrend: (params: RangeParams, groupByType = true) =>
    dedupeRequest(`dashboard:trend:${JSON.stringify(params)}:${groupByType}`, () =>
      apiClient.get<SessionTrendResponse>('/dashboard/session-trend', {
        params: { ...params, group_by_type: groupByType },
      }),
    ),
  topWaits: (params: RangeParams, limit = 10) =>
    dedupeRequest(`dashboard:waits:${JSON.stringify(params)}:${limit}`, () =>
      apiClient.get<TopWaitsResponse>('/dashboard/top-waits', {
        params: { ...params, limit },
      }),
    ),
  instanceHealth: () => apiClient.get<InstanceHealthResponse>('/dashboard/instance-health'),
}
