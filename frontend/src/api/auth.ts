import { apiClient } from './client'

export interface LoginPayload {
  username: string
  password: string
}

export interface LoginResponse {
  access_token: string
  token_type: string
  username: string
}

export const authApi = {
  login: (payload: LoginPayload) => apiClient.post<LoginResponse>('/auth/login', payload),
  logout: () => apiClient.post<{ message: string }>('/auth/logout'),
  me: () =>
    apiClient.get<{ username: string; role: 'admin' | 'viewer'; is_admin: boolean }>('/auth/me'),
  changePassword: (payload: { old_password: string; new_password: string }) =>
    apiClient.post<{ message: string }>('/auth/change-password', payload),
}

export interface PlatformUser {
  id: number
  username: string
  role: 'admin' | 'viewer'
  enabled: boolean
  created_at: string | null
}

export const usersApi = {
  list: () => apiClient.get<PlatformUser[]>('/users'),
  create: (payload: { username: string; password: string; role: 'admin' | 'viewer' }) =>
    apiClient.post<PlatformUser>('/users', payload),
  update: (id: number, payload: { enabled?: boolean; password?: string }) =>
    apiClient.patch<PlatformUser>(`/users/${id}`, payload),
}
