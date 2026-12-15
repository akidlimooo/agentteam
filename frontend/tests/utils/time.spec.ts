import { describe, expect, it } from 'vitest'
import {
  alignToStep,
  clampDate,
  formatDateTime,
  formatDuration,
  formatSeconds,
  formatTime,
  isPresetRange,
  resolveRange,
} from '@/utils/time'

const NOW = new Date('2026-11-10T12:00:00+08:00')

function localParts(date: Date): [number, number, number, number] {
  return [date.getFullYear(), date.getMonth() + 1, date.getDate(), date.getHours()]
}

describe('resolveRange', () => {
  it('今天为本地当日 0 点至当前时间', () => {
    const { start, end } = resolveRange('today', null, null, NOW)
    expect(localParts(start)).toEqual([2026, 11, 10, 0])
    expect(end.getTime()).toBe(NOW.getTime())
  })

  it('昨天/前前为对应自然日整日', () => {
    const yesterday = resolveRange('yesterday', null, null, NOW)
    expect(localParts(yesterday.start)).toEqual([2026, 11, 9, 0])
    expect(localParts(yesterday.end)).toEqual([2026, 11, 10, 0])

    const beforeYesterday = resolveRange('beforeYesterday', null, null, NOW)
    expect(localParts(beforeYesterday.start)).toEqual([2026, 11, 8, 0])
    expect(localParts(beforeYesterday.end)).toEqual([2026, 11, 9, 0])
  })

  it('近七天包含今天，起点为 6 天前 0 点', () => {
    const { start, end } = resolveRange('7d', null, null, NOW)
    expect(localParts(start)).toEqual([2026, 11, 4, 0])
    expect(end.getTime()).toBe(NOW.getTime())
  })

  it('相对窗口以当前时间为终点向前推算', () => {
    const expectations: [Parameters<typeof resolveRange>[0], number][] = [
      ['10s', 10],
      ['1m', 60],
      ['10m', 600],
      ['1h', 3600],
    ]
    for (const [key, seconds] of expectations) {
      const { start, end } = resolveRange(key, null, null, NOW)
      expect(end.getTime()).toBe(NOW.getTime())
      expect(end.getTime() - start.getTime()).toBe(seconds * 1000)
    }
  })

  it('相对窗口可跨越自然日边界', () => {
    const midnight = new Date('2026-11-11T00:00:05+08:00')
    const { start } = resolveRange('10s', null, null, midnight)
    expect(start.getTime()).toBe(midnight.getTime() - 10_000)
    expect(localParts(start)).toEqual([2026, 11, 10, 23])
  })

  it('昨天边界可跨月', () => {
    const monthStart = new Date('2026-12-01T08:00:00+08:00')
    const { start, end } = resolveRange('yesterday', null, null, monthStart)
    expect(localParts(start)).toEqual([2026, 11, 30, 0])
    expect(localParts(end)).toEqual([2026, 12, 1, 0])
  })

  it('昨天边界可跨年', () => {
    const yearStart = new Date('2027-01-01T08:00:00+08:00')
    const { start, end } = resolveRange('yesterday', null, null, yearStart)
    expect(localParts(start)).toEqual([2026, 12, 31, 0])
    expect(localParts(end)).toEqual([2027, 1, 1, 0])
  })

  it('自定义范围使用给定起止时间', () => {
    const start = '2026-11-10T00:00:00Z'
    const end = '2026-11-10T01:00:00Z'
    const result = resolveRange('custom', start, end, NOW)
    expect(result.start.toISOString()).toBe(new Date(start).toISOString())
    expect(result.end.toISOString()).toBe(new Date(end).toISOString())
  })

  it('自定义范围起止颠倒时自动交换', () => {
    const result = resolveRange(
      'custom',
      '2026-11-10T02:00:00Z',
      '2026-11-10T01:00:00Z',
      NOW,
    )
    expect(result.start.toISOString()).toBe('2026-11-10T01:00:00.000Z')
    expect(result.end.toISOString()).toBe('2026-11-10T02:00:00.000Z')
  })

  it('非法自定义时间回退到最近 1 小时', () => {
    const result = resolveRange('custom', 'not-a-date', 'also-bad', NOW)
    expect(result.end.getTime()).toBe(NOW.getTime())
    expect(result.end.getTime() - result.start.getTime()).toBe(3600_000)
  })
})

describe('isPresetRange', () => {
  it('接受八个快捷项，不包括自定义', () => {
    for (const key of ['10s', '1m', '10m', '1h', 'today', 'yesterday',
      'beforeYesterday', '7d']) {
      expect(isPresetRange(key)).toBe(true)
    }
    expect(isPresetRange('15m')).toBe(false)
    expect(isPresetRange('custom')).toBe(false)
  })
})

describe('alignToStep', () => {
  it('向下对齐到 5 秒', () => {
    const aligned = alignToStep('2026-11-10T12:00:07.900Z', 5)
    expect(aligned.toISOString()).toBe('2026-11-10T12:00:05.000Z')
  })

  it('已对齐的时间不变', () => {
    const aligned = alignToStep('2026-11-10T12:00:10.000Z', 5)
    expect(aligned.toISOString()).toBe('2026-11-10T12:00:10.000Z')
  })
})

describe('clampDate', () => {
  const start = new Date('2026-11-10T00:00:00Z')
  const end = new Date('2026-11-10T01:00:00Z')

  it('限制在区间内', () => {
    expect(clampDate(new Date('2026-11-09T23:00:00Z'), start, end).getTime()).toBe(start.getTime())
    expect(clampDate(new Date('2026-11-10T02:00:00Z'), start, end).getTime()).toBe(end.getTime())
    const middle = new Date('2026-11-10T00:30:00Z')
    expect(clampDate(middle, start, end).getTime()).toBe(middle.getTime())
  })
})

describe('格式化函数', () => {
  it('formatDuration 覆盖 ms/s/m/h/d', () => {
    expect(formatDuration(500)).toBe('500ms')
    expect(formatDuration(5200)).toBe('5.2s')
    expect(formatDuration(125_000)).toBe('2.1m')
    expect(formatDuration(3_600_000)).toBe('1.0h')
    expect(formatDuration(90_000_000)).toBe('1.0d')
    expect(formatDuration(null)).toBe('-')
  })

  it('formatSeconds 基于秒换算', () => {
    expect(formatSeconds(5)).toBe('5.0s')
    expect(formatSeconds(null)).toBe('-')
  })

  it('formatDateTime / formatTime 输出补零', () => {
    const date = new Date(2026, 10, 10, 9, 5, 3)
    expect(formatDateTime(date)).toBe('2026-11-10 09:05:03')
    expect(formatTime(date)).toBe('09:05:03')
    expect(formatDateTime(null)).toBe('-')
  })
})
