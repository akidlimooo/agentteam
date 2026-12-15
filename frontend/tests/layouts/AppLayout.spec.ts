import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import AppLayout from '@/layouts/AppLayout.vue'
import { useAuthStore } from '@/stores/auth'

const healthMock = vi.hoisted(() => vi.fn())

vi.mock('@/api/system', () => ({
  systemApi: { health: healthMock },
}))

vi.mock('vue-router', () => ({
  useRoute: () => ({ path: '/', query: {}, meta: {}, fullPath: '/' }),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}))

const mountedWrappers: ReturnType<typeof mount>[] = []

function mountLayout(options: { token?: string; role?: string } = {}) {
  localStorage.clear()
  if (options.token !== undefined) localStorage.setItem('dbops_token', options.token)
  if (options.role !== undefined) localStorage.setItem('dbops_role', options.role)

  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore(pinia).restore()
  const wrapper = mount(AppLayout, {
    global: {
      plugins: [ElementPlus, pinia],
      stubs: { RouterView: true, teleport: true },
    },
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

afterEach(() => {
  while (mountedWrappers.length > 0) mountedWrappers.pop()?.unmount()
  healthMock.mockReset()
  localStorage.clear()
})

describe('AppLayout 版本标识', () => {
  it('从 /api/health 展示后端版本，便于确认部署包版本', async () => {
    healthMock.mockResolvedValue({
      data: { status: 'ok', app: 'dbops', version: '2.0.0', frontend: 'index-x.js', time: '' },
    })
    const wrapper = mountLayout({ role: 'admin' })
    await flushPromises()

    expect(healthMock).toHaveBeenCalled()
    expect(wrapper.text()).toContain('v2.0.0')
  })

  it('版本接口失败时不影响页面渲染', async () => {
    healthMock.mockRejectedValue(new Error('network'))
    const wrapper = mountLayout()
    await flushPromises()

    expect(wrapper.text()).toContain('实例管理')
    expect(wrapper.find('.aside-version').exists()).toBe(false)
  })

  it('侧栏只保留资产管理入口，信息汇总已并入资产模块（V1.1）', async () => {
    healthMock.mockResolvedValue({
      data: { status: 'ok', app: 'dbops', version: '1.2.0', frontend: 'index-x.js', time: '' },
    })
    const wrapper = mountLayout()
    await flushPromises()

    expect(wrapper.text()).toContain('资产管理')
    expect(wrapper.text()).not.toContain('信息汇总')
  })
})

describe('AppLayout 顶部布局（v2.4）', () => {
  it('顶部不再提供全局时间栏，时间范围改为各模块页内维护', async () => {
    healthMock.mockResolvedValue({
      data: { status: 'ok', app: 'dbops', version: '2.4.0', frontend: 'index-x.js', time: '' },
    })
    const wrapper = mountLayout()
    await flushPromises()

    expect(wrapper.find('.range-select').exists()).toBe(false)
    expect(wrapper.find('.range-start').exists()).toBe(false)
    expect(wrapper.find('.range-end').exists()).toBe(false)
    // 主题切换与账号入口仍在
    expect(wrapper.text()).toContain('系统设置')
  })
})
