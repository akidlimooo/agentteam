import { apiClient } from './client'
import { cachedRequest, invalidateRequestCache } from '@/utils/requestCache'

/** 设置相关缓存 key 前缀；保存/清理/备份后失效。 */
const SETTINGS_CACHE = 'settings:'
const STORAGE_TTL_MS = 30_000

export interface PlatformSettings {
  sample_interval_s?: number
  detail_retention_days?: number
  summary_retention_days?: number
  aggregate_bucket_minutes?: number
  ai_provider?: 'none' | 'cloud' | 'local' | string
  ai_base_url?: string
  ai_api_key?: string
  ai_model?: string
  ai_local_url?: string
  ai_local_model?: string
  ai_mask_sql?: boolean
  ai_max_sql_chars?: number
  ai_max_input_chars?: number
  backup_auto_enabled?: boolean
  backup_keep?: number
  backup_include_detail?: boolean
  [key: string]: unknown
}

export interface StorageTable {
  table: string
  size_bytes: number
}

export interface StorageUsage {
  database_size_bytes: number
  tables: StorageTable[]
  row_counts: Record<string, number>
}

export interface BackupItem {
  id: number
  filename: string
  size_bytes: number
  includes_detail: boolean
  kind: string
  created_at: string
}

export interface BackupCreateResult {
  id: number
  filename: string
  size_bytes: number
  includes_detail: boolean
  manifest: Record<string, unknown>
  pruned: string[]
}

export interface RestoreVerifiedItem {
  instance_id?: number
  name: string
  ok: boolean
  message: string
}

export interface RestoreResult {
  inserted: Record<string, number>
  manifest: Record<string, unknown>
  verified: RestoreVerifiedItem[]
  verified_ok: number
  verified_failed: number
}

export const settingsApi = {
  // 设置值必须每次进入页面读取服务端当前值，不做缓存
  all: () => apiClient.get<PlatformSettings>('/settings'),
  update: async (payload: Partial<PlatformSettings>) => {
    const response = await apiClient.put<PlatformSettings>('/settings', payload)
    invalidateRequestCache(SETTINGS_CACHE)
    return response
  },
  storage: () =>
    cachedRequest(
      `${SETTINGS_CACHE}storage`,
      () => apiClient.get<StorageUsage>('/settings/storage'),
      STORAGE_TTL_MS,
    ),
  purge: async () => {
    const response = await apiClient.post<Record<string, number>>('/settings/purge')
    invalidateRequestCache(SETTINGS_CACHE)
    return response
  },
  listBackups: () => apiClient.get<{ items: BackupItem[] }>('/backups'),
  createBackup: async () => {
    const response = await apiClient.post<BackupCreateResult>('/backups')
    invalidateRequestCache(SETTINGS_CACHE)
    return response
  },
  downloadBackup: (id: number) =>
    apiClient.get<Blob>(`/backups/${id}/download`, { responseType: 'blob' }),
  restoreBackup: async (file: File, overwrite = false) => {
    const form = new FormData()
    form.append('file', file)
    const response = await apiClient.post<RestoreResult>('/backups/restore', form, {
      params: { overwrite },
      headers: { 'Content-Type': 'multipart/form-data' },
    })
    invalidateRequestCache(SETTINGS_CACHE)
    return response
  },
}
