import axios, { type AxiosError, type InternalAxiosRequestConfig } from 'axios'

export const TOKEN_KEY = 'dbops_token'
export const USERNAME_KEY = 'dbops_username'

let unauthorizedHandler: (() => void) | null = null

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler
}

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY)
}

export function setToken(token: string | null): void {
  if (token) {
    localStorage.setItem(TOKEN_KEY, token)
  } else {
    localStorage.removeItem(TOKEN_KEY)
  }
}

export function authHeader(token: string | null = getToken()): Record<string, string> {
  return token ? { Authorization: `Bearer ${token}` } : {}
}

export const apiClient = axios.create({
  baseURL: '/api',
  timeout: 60_000,
})

apiClient.interceptors.request.use((config: InternalAxiosRequestConfig) => {
  const token = getToken()
  if (token) {
    config.headers.set('Authorization', `Bearer ${token}`)
  }
  return config
})

apiClient.interceptors.response.use(
  (response) => response,
  (error: AxiosError) => {
    if (error.response?.status === 401) {
      setToken(null)
      localStorage.removeItem(USERNAME_KEY)
      unauthorizedHandler?.()
    }
    return Promise.reject(error)
  },
)

/** 从后端错误体提取可读信息。 */
export function apiErrorMessage(error: unknown): string {
  if (axios.isAxiosError(error)) {
    const data = error.response?.data as { detail?: unknown } | undefined
    const detail = data?.detail
    if (typeof detail === 'string') return detail
    if (Array.isArray(detail) && detail.length > 0) {
      const first = detail[0] as { msg?: string }
      if (first?.msg) {
        const loc = Array.isArray((first as { loc?: unknown }).loc)
          ? (first as { loc: unknown[] }).loc.join('.')
          : ''
        return loc ? `${loc}: ${first.msg}` : first.msg
      }
    }
    if (error.response?.status === 401) return '登录已失效，请重新登录'
    return error.message
  }
  return error instanceof Error ? error.message : String(error)
}
