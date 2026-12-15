import { describe, expect, it } from 'vitest'
import { evidencePath, pickDrillInstance, type DrillCandidate } from '@/utils/navigation'

describe('evidencePath', () => {
  it('生成实例回放地址并编码时刻', () => {
    const path = evidencePath(3, '2026-11-10T07:36:50Z')
    expect(path).toBe('/instances/3?tab=replay&at=2026-11-10T07%3A36%3A50.000Z')
  })

  it('接受 Date 对象', () => {
    const path = evidencePath('12', new Date('2026-11-10T00:00:00.000Z'))
    expect(path.startsWith('/instances/12?tab=replay&at=')).toBe(true)
    expect(decodeURIComponent(path.split('at=')[1])).toBe('2026-11-10T00:00:00.000Z')
  })
})

const ITEMS: DrillCandidate[] = [
  { id: 1, sessions_active: 5, blocking_sessions: 0, abnormal: false },
  { id: 2, sessions_active: 30, blocking_sessions: 4, abnormal: false },
  { id: 3, sessions_active: 12, blocking_sessions: 1, abnormal: true },
]

describe('pickDrillInstance', () => {
  it('活跃会话下钻选择会话数最多的实例', () => {
    expect(pickDrillInstance('sessions', ITEMS)).toBe(2)
  })

  it('阻塞下钻选择阻塞数最多的实例', () => {
    expect(pickDrillInstance('blocking', ITEMS)).toBe(2)
  })

  it('异常下钻选择第一个异常实例', () => {
    expect(pickDrillInstance('abnormal', ITEMS)).toBe(3)
  })

  it('无阻塞/无异常/无实例时返回 null', () => {
    const healthy: DrillCandidate[] = [
      { id: 1, sessions_active: 1, blocking_sessions: 0, abnormal: false },
    ]
    expect(pickDrillInstance('blocking', healthy)).toBeNull()
    expect(pickDrillInstance('abnormal', healthy)).toBeNull()
    expect(pickDrillInstance('sessions', [])).toBeNull()
  })

  it('会话数并列时保持原有顺序（稳定选择第一个）', () => {
    const tied: DrillCandidate[] = [
      { id: 7, sessions_active: 10, blocking_sessions: 0, abnormal: false },
      { id: 8, sessions_active: 10, blocking_sessions: 0, abnormal: false },
    ]
    expect(pickDrillInstance('sessions', tied)).toBe(7)
  })
})
