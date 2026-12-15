import { apiClient } from './client'
import { cachedRequest, invalidateRequestCache } from '@/utils/requestCache'

export type DbType = 'oracle' | 'mysql' | 'postgresql' | 'sqlserver'

/** 实例列表短期缓存 key 前缀，增删改后统一失效。 */
const INSTANCES_CACHE = 'instances:'
const LIST_TTL_MS = 10_000

export const DB_TYPES: { label: string; value: DbType }[] = [
  { label: 'Oracle', value: 'oracle' },
  { label: 'MySQL', value: 'mysql' },
  { label: 'PostgreSQL', value: 'postgresql' },
  { label: 'SQL Server', value: 'sqlserver' },
]

/** 各数据库类型的默认监听端口 */
export const DEFAULT_PORTS: Record<DbType, number> = {
  oracle: 1521,
  mysql: 3306,
  postgresql: 5432,
  sqlserver: 1433,
}

export function defaultPortFor(dbType: string): number | undefined {
  return DEFAULT_PORTS[dbType as DbType]
}

export interface Instance {
  id: number
  name: string
  db_type: DbType | string
  host: string
  port: number
  database_name: string | null
  username: string
  // v1.2：业务系统 / 备注（可空）
  business_system?: string | null
  remark?: string | null
  environment: string
  environment_deprecated?: boolean
  enabled: boolean
  // v2.5：实例级采样间隔（为空表示沿用全局）
  sample_interval_s?: number | null
  created_at?: string | null
  updated_at?: string | null
  last_collect_at?: string | null
  last_success_at?: string | null
  last_error?: string | null
  consecutive_failures?: number
  current_interval_s?: number
  total_collections?: number
  total_failures?: number
  abnormal?: boolean
  sessions_active?: number
  blocking_sessions?: number
  // v2.4：最近一次采集分阶段耗时与跳 tick 观测
  last_queue_ms?: number | null
  last_connect_ms?: number | null
  last_collect_ms?: number | null
  last_stage_timings?: Record<string, number> | null
  skipped_ticks?: number
}

export interface InstancePayload {
  name: string
  db_type: DbType | string
  host: string
  port: number
  database_name?: string | null
  username: string
  password?: string
  business_system?: string | null
  remark?: string | null
  environment: string
  enabled: boolean
  sample_interval_s?: number | null
}

export interface ConnectionTestPayload {
  db_type: DbType | string
  host: string
  port: number
  database_name?: string | null
  username: string
  password?: string
}

export interface ConnectionTestResult {
  ok: boolean
  message: string
  version?: string | null
  error_kind?: string | null
}

export interface CollectResult {
  message: string
  sessions: number
  waits: number
  metrics: number
  ts: string
}

export const instancesApi = {
  list: () =>
    cachedRequest(
      `${INSTANCES_CACHE}list`,
      () => apiClient.get<Instance[]>('/instances'),
      LIST_TTL_MS,
    ),
  get: (id: number) => apiClient.get<Instance>(`/instances/${id}`),
  create: async (payload: InstancePayload) => {
    const response = await apiClient.post<Instance>('/instances', payload)
    invalidateRequestCache(INSTANCES_CACHE)
    return response
  },
  update: async (id: number, payload: Partial<InstancePayload>) => {
    const response = await apiClient.put<Instance>(`/instances/${id}`, payload)
    invalidateRequestCache(INSTANCES_CACHE)
    return response
  },
  remove: async (id: number) => {
    const response = await apiClient.delete(`/instances/${id}`)
    invalidateRequestCache(INSTANCES_CACHE)
    return response
  },
  setEnabled: async (id: number, enabled: boolean) => {
    const response = await apiClient.put<Instance>(`/instances/${id}/enabled`, { enabled })
    invalidateRequestCache(INSTANCES_CACHE)
    return response
  },
  testConnection: (payload: ConnectionTestPayload) =>
    apiClient.post<ConnectionTestResult>('/instances/test-connection', payload),
  testSaved: (id: number) =>
    apiClient.post<ConnectionTestResult>(`/instances/${id}/test-connection`),
  collect: (id: number) => apiClient.post<CollectResult>(`/instances/${id}/collect`),
}
