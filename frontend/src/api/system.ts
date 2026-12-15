import { apiClient } from '@/api/client'

export interface HealthInfo {
  status: string
  app: string
  version: string
  frontend: string | null
  time: string
  detail?: HealthDetail
}

export interface HealthDetail {
  uptime_s: number
  event_loop_lag_ms: { avg_ms: number; max_ms: number; samples: number }
  memory_rss_mb: number | null
  db_pool: {
    asyncpg: { size: number; idle: number; max_size: number }
    sqlalchemy: { checked_out: number; checked_in: number; overflow: number }
  }
  storage: {
    buffered_rows: number
    rows_written: number
    write_errors: number
    overflow_events: number
  }
  scheduler: {
    running_tasks: number
    queue_timeouts: number
    last_queue_wait_ms: number
    max_queue_wait_ms: number
    last_status_flush_at: string | null
  }
  errors: { count: number; recent: string[] }
  time: string
}

export const systemApi = {
  health: () => apiClient.get<HealthInfo>('/health'),
}
