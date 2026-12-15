import { computed, reactive } from 'vue'
import { PRESET_RANGE_LABELS, resolveRange, type RangeKey } from '@/utils/time'

export interface PageTimeRange {
  key: RangeKey
  start: string
  end: string
}

function buildRange(key: RangeKey): PageTimeRange {
  const { start, end } = resolveRange(key)
  return { key, start: start.toISOString(), end: end.toISOString() }
}

/**
 * v2.4：页面级时间范围（各模块独立，互不同步）。
 * - 默认今天，选择快捷项时立即固定起止时间；
 * - 手动修改起止时间自动切「自定义」，非法区间拒绝写入；
 * - 不依赖全局 Pinia store，切换页面不改变其他页面的时间。
 */
export function usePageTimeRange(defaultKey: RangeKey = 'today') {
  const range = reactive<PageTimeRange>(buildRange(defaultKey))

  const params = computed(() => ({ start: range.start, end: range.end }))

  const label = computed(() =>
    range.key === 'custom' ? '自定义' : (PRESET_RANGE_LABELS[range.key] ?? '今天'),
  )

  /** 接收时间栏组件的新值（组件已校验非法区间）。 */
  function setValue(next: PageTimeRange): boolean {
    const start = new Date(next.start)
    const end = new Date(next.end)
    if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) return false
    if (start.getTime() >= end.getTime()) return false
    range.key = next.key
    range.start = start.toISOString()
    range.end = end.toISOString()
    return true
  }

  function setRange(key: RangeKey): void {
    const { start, end } = resolveRange(key)
    range.key = key
    range.start = start.toISOString()
    range.end = end.toISOString()
  }

  /** 手动修改开始或结束时间：自动切「自定义」，非法时拒绝并返回 false。 */
  function updateBoundary(which: 'start' | 'end', boundary: string | Date | null): boolean {
    if (!boundary) return false
    const next = new Date(boundary)
    if (Number.isNaN(next.getTime())) return false
    const start = which === 'start' ? next : new Date(range.start)
    const end = which === 'end' ? next : new Date(range.end)
    if (start.getTime() >= end.getTime()) return false
    range.key = 'custom'
    range.start = start.toISOString()
    range.end = end.toISOString()
    return true
  }

  function rangeSeconds(): number {
    return Math.max(
      1,
      Math.round((new Date(range.end).getTime() - new Date(range.start).getTime()) / 1000),
    )
  }

  return { range, params, label, setValue, setRange, updateBoundary, rangeSeconds }
}
