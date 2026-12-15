export function toIsoTimestamp(value: string | Date): string {
  return (value instanceof Date ? value : new Date(value)).toISOString()
}

/** AI 证据回跳地址：实例详情 · 历史回放 · 指定时刻。 */
export function evidencePath(instanceId: number | string, ts: string | Date): string {
  const at = encodeURIComponent(toIsoTimestamp(ts))
  return `/instances/${instanceId}?tab=replay&at=${at}`
}

export type DrillKind = 'sessions' | 'blocking' | 'abnormal'

export interface DrillCandidate {
  id: number
  sessions_active: number
  blocking_sessions: number
  abnormal: boolean
}

/**
 * 聚合 KPI 下钻实例选择：
 * - sessions：活跃会话数最多的实例；
 * - blocking：阻塞会话数最多的实例，无阻塞实例时返回 null；
 * - abnormal：第一个异常实例，无异常时返回 null。
 */
export function pickDrillInstance(kind: DrillKind, items: DrillCandidate[]): number | null {
  if (items.length === 0) return null
  if (kind === 'sessions') {
    return items.reduce((best, cur) => (cur.sessions_active > best.sessions_active ? cur : best)).id
  }
  if (kind === 'blocking') {
    const blocked = items.filter((item) => item.blocking_sessions > 0)
    if (blocked.length === 0) return null
    return blocked.reduce((best, cur) => (cur.blocking_sessions > best.blocking_sessions ? cur : best)).id
  }
  const abnormal = items.find((item) => item.abnormal)
  return abnormal ? abnormal.id : null
}
