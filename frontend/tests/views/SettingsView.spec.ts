import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElInputNumber, ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import SettingsView from '@/views/SettingsView.vue'
import { settingsApi } from '@/api/settings'
import { useAuthStore } from '@/stores/auth'

const state = vi.hoisted(() => ({
  settings: {} as Record<string, unknown>,
  updatePayloads: [] as Record<string, unknown>[],
  updateImpl: null as null | ((payload: Record<string, unknown>) => Promise<unknown>),
  allImpl: null as null | (() => Promise<unknown>),
  storageReject: false,
  backupsReject: false,
}))

const SERVER_SETTINGS = {
  sample_interval_s: 15,
  detail_retention_days: 7,
  summary_retention_days: 365,
  aggregate_bucket_minutes: 30,
  ai_provider: 'cloud',
  ai_base_url: 'https://api.example.com/v1',
  ai_api_key: '******',
  ai_model: 'gpt-4o-mini',
  ai_local_url: 'http://127.0.0.1:11434',
  ai_local_model: 'qwen2.5:7b',
  ai_mask_sql: true,
  ai_max_sql_chars: 3000,
  ai_max_input_chars: 60000,
  backup_auto_enabled: true,
  backup_keep: 7,
  backup_include_detail: false,
}

vi.mock('@/api/settings', () => ({
  settingsApi: {
    all: vi.fn(async () => {
      if (state.allImpl) return state.allImpl()
      return { data: { ...state.settings } }
    }),
    update: vi.fn(async (payload: Record<string, unknown>) => {
      state.updatePayloads.push(payload)
      if (state.updateImpl) return state.updateImpl(payload)
      return { data: { ...state.settings, ...payload } }
    }),
    storage: vi.fn(async () => {
      if (state.storageReject) throw new Error('storage failed')
      return { data: { database_size_bytes: 1024, tables: [], row_counts: {} } }
    }),
    listBackups: vi.fn(async () => {
      if (state.backupsReject) throw new Error('backups failed')
      return { data: { items: [] } }
    }),
    purge: vi.fn(),
    createBackup: vi.fn(),
    downloadBackup: vi.fn(),
    restoreBackup: vi.fn(),
  },
}))

vi.mock('@/api/auth', () => ({
  authApi: { changePassword: vi.fn() },
  usersApi: {
    list: vi.fn(async () => ({ data: [] })),
    create: vi.fn(),
    update: vi.fn(),
  },
}))

vi.mock('@/api/ai', () => ({
  aiApi: { testProvider: vi.fn(async () => ({ data: { ok: true, message: 'ok' } })) },
}))

const mountedWrappers: ReturnType<typeof mount>[] = []

function mountView(role: 'admin' | 'viewer' = 'admin') {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.token = 'test-token'
  auth.username = 'tester'
  auth.role = role

  const wrapper = mount(SettingsView, {
    global: { plugins: [ElementPlus, pinia] },
    attachTo: document.body,
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

async function clickButton(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((item) => item.text().includes(text))
  expect(button, `未找到按钮：${text}`).toBeTruthy()
  await button!.trigger('click')
  await flushPromises()
  await nextTick()
}

function sampleIntervalInput(wrapper: ReturnType<typeof mount>) {
  return wrapper.findAllComponents(ElInputNumber)[0]
}

beforeEach(() => {
  state.settings = { ...SERVER_SETTINGS }
  state.updatePayloads = []
  state.updateImpl = null
  state.allImpl = null
  state.storageReject = false
  state.backupsReject = false
})

afterEach(() => {
  while (mountedWrappers.length > 0) mountedWrappers.pop()?.unmount()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('SettingsView 系统设置回显与保存', () => {
  it('进入页面即请求设置接口并渲染服务端当前值', async () => {
    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    expect(sampleIntervalInput(wrapper).props('modelValue')).toBe(15)
    expect(wrapper.text()).toContain('系统设置')
  })

  it('保存时提交全部可编辑字段', async () => {
    const wrapper = mountView()
    await flushPromises()

    await clickButton(wrapper, '保存配置')

    expect(state.updatePayloads).toHaveLength(1)
    const payload = state.updatePayloads[0]
    for (const key of Object.keys(SERVER_SETTINGS)) {
      expect(payload, `payload 缺少字段 ${key}`).toHaveProperty(key)
    }
  })

  it('保存成功后表单显示服务端返回的最新值', async () => {
    state.updateImpl = async (payload) => ({
      data: { ...state.settings, ...payload, sample_interval_s: 30 },
    })
    const wrapper = mountView()
    await flushPromises()

    sampleIntervalInput(wrapper).vm.$emit('update:modelValue', 25)
    await nextTick()
    await clickButton(wrapper, '保存配置')
    await flushPromises()
    await nextTick()

    expect(sampleIntervalInput(wrapper).props('modelValue')).toBe(30)
  })

  it('保存失败提示错误且不清空用户输入', async () => {
    const errorSpy = vi.spyOn(ElMessage, 'error')
    state.updateImpl = async () => {
      throw new Error('保存失败')
    }
    const wrapper = mountView()
    await flushPromises()

    sampleIntervalInput(wrapper).vm.$emit('update:modelValue', 42)
    await nextTick()
    await clickButton(wrapper, '保存配置')
    await flushPromises()

    expect(errorSpy).toHaveBeenCalled()
    expect(sampleIntervalInput(wrapper).props('modelValue')).toBe(42)
  })

  it('存储占用与备份列表失败不影响配置区显示', async () => {
    const errorSpy = vi.spyOn(ElMessage, 'error')
    state.storageReject = true
    state.backupsReject = true

    const wrapper = mountView()
    await flushPromises()
    await nextTick()

    expect(sampleIntervalInput(wrapper).props('modelValue')).toBe(15)
    expect(errorSpy).toHaveBeenCalled()
  })

  it('切换设置 Tab 不重复请求设置接口', async () => {
    const wrapper = mountView()
    await flushPromises()
    expect(vi.mocked(settingsApi.all)).toHaveBeenCalledTimes(1)

    const aiTab = wrapper
      .findAll('.el-tabs__item')
      .find((item) => item.text().includes('AI 配置'))
    expect(aiTab, '未找到 AI 配置 Tab').toBeTruthy()
    await aiTab!.trigger('click')
    await flushPromises()

    expect(vi.mocked(settingsApi.all)).toHaveBeenCalledTimes(1)
  })

  it('只读用户看不到保存入口', async () => {
    const wrapper = mountView('viewer')
    await flushPromises()

    const hasSave = wrapper.findAll('button').some((item) => item.text().includes('保存配置'))
    expect(hasSave).toBe(false)
  })
})
