import { apiClient } from '@/api/client'
import type { AiReport } from '@/api/ai'

export interface LogCollect {
  id: number
  instance_id: number
  instance_name?: string | null
  db_type?: string | null
  status: 'done' | 'failed'
  lines: number
  error_kind?: string | null
  error_message?: string | null
  created_at?: string | null
}

export interface LogDetail extends LogCollect {
  content: string
}

export interface LogEntry {
  id: number
  instance_id: number
  ts: string
  level: string
  error_code?: string | null
  source: string
  message: string
}

export interface LogSearchParams {
  instance_id: number
  start?: string
  end?: string
  level?: string
  q?: string
  cursor?: string | null
  limit?: number
}

export interface LogSearchResult {
  items: LogEntry[]
  next_cursor: string | null
  total_estimate: number
}

export interface LogCollectRun {
  status: string
  lines: number
  error_kind?: string | null
  error_message?: string | null
  started_at?: string | null
  finished_at?: string | null
}

export interface LogCollectSettings {
  instance_id: number
  enabled: boolean
  interval_seconds: number
  last_collected_at?: string | null
  last_run?: LogCollectRun | null
  /** 1.4：每次采集的日志行数（500/1000/5000，默认 500） */
  filter_lines: number
}

export interface LogSettingsUpdate {
  enabled?: boolean
  interval_seconds?: number
  filter_lines?: number
}

/** 1.4：删除采集记录的结果（含联动删除的结构化日志行数） */
export interface LogDeleteResult {
  id: number
  deleted_entries: number
  had_entries: boolean
}

export const logsApi = {
  /** 手动采集：maxLines 为本次请求的行数（不传则按实例配置） */
  collect: (instanceId: number, maxLines?: number) =>
    apiClient.post<LogCollect>(`/instances/${instanceId}/logs/collect`, null, {
      params: maxLines ? { max_lines: maxLines } : {},
    }),
  list: (instanceId: number) =>
    apiClient.get<LogCollect[]>(`/instances/${instanceId}/logs`),
  detail: (collectId: number) => apiClient.get<LogDetail>(`/logs/${collectId}`),
  /** 删除采集记录（管理员）：同时删除该批次入库的结构化日志 */
  remove: (instanceId: number, collectId: number) =>
    apiClient.delete<LogDeleteResult>(`/instances/${instanceId}/logs/${collectId}`),
  analyze: (collectId: number) => apiClient.post<AiReport>(`/logs/${collectId}/analyze`),
  search: (params: LogSearchParams) => apiClient.get<LogSearchResult>('/logs', { params }),
  getSettings: (instanceId: number) =>
    apiClient.get<LogCollectSettings>(`/instances/${instanceId}/logs/settings`),
  updateSettings: (instanceId: number, payload: LogSettingsUpdate) =>
    apiClient.put<LogCollectSettings>(`/instances/${instanceId}/logs/settings`, payload),
  resetSettings: (instanceId: number) =>
    apiClient.post<LogCollectSettings>(`/instances/${instanceId}/logs/settings/reset`),
}
