import { apiClient } from './client'
import { cachedRequest, invalidateRequestCache } from '@/utils/requestCache'

/** 报告列表短期缓存 key 前缀；新建/删除后失效。 */
const AI_CACHE = 'ai:'
const LIST_TTL_MS = 10_000

export type ReportStatus = 'pending' | 'running' | 'done' | 'failed'

export type ReportKind = 'diagnosis' | 'log_analysis'

export interface EvidenceItem {
  ts?: string
  type?: string
  detail: string
  session_id?: string | null
  metric?: string | null
  line_no?: number
  log_type?: string
}

export interface ReportResult {
  conclusion: string
  severity: string
  evidence: EvidenceItem[]
  suggestions: string[]
  input?: Record<string, unknown>
}

export interface AiReport {
  id: number
  instance_id: number | null
  instance_name: string | null
  /** v2.9：后端生成的报告名称（实例名_YYYYMMDDHHmmss），缺失时前端回退旧格式 */
  display_name?: string | null
  start_ts: string
  end_ts: string
  status: ReportStatus
  provider: string | null
  model: string | null
  progress: number
  kind: ReportKind
  log_collect_id?: number | null
  result: ReportResult | null
  error: string | null
  created_at: string | null
  finished_at: string | null
}

export interface ProviderTestResult {
  ok: boolean
  message: string
  provider?: string
  reply?: string
}

export const aiApi = {
  create: async (payload: { instance_id: number; start: string; end: string }) => {
    const response = await apiClient.post<AiReport>('/ai/reports', payload)
    invalidateRequestCache(AI_CACHE)
    return response
  },
  list: (limit = 50, offset = 0, kind?: ReportKind) =>
    cachedRequest(
      `${AI_CACHE}list:${limit}:${offset}:${kind ?? ''}`,
      () =>
        apiClient.get<AiReport[]>('/ai/reports', {
          params: { limit, offset, ...(kind ? { kind } : {}) },
        }),
      LIST_TTL_MS,
    ),
  get: (id: number) => apiClient.get<AiReport>(`/ai/reports/${id}`),
  remove: async (id: number) => {
    const response = await apiClient.delete(`/ai/reports/${id}`)
    invalidateRequestCache(AI_CACHE)
    return response
  },
  testProvider: () => apiClient.post<ProviderTestResult>('/ai/test-provider'),
}
