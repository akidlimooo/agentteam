/**
 * v2.4：前端短期请求缓存 + 并发去重。
 *
 * - 幂等 GET 可在 TTL 内命中缓存，避免切页/切换 Tab 重复打接口；
 * - 同一 key 的并发请求只发一次（inflight 合并）；
 * - 写操作后调用 `invalidateRequestCache(prefix)` 主动失效，保证数据不过期失真；
 * - 不改动接口契约，返回的仍是调用方原本的 Promise 结果。
 */

export const DEFAULT_TTL_MS = 15_000

interface CacheEntry {
  value: unknown
  expiresAt: number
}

const cache = new Map<string, CacheEntry>()
const inflight = new Map<string, Promise<unknown>>()

export function cachedRequest<T>(
  key: string,
  loader: () => Promise<T>,
  ttlMs: number = DEFAULT_TTL_MS,
): Promise<T> {
  const now = Date.now()
  const hit = cache.get(key)
  if (hit && hit.expiresAt > now) {
    return Promise.resolve(hit.value as T)
  }

  const pending = inflight.get(key)
  if (pending) return pending as Promise<T>

  const promise = loader()
    .then((value) => {
      if (ttlMs > 0) {
        cache.set(key, { value, expiresAt: Date.now() + ttlMs })
      }
      inflight.delete(key)
      return value
    })
    .catch((error) => {
      inflight.delete(key)
      throw error
    })

  inflight.set(key, promise)
  return promise
}

/** 仅做并发去重、不做结果缓存（用于需要实时性的接口）。 */
export function dedupeRequest<T>(key: string, loader: () => Promise<T>): Promise<T> {
  return cachedRequest(key, loader, 0)
}

/** 按 key 前缀失效；不传前缀则清空全部缓存。 */
export function invalidateRequestCache(prefix?: string): void {
  if (!prefix) {
    cache.clear()
    return
  }
  for (const key of [...cache.keys()]) {
    if (key.startsWith(prefix)) cache.delete(key)
  }
}

/** 测试与退出登录时彻底清理缓存与并发记录。 */
export function resetRequestCache(): void {
  cache.clear()
  inflight.clear()
}

export function requestCacheSize(): number {
  return cache.size
}
