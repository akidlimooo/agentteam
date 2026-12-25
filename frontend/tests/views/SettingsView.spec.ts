import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElInputNumber, ElMessage, ElMessageBox } from 'element-plus'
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
  storageData: null as null | Record<string, unknown>,
  backupsReject: false,
  backupItems: [] as Record<string, unknown>[],
  deleteCalls: [] as number[],
  deleteImpl: null as null | ((id: number) => Promise<unknown>),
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
  ai_include_logs: false,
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
      if (state.storageData) return { data: state.storageData }
      return { data: { database_size_bytes: 1024, tables: [], row_counts: {} } }
    }),
    listBackups: vi.fn(async () => {
      if (state.backupsReject) throw new Error('backups failed')
      return { data: { items: state.backupItems } }
    }),
    deleteBackup: vi.fn(async (id: number) => {
      state.deleteCalls.push(id)
      if (state.deleteImpl) return state.deleteImpl(id)
      return { data: { id, filename: 'f.tar.gz', file_deleted: true, file_missing: false } }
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
  state.storageData = null
  state.backupsReject = false
  state.backupItems = []
  state.deleteCalls = []
  state.deleteImpl = null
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

  // ---- 1.3 P6：诊断关联日志全局开关 ----
  it('展示诊断关联日志开关并说明不落库', async () => {
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-test="ai-include-logs"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('不落库')
    expect(wrapper.text()).toContain('最多 500 行')
  })

  it('开启诊断关联日志后保存提交 ai_include_logs=true', async () => {
    const wrapper = mountView()
    await flushPromises()

    await wrapper.find('[data-test="ai-include-logs"]').find('input').setValue(true)
    await flushPromises()
    await clickButton(wrapper, '保存配置')

    expect(state.updatePayloads.at(-1)).toMatchObject({ ai_include_logs: true })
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

async function openStorageTab(wrapper: ReturnType<typeof mount>) {
  const tab = wrapper
    .findAll('.el-tabs__item')
    .find((item) => item.text().includes('备份与存储'))
  expect(tab, '未找到备份与存储 Tab').toBeTruthy()
  await tab!.trigger('click')
  await flushPromises()
  await nextTick()
}

describe('SettingsView 磁盘占用分项展示（1.1 T3）', () => {
  it('正常展示数据库表、备份目录、服务器磁盘三项', async () => {
    state.storageData = {
      database_size_bytes: 2048,
      tables: [{ table: 'metrics', size_bytes: 2048 }],
      row_counts: { metrics: 12 },
      backup: { path: 'D:/data/backups', size_bytes: 1048576, files: 3, status: 'ok', error: null },
      disk: {
        path: 'D:/data',
        total_bytes: 10 * 1024 ** 3,
        used_bytes: 6 * 1024 ** 3,
        free_bytes: 4 * 1024 ** 3,
        status: 'ok',
        error: null,
      },
    }
    const wrapper = mountView()
    await flushPromises()
    await openStorageTab(wrapper)

    const text = wrapper.text()
    expect(text).toContain('数据库表占用')
    expect(text).toContain('2.0 KB')
    expect(text).toContain('备份目录占用')
    expect(text).toContain('1.0 MB')
    expect(text).toContain('服务器磁盘')
    expect(text).toContain('10.0 GB')
    expect(text).toContain('正常')
  })

  it('展示会话快照分区占用与按日增可保留天数', async () => {
    state.storageData = {
      database_size_bytes: 4096,
      tables: [{ table: 'session_snapshots', size_bytes: 4096 }],
      row_counts: { session_snapshots: 10 },
      backup: { path: 'D:/data/backups', size_bytes: 0, files: 0, status: 'ok', error: null },
      disk: {
        path: 'D:/data',
        total_bytes: 10 * 1024 ** 3,
        used_bytes: 6 * 1024 ** 3,
        free_bytes: 4 * 1024 ** 3,
        status: 'ok',
        error: null,
      },
      partitions: {
        table: 'session_snapshots',
        partitioned: true,
        total_bytes: 3 * 1024 ** 3,
        latest_day_bytes: 100 * 1024 ** 2,
        items: [
          { name: 'session_snapshots_p20261219', size_bytes: 1024 ** 3 },
          { name: 'session_snapshots_p20261220', size_bytes: 1024 ** 3 },
          { name: 'session_snapshots_p20261221', size_bytes: 1024 ** 3 },
        ],
      },
      retain_days_estimate: 30,
    }
    const wrapper = mountView()
    await flushPromises()
    await openStorageTab(wrapper)

    const panel = wrapper.findAll('section').find((item) => item.text().includes('磁盘占用'))
    expect(panel, '未找到磁盘占用区块').toBeTruthy()
    const text = panel!.text()
    expect(text).toContain('快照分区占用')
    expect(text).toContain('3 个分区 / 3.0 GB')
    expect(text).toContain('约 30 天')
  })

  it('未分区时提示待迁移而不是留空', async () => {
    state.storageData = {
      database_size_bytes: 1024,
      tables: [{ table: 'session_snapshots', size_bytes: 1024 }],
      row_counts: { session_snapshots: 2 },
      backup: { path: 'D:/data/backups', size_bytes: 0, files: 0, status: 'ok', error: null },
      disk: {
        path: 'D:/data',
        total_bytes: 1024 ** 3,
        used_bytes: 0,
        free_bytes: 1024 ** 3,
        status: 'ok',
        error: null,
      },
      partitions: {
        table: 'session_snapshots',
        partitioned: false,
        total_bytes: 0,
        latest_day_bytes: 0,
        items: [],
      },
      retain_days_estimate: null,
    }
    const wrapper = mountView()
    await flushPromises()
    await openStorageTab(wrapper)

    const panel = wrapper.findAll('section').find((item) => item.text().includes('磁盘占用'))
    const text = panel!.text()
    expect(text).toContain('未分区（待迁移）')
    expect(text).toContain('按日增可保留')
  })

  it('数值为 0 时显示 0 B 而不是 no data', async () => {
    state.storageData = {
      database_size_bytes: 0,
      tables: [{ table: 'metrics', size_bytes: 0 }],
      row_counts: { metrics: 0 },
      backup: { path: 'D:/data/backups', size_bytes: 0, files: 0, status: 'ok', error: null },
      disk: {
        path: 'D:/data',
        total_bytes: 0,
        used_bytes: 0,
        free_bytes: 0,
        status: 'ok',
        error: null,
      },
    }
    const wrapper = mountView()
    await flushPromises()
    await openStorageTab(wrapper)

    // 只看磁盘占用区块：0 值必须显示 0 B，不能退化成 no data 空态
    const panel = wrapper.findAll('section').find((item) => item.text().includes('磁盘占用'))
    expect(panel, '未找到磁盘占用区块').toBeTruthy()
    const text = panel!.text()
    expect(text).toContain('0 B')
    expect(text.toLowerCase()).not.toContain('no data')
  })

  it('备份目录失败只显示该项原因，其余数值正常', async () => {
    state.storageData = {
      database_size_bytes: 2048,
      tables: [{ table: 'metrics', size_bytes: 2048 }],
      row_counts: { metrics: 12 },
      backup: { path: 'D:/data/backups', size_bytes: 0, files: 0, status: 'error', error: '拒绝访问' },
      disk: {
        path: 'D:/data',
        total_bytes: 10 * 1024 ** 3,
        used_bytes: 6 * 1024 ** 3,
        free_bytes: 4 * 1024 ** 3,
        status: 'ok',
        error: null,
      },
    }
    const wrapper = mountView()
    await flushPromises()
    await openStorageTab(wrapper)

    const text = wrapper.text()
    expect(text).toContain('拒绝访问')
    expect(text).toContain('2.0 KB')
    expect(text).toContain('10.0 GB')
  })

  it('接口失败显示加载失败与重试按钮，点击后重新请求', async () => {
    state.storageReject = true
    const wrapper = mountView()
    await flushPromises()
    await openStorageTab(wrapper)

    expect(wrapper.text()).toContain('加载失败')
    const callsBefore = vi.mocked(settingsApi.storage).mock.calls.length

    state.storageReject = false
    state.storageData = {
      database_size_bytes: 2048,
      tables: [{ table: 'metrics', size_bytes: 2048 }],
      row_counts: { metrics: 12 },
      backup: { path: 'D:/data/backups', size_bytes: 0, files: 0, status: 'missing', error: null },
      disk: {
        path: 'D:/data',
        total_bytes: 10 * 1024 ** 3,
        used_bytes: 6 * 1024 ** 3,
        free_bytes: 4 * 1024 ** 3,
        status: 'ok',
        error: null,
      },
    }
    await clickButton(wrapper, '重试')

    expect(vi.mocked(settingsApi.storage).mock.calls.length).toBe(callsBefore + 1)
    const text = wrapper.text()
    expect(text).toContain('数据库表占用')
    expect(text).toContain('未配置')
  })
})

describe('SettingsView 备份删除（1.2）', () => {
  const backupRow = {
    id: 7,
    filename: 'dbops-backup-20260101-000000.tar.gz',
    size_bytes: 2048,
    includes_detail: false,
    kind: 'manual',
    created_at: '2026-01-01T00:00:00Z',
  }

  it('管理员在「下载」之后看到删除入口', async () => {
    state.backupItems = [backupRow]
    const wrapper = mountView('admin')
    await flushPromises()

    const rowButtons = wrapper.findAll('.el-table__body button').map((item) => item.text())
    expect(rowButtons).toContain('下载')
    expect(rowButtons).toContain('删除')
    expect(rowButtons.indexOf('下载')).toBeLessThan(rowButtons.indexOf('删除'))
  })

  it('只读用户看不到删除入口', async () => {
    state.backupItems = [backupRow]
    const wrapper = mountView('viewer')
    await flushPromises()

    expect(wrapper.findAll('[data-test="backup-delete"]')).toHaveLength(0)
    expect(wrapper.text()).toContain('dbops-backup-20260101-000000.tar.gz')
  })

  it('二次确认后删除并刷新列表', async () => {
    state.backupItems = [backupRow]
    state.deleteImpl = async (id: number) => {
      state.backupItems = state.backupItems.filter((item) => item.id !== id)
      return { data: { id, filename: backupRow.filename, file_deleted: true, file_missing: false } }
    }
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const success = vi.spyOn(ElMessage, 'success')
    const listSpy = vi.mocked(settingsApi.listBackups)

    const wrapper = mountView('admin')
    await flushPromises()
    const callsBefore = listSpy.mock.calls.length
    await wrapper.find('[data-test="backup-delete"]').trigger('click')
    await flushPromises()
    await nextTick()

    expect(confirm).toHaveBeenCalledTimes(1)
    expect(state.deleteCalls).toEqual([7])
    expect(listSpy.mock.calls.length).toBe(callsBefore + 1)
    expect(success).toHaveBeenCalled()
    expect(wrapper.text()).not.toContain('dbops-backup-20260101-000000.tar.gz')
  })

  it('取消确认不调用删除接口', async () => {
    state.backupItems = [backupRow]
    vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel' as never)

    const wrapper = mountView('admin')
    await flushPromises()
    await wrapper.find('[data-test="backup-delete"]').trigger('click')
    await flushPromises()

    expect(state.deleteCalls).toEqual([])
    expect(settingsApi.deleteBackup).not.toHaveBeenCalled()
  })

  it('删除失败提示错误且列表保留该备份', async () => {
    state.backupItems = [backupRow]
    state.deleteImpl = async () => {
      throw new Error('备份文件删除失败，记录已保留')
    }
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const error = vi.spyOn(ElMessage, 'error')

    const wrapper = mountView('admin')
    await flushPromises()
    await wrapper.find('[data-test="backup-delete"]').trigger('click')
    await flushPromises()

    expect(error).toHaveBeenCalled()
    expect(wrapper.text()).toContain('dbops-backup-20260101-000000.tar.gz')
  })

  it('文件已不存在时提示记录已删除', async () => {
    state.backupItems = [backupRow]
    state.deleteImpl = async (id: number) => ({
      data: { id, filename: backupRow.filename, file_deleted: false, file_missing: true },
    })
    vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const warning = vi.spyOn(ElMessage, 'warning')

    const wrapper = mountView('admin')
    await flushPromises()
    await wrapper.find('[data-test="backup-delete"]').trigger('click')
    await flushPromises()

    expect(warning).toHaveBeenCalledWith('备份记录已删除，磁盘上的备份文件原本就不存在')
  })
})
