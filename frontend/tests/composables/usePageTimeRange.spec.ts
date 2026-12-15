import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { usePageTimeRange } from '@/composables/usePageTimeRange'

const NOW = new Date('2026-11-10T12:00:00+08:00')

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(NOW)
})

afterEach(() => {
  vi.useRealTimers()
})

function localParts(value: string): [number, number, number, number] {
  const date = new Date(value)
  return [date.getFullYear(), date.getMonth() + 1, date.getDate(), date.getHours()]
}

function spanSeconds(start: string, end: string): number {
  return (new Date(end).getTime() - new Date(start).getTime()) / 1000
}

describe('usePageTimeRange 页面级时间范围', () => {
  it('默认今天，起止为本地当日 0 点至当前时间', () => {
    const { range, params, label } = usePageTimeRange()
    expect(range.key).toBe('today')
    expect(label.value).toBe('今天')
    expect(localParts(params.value.start)).toEqual([2026, 11, 10, 0])
    expect(new Date(params.value.end).getTime()).toBe(NOW.getTime())
  })

  it('四个相对窗口选定后固定起止时间', () => {
    const { range, params, setRange } = usePageTimeRange()
    const cases: [string, number][] = [
      ['10s', 10],
      ['1m', 60],
      ['10m', 600],
      ['1h', 3600],
    ]
    for (const [key, seconds] of cases) {
      setRange(key as never)
      expect(range.key).toBe(key)
      expect(spanSeconds(params.value.start, params.value.end)).toBe(seconds)
      expect(new Date(params.value.end).getTime()).toBe(NOW.getTime())
    }
  })

  it('自然日快捷项按本地日历计算', () => {
    const { params, setRange } = usePageTimeRange()

    setRange('yesterday')
    expect(localParts(params.value.start)).toEqual([2026, 11, 9, 0])
    expect(localParts(params.value.end)).toEqual([2026, 11, 10, 0])

    setRange('7d')
    expect(localParts(params.value.start)).toEqual([2026, 11, 4, 0])
  })

  it('手动修改起止时间自动切自定义，非法区间拒绝写入', () => {
    const { range, params, updateBoundary } = usePageTimeRange()
    expect(updateBoundary('start', '2026-11-10T02:00:00Z')).toBe(true)
    expect(range.key).toBe('custom')
    expect(params.value.start).toBe('2026-11-10T02:00:00.000Z')

    const before = { ...params.value }
    expect(updateBoundary('end', '2026-11-10T01:00:00Z')).toBe(false)
    expect(params.value).toEqual(before)
  })

  it('setValue 接受合法区间并拒绝非法区间', () => {
    const { params, setValue } = usePageTimeRange()
    expect(
      setValue({
        key: 'custom',
        start: '2026-11-10T01:00:00Z',
        end: '2026-11-10T02:00:00Z',
      }),
    ).toBe(true)
    expect(params.value).toEqual({
      start: '2026-11-10T01:00:00.000Z',
      end: '2026-11-10T02:00:00.000Z',
    })

    expect(
      setValue({
        key: 'custom',
        start: '2026-11-10T03:00:00Z',
        end: '2026-11-10T02:00:00Z',
      }),
    ).toBe(false)
    expect(params.value.end).toBe('2026-11-10T02:00:00.000Z')
  })

  it('rangeSeconds 按当前起止计算', () => {
    const { setRange, rangeSeconds, setValue } = usePageTimeRange()
    setRange('10m')
    expect(rangeSeconds()).toBe(600)
    setValue({
      key: 'custom',
      start: '2026-11-10T00:00:00Z',
      end: '2026-11-10T00:00:30Z',
    })
    expect(rangeSeconds()).toBe(30)
  })

  it('不同页面实例互不影响', () => {
    const first = usePageTimeRange()
    const second = usePageTimeRange()
    first.setRange('1h')
    expect(second.range.key).toBe('today')
    expect(spanSeconds(second.params.value.start, second.params.value.end)).not.toBe(3600)
  })
})
