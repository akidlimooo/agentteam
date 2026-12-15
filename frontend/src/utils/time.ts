/** v2.4：统一时间快捷选项（相对窗口 + 自然日 + 自定义）。 */
export const PRESET_RANGES = [
  '10s',
  '1m',
  '10m',
  '1h',
  'today',
  'yesterday',
  'beforeYesterday',
  '7d',
] as const
export type PresetRangeKey = (typeof PRESET_RANGES)[number]
export type RangeKey = PresetRangeKey | 'custom'

export const RANGE_OPTIONS: { label: string; value: RangeKey }[] = [
  { label: '近10秒', value: '10s' },
  { label: '近1分钟', value: '1m' },
  { label: '近10分钟', value: '10m' },
  { label: '近1小时', value: '1h' },
  { label: '今天', value: 'today' },
  { label: '昨天', value: 'yesterday' },
  { label: '前天', value: 'beforeYesterday' },
  { label: '近七天', value: '7d' },
  { label: '自定义', value: 'custom' },
]

export const PRESET_RANGE_LABELS: Record<PresetRangeKey, string> = {
  '10s': '近10秒',
  '1m': '近1分钟',
  '10m': '近10分钟',
  '1h': '近1小时',
  today: '今天',
  yesterday: '昨天',
  beforeYesterday: '前天',
  '7d': '近七天',
}

/** 相对窗口（滚动窗口）对应的秒数。 */
export const RELATIVE_RANGE_SECONDS: Partial<Record<PresetRangeKey, number>> = {
  '10s': 10,
  '1m': 60,
  '10m': 600,
  '1h': 3600,
}

export function isPresetRange(value: unknown): value is PresetRangeKey {
  return typeof value === 'string' && (PRESET_RANGES as readonly string[]).includes(value)
}

/** 本地时区当天 0 点（可偏移自然日数，负数为往前）。 */
function startOfLocalDay(now: Date, dayOffset = 0): Date {
  return new Date(now.getFullYear(), now.getMonth(), now.getDate() + dayOffset)
}

/** 把预设（自然日口径）或自定义起止时间解析成绝对时间区间。 */
export function resolveRange(
  key: RangeKey,
  start?: string | Date | null,
  end?: string | Date | null,
  now: Date = new Date(),
): { start: Date; end: Date } {
  if (key === 'custom') {
    const startDate = start ? new Date(start) : new Date(now.getTime() - 3600_000)
    const endDate = end ? new Date(end) : now
    if (Number.isNaN(startDate.getTime()) || Number.isNaN(endDate.getTime())) {
      return { start: new Date(now.getTime() - 3600_000), end: now }
    }
    return startDate <= endDate
      ? { start: startDate, end: endDate }
      : { start: endDate, end: startDate }
  }
  if (key === 'today') {
    return { start: startOfLocalDay(now), end: new Date(now) }
  }
  if (key === 'yesterday' || key === 'beforeYesterday') {
    const offset = key === 'yesterday' ? -1 : -2
    return {
      start: startOfLocalDay(now, offset),
      end: startOfLocalDay(now, offset + 1),
    }
  }
  if (key === '7d') {
    // 含今天在内最近 7 个自然日，起点为 6 天前 0 点
    return { start: startOfLocalDay(now, -6), end: new Date(now) }
  }
  // 近10秒 / 近1分钟 / 近10分钟 / 近1小时：以当前时间为结束，往前推对应时长
  const seconds = RELATIVE_RANGE_SECONDS[key] ?? 60
  return { start: new Date(now.getTime() - seconds * 1000), end: new Date(now) }
}

/** 向下对齐到指定步长（秒），用于快照/回放时刻。 */
export function alignToStep(value: string | Date, stepSeconds = 5): Date {
  const date = value instanceof Date ? new Date(value.getTime()) : new Date(value)
  const ms = Math.floor(date.getTime() / (stepSeconds * 1000)) * stepSeconds * 1000
  return new Date(ms)
}

export function toIso(value: string | Date): string {
  return (value instanceof Date ? value : new Date(value)).toISOString()
}

function pad(value: number): string {
  return value < 10 ? `0${value}` : String(value)
}

export function formatDateTime(value?: string | Date | null): string {
  if (!value) return '-'
  const date = value instanceof Date ? value : new Date(value)
  if (Number.isNaN(date.getTime())) return '-'
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

export function formatTime(value?: string | Date | null): string {
  if (!value) return '-'
  const date = value instanceof Date ? value : new Date(value)
  if (Number.isNaN(date.getTime())) return '-'
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

/** 毫秒转可读时长。 */
export function formatDuration(ms?: number | null): string {
  if (ms === null || ms === undefined || Number.isNaN(ms)) return '-'
  const value = Math.max(0, ms)
  if (value < 1000) return `${Math.round(value)}ms`
  const seconds = value / 1000
  if (seconds < 60) return `${seconds.toFixed(1)}s`
  const minutes = seconds / 60
  if (minutes < 60) return `${minutes.toFixed(1)}m`
  const hours = minutes / 60
  if (hours < 24) return `${hours.toFixed(1)}h`
  return `${(hours / 24).toFixed(1)}d`
}

/** 秒转可读时长（用于 run_time_s 等）。 */
export function formatSeconds(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds)) return '-'
  return formatDuration(seconds * 1000)
}

export function clampDate(value: Date, start: Date, end: Date): Date {
  if (value < start) return new Date(start.getTime())
  if (value > end) return new Date(end.getTime())
  return value
}
