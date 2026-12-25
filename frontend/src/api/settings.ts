import { apiClient } from './client'
import { cachedRequest, invalidateRequestCache } from '@/utils/requestCache'

/** 设置相关缓存 key 前缀；保存/清理/备份后失效。 */
const SETTINGS_CACHE = 'settings:'
const STORAGE_TTL_MS = 30_000

export interface PlatformSettings {
  sample_interval_s?: number
  detail_retention_days?: number
  summary_retention_days?: number
  log_retention_days?: number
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
  /** 1.3：AI 诊断关联日志全局开关（默认关闭） */
  ai_include_logs?: boolean
  backup_auto_enabled?: boolean
  backup_keep?: number
  backup_include_detail?: boolean
  [key: string]: unknown
}

export interface StorageTable {
  table: string
  size_bytes: number
}

/** 1.1：备份目录占用（status: ok/missing/error）。 */
export interface StorageBackupUsage {
  path: string
  size_bytes: number
  files: number
  status: 'ok' | 'missing' | 'error' | string
  error: string | null
}

/** 1.1：服务器磁盘容量。 */
export interface StorageDiskUsage {
  path: string
  total_bytes: number
  used_bytes: number
  free_bytes: number
  status: 'ok' | 'error' | string
  error: string | null
}

/** 1.1：分项状态（status: ok/missing/degraded/error）。 */
export interface StorageCheck {
  status: string
  error: string | null
  estimated?: boolean
}

/** 1.2：会话快照分区占用（按天分区）。 */
export interface StoragePartitionItem {
  name: string
  size_bytes: number
}

export interface StoragePartitions {
  table: string
  partitioned: boolean
  items: StoragePartitionItem[]
  total_bytes: number
  latest_day_bytes: number
  status?: string
  error?: string | null
}

export interface StorageUsage {
  database_size_bytes: number
  tables: StorageTable[]
  row_counts: Record<string, number>
  // 1.1 新增分项：旧后端不返回时前端按「未获取」降级显示
  backup?: StorageBackupUsage
  disk?: StorageDiskUsage
  // 1.2 新增：分区占用与按日增估算的可保留天数
  partitions?: StoragePartitions
  retain_days_estimate?: number | null
  checks?: Record<string, StorageCheck>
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
  // 1.2：永久删除备份（记录 + 磁盘文件），仅管理员可用
  deleteBackup: async (id: number) => {
    const response = await apiClient.delete<{
      id: number
      filename: string
      file_deleted: boolean
      file_missing: boolean
    }>(`/backups/${id}`)
    invalidateRequestCache(SETTINGS_CACHE)
    return response
  },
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
