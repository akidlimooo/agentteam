import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  cachedRequest,
  dedupeRequest,
  invalidateRequestCache,
  requestCacheSize,
  resetRequestCache,
} from '@/utils/requestCache'

beforeEach(() => {
  resetRequestCache()
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-11-10T12:00:00Z'))
})

afterEach(() => {
  vi.useRealTimers()
  resetRequestCache()
})

describe('requestCache 短期缓存与去重', () => {
  it('TTL 内命中缓存，不重复调用加载器', async () => {
    const loader = vi.fn(async () => 'payload')

    const first = await cachedRequest('k', loader, 10_000)
    vi.advanceTimersByTime(9_000)
    const second = await cachedRequest('k', loader, 10_000)

    expect(first).toBe('payload')
    expect(second).toBe('payload')
    expect(loader).toHaveBeenCalledTimes(1)
  })

  it('过期后重新加载', async () => {
    const loader = vi.fn(async () => ({ n: 1 }))

    await cachedRequest('k', loader, 10_000)
    vi.advanceTimersByTime(10_001)
    await cachedRequest('k', loader, 10_000)

    expect(loader).toHaveBeenCalledTimes(2)
  })

  it('invalidate 前缀失效后立即重取', async () => {
    const loader = vi.fn(async () => 'value')
    await cachedRequest('settings:storage', loader, 30_000)
    await cachedRequest('instances:list', loader, 30_000)
    expect(requestCacheSize()).toBe(2)

    invalidateRequestCache('settings:')
    await cachedRequest('settings:storage', loader, 30_000)

    expect(loader).toHaveBeenCalledTimes(3)
  })

  it('不传前缀时清空全部缓存', async () => {
    const loader = vi.fn(async () => 'value')
    await cachedRequest('a', loader, 10_000)
    await cachedRequest('b', loader, 10_000)

    invalidateRequestCache()

    expect(requestCacheSize()).toBe(0)
  })

  it('并发相同请求只调用一次加载器', async () => {
    let resolveLoader: (value: string) => void = () => undefined
    const loader = vi.fn(
      () =>
        new Promise<string>((resolve) => {
          resolveLoader = resolve
        }),
    )

    const firstPromise = cachedRequest('same', loader, 10_000)
    const secondPromise = cachedRequest('same', loader, 10_000)
    resolveLoader('shared')
    const [first, second] = await Promise.all([firstPromise, secondPromise])

    expect(first).toBe('shared')
    expect(second).toBe('shared')
    expect(loader).toHaveBeenCalledTimes(1)
  })

  it('dedupeRequest 只去重不缓存结果', async () => {
    const loader = vi.fn(async () => 'x')

    await dedupeRequest('d', loader)
    await dedupeRequest('d', loader)

    expect(loader).toHaveBeenCalledTimes(2)
    expect(requestCacheSize()).toBe(0)
  })

  it('加载失败不写缓存，下次仍会重试', async () => {
    const loader = vi.fn().mockRejectedValueOnce(new Error('boom')).mockResolvedValue('ok')

    await expect(cachedRequest('fail', loader, 10_000)).rejects.toThrow('boom')
    await expect(cachedRequest('fail', loader, 10_000)).resolves.toBe('ok')

    expect(loader).toHaveBeenCalledTimes(2)
  })
})
