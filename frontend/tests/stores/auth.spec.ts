import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'

vi.mock('@/api/auth', () => ({
  authApi: {
    login: vi.fn(),
    logout: vi.fn(),
    me: vi.fn(),
  },
}))

import { authApi } from '@/api/auth'
import { useAuthStore } from '@/stores/auth'
import { getToken, setToken } from '@/api/client'

beforeEach(() => {
  localStorage.clear()
  setActivePinia(createPinia())
  vi.clearAllMocks()
})

describe('auth store', () => {
  it('登录成功后保存 token 与用户名', async () => {
    vi.mocked(authApi.login).mockResolvedValue({
      data: { access_token: 'jwt-1', token_type: 'bearer', username: 'admin' },
    } as never)

    const store = useAuthStore()
    await store.login({ username: 'admin', password: 'admin123' })

    expect(store.token).toBe('jwt-1')
    expect(store.username).toBe('admin')
    expect(store.isAuthenticated).toBe(true)
    expect(getToken()).toBe('jwt-1')
    expect(localStorage.getItem('dbops_username')).toBe('admin')
  })

  it('登录失败不写入 token', async () => {
    vi.mocked(authApi.login).mockRejectedValue(new Error('用户名或密码错误'))
    const store = useAuthStore()
    await expect(store.login({ username: 'admin', password: 'bad' })).rejects.toThrow()
    expect(store.token).toBeNull()
    expect(getToken()).toBeNull()
  })

  it('登出调用接口并清空本地状态', async () => {
    vi.mocked(authApi.logout).mockResolvedValue({ data: { message: 'ok' } } as never)
    setToken('jwt-2')
    localStorage.setItem('dbops_username', 'admin')
    const store = useAuthStore()
    store.restore()
    expect(store.token).toBe('jwt-2')

    await store.logout()
    expect(authApi.logout).toHaveBeenCalled()
    expect(store.token).toBeNull()
    expect(getToken()).toBeNull()
    expect(localStorage.getItem('dbops_username')).toBeNull()
  })

  it('登出接口失败时仍然清理本地会话', async () => {
    vi.mocked(authApi.logout).mockRejectedValue(new Error('network'))
    setToken('jwt-3')
    const store = useAuthStore()
    store.restore()

    await store.logout()
    expect(store.token).toBeNull()
    expect(getToken()).toBeNull()
  })

  it('restore 从 localStorage 恢复会话', () => {
    setToken('jwt-4')
    localStorage.setItem('dbops_username', 'dba')
    const store = useAuthStore()
    store.restore()
    expect(store.token).toBe('jwt-4')
    expect(store.username).toBe('dba')
  })

  it('登录后拉取角色：管理员 isAdmin 为 true', async () => {
    vi.mocked(authApi.login).mockResolvedValue({
      data: { access_token: 'jwt-a', token_type: 'bearer', username: 'admin' },
    } as never)
    vi.mocked(authApi.me).mockResolvedValue({
      data: { username: 'admin', role: 'admin', is_admin: true },
    } as never)

    const store = useAuthStore()
    await store.login({ username: 'admin', password: 'admin123' })

    expect(store.role).toBe('admin')
    expect(store.isAdmin).toBe(true)
    expect(localStorage.getItem('dbops_role')).toBe('admin')
  })

  it('只读用户登录后 isAdmin 为 false', async () => {
    vi.mocked(authApi.login).mockResolvedValue({
      data: { access_token: 'jwt-v', token_type: 'bearer', username: 'viewer' },
    } as never)
    vi.mocked(authApi.me).mockResolvedValue({
      data: { username: 'viewer', role: 'viewer', is_admin: false },
    } as never)

    const store = useAuthStore()
    await store.login({ username: 'viewer', password: 'viewer123' })

    expect(store.role).toBe('viewer')
    expect(store.isAdmin).toBe(false)
  })

  it('restore 从 localStorage 恢复角色，登出时清除', async () => {
    setToken('jwt-5')
    localStorage.setItem('dbops_role', 'viewer')
    vi.mocked(authApi.logout).mockResolvedValue({ data: { message: 'ok' } } as never)
    const store = useAuthStore()
    store.restore()

    expect(store.role).toBe('viewer')
    expect(store.isAdmin).toBe(false)

    await store.logout()
    expect(store.role).toBeNull()
    expect(localStorage.getItem('dbops_role')).toBeNull()
  })

  it('角色接口失败时不影响登录流程', async () => {
    vi.mocked(authApi.login).mockResolvedValue({
      data: { access_token: 'jwt-6', token_type: 'bearer', username: 'admin' },
    } as never)
    vi.mocked(authApi.me).mockRejectedValue(new Error('500'))

    const store = useAuthStore()
    await store.login({ username: 'admin', password: 'admin123' })

    expect(store.token).toBe('jwt-6')
    expect(store.role).toBeNull()
  })
})
