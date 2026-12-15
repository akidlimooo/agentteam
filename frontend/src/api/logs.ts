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

export const logsApi = {
  collect: (instanceId: number, maxLines = 500) =>
    apiClient.post<LogCollect>(`/instances/${instanceId}/logs/collect`, null, {
      params: { max_lines: maxLines },
    }),
  list: (instanceId: number) =>
    apiClient.get<LogCollect[]>(`/instances/${instanceId}/logs`),
  detail: (collectId: number) => apiClient.get<LogDetail>(`/logs/${collectId}`),
  analyze: (collectId: number) => apiClient.post<AiReport>(`/logs/${collectId}/analyze`),
}
