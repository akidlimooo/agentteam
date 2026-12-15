import { beforeEach, describe, expect, it, vi } from 'vitest'
import { AxiosError, type AxiosAdapter, type AxiosResponse } from 'axios'
import {
  apiClient,
  apiErrorMessage,
  getToken,
  setToken,
  setUnauthorizedHandler,
  TOKEN_KEY,
} from '@/api/client'

function mockAdapter(handler: (config: Parameters<AxiosAdapter>[0]) => Partial<AxiosResponse>) {
  const adapter: AxiosAdapter = async (config) => {
    const result = handler(config)
    const status = result.status ?? 200
    const response: AxiosResponse = {
      data: result.data,
      status,
      statusText: result.statusText ?? 'OK',
      headers: result.headers ?? {},
      config,
    }
    if (status >= 400) {
      throw new AxiosError(
        `Request failed with status code ${status}`,
        'ERR_BAD_REQUEST',
        config,
        undefined,
        response,
      )
    }
    return response
  }
  apiClient.defaults.adapter = adapter
}

beforeEach(() => {
  localStorage.clear()
  setUnauthorizedHandler(null)
})

describe('apiClient 拦截器', () => {
  it('自动附加 Bearer Token', async () => {
    setToken('token-abc')
    let authorization: unknown = null
    apiClient.defaults.adapter = async (config) => {
      authorization =
        typeof config.headers.get === 'function'
          ? config.headers.get('Authorization')
          : config.headers.Authorization
      return { data: { ok: true }, status: 200, statusText: 'OK', headers: {}, config }
    }
    await apiClient.get('/ping')
    expect(authorization).toBe('Bearer token-abc')
  })

  it('未登录时不附加 Authorization', async () => {
    let authorization: unknown = 'keep'
    apiClient.defaults.adapter = async (config) => {
      authorization =
        typeof config.headers.get === 'function'
          ? config.headers.get('Authorization')
          : config.headers.Authorization
      return { data: {}, status: 200, statusText: 'OK', headers: {}, config }
    }
    await apiClient.get('/ping')
    expect(authorization == null || authorization === undefined).toBe(true)
  })

  it('401 时清理 Token 并回调未授权处理器', async () => {
    setToken('expired')
    const handler = vi.fn()
    setUnauthorizedHandler(handler)
    mockAdapter(() => ({ data: { detail: '未认证' }, status: 401, statusText: 'Unauthorized' }))

    await expect(apiClient.get('/secure')).rejects.toBeTruthy()
    expect(getToken()).toBeNull()
    expect(localStorage.getItem(TOKEN_KEY)).toBeNull()
    expect(handler).toHaveBeenCalledTimes(1)
  })

  it('非 401 错误不清理 Token', async () => {
    setToken('valid')
    const handler = vi.fn()
    setUnauthorizedHandler(handler)
    mockAdapter(() => ({ data: { detail: '实例不存在' }, status: 404, statusText: 'Not Found' }))

    await expect(apiClient.get('/instances/1')).rejects.toBeTruthy()
    expect(getToken()).toBe('valid')
    expect(handler).not.toHaveBeenCalled()
  })
})

describe('apiErrorMessage', () => {
  function axiosErrorWithDetail(detail: unknown, status = 400): AxiosError {
    return new AxiosError('Request failed', 'ERR_BAD_REQUEST', undefined, undefined, {
      data: { detail },
      status,
      statusText: '',
      headers: {},
      config: {} as never,
    })
  }

  it('提取字符串 detail', () => {
    expect(apiErrorMessage(axiosErrorWithDetail('用户名或密码错误', 401))).toBe('用户名或密码错误')
  })

  it('提取校验错误数组的首条信息', () => {
    const error = axiosErrorWithDetail([{ loc: ['body', 'port'], msg: '端口不合法' }], 422)
    expect(apiErrorMessage(error)).toBe('body.port: 端口不合法')
  })

  it('401 无 detail 时给出登录失效提示', () => {
    expect(apiErrorMessage(axiosErrorWithDetail(undefined, 401))).toBe('登录已失效，请重新登录')
  })

  it('普通 Error 返回 message', () => {
    expect(apiErrorMessage(new Error('boom'))).toBe('boom')
  })
})
