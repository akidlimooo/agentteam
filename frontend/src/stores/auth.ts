import { defineStore } from 'pinia'
import { authApi, type LoginPayload } from '@/api/auth'
import { setToken } from '@/api/client'

export type Role = 'admin' | 'viewer'

export interface AuthState {
  token: string | null
  username: string | null
  role: Role | null
}

export const useAuthStore = defineStore('auth', {
  state: (): AuthState => ({ token: null, username: null, role: null }),
  getters: {
    isAuthenticated: (state) => Boolean(state.token),
    // 仅管理员可见写操作入口；后端仍会强制校验，前端隐藏只影响体验
    isAdmin: (state) => state.role === 'admin',
  },
  actions: {
    restore() {
      this.token = localStorage.getItem('dbops_token')
      this.username = localStorage.getItem('dbops_username')
      const role = localStorage.getItem('dbops_role')
      this.role = role === 'admin' || role === 'viewer' ? role : null
    },
    async login(payload: LoginPayload) {
      const { data } = await authApi.login(payload)
      this.token = data.access_token
      this.username = data.username
      setToken(data.access_token)
      localStorage.setItem('dbops_username', data.username)
      await this.refreshRole()
      return data
    },
    async refreshRole() {
      if (!this.token) return
      try {
        const { data } = await authApi.me()
        this.role = data.role === 'admin' ? 'admin' : 'viewer'
        localStorage.setItem('dbops_role', this.role)
      } catch {
        // 角色拉取失败时保持现有值，不阻断页面使用（后端仍有强制校验）
      }
    },
    async logout() {
      try {
        await authApi.logout()
      } catch {
        // 登出接口不可用时仍然清理本地会话
      } finally {
        this.clear()
      }
    },
    clear() {
      this.token = null
      this.username = null
      this.role = null
      setToken(null)
      localStorage.removeItem('dbops_username')
      localStorage.removeItem('dbops_role')
    },
  },
})
