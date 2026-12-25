import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import AiReportsView from '@/views/AiReportsView.vue'
import { aiApi } from '@/api/ai'

const pushMock = vi.hoisted(() => vi.fn())
const listMock = vi.hoisted(() => vi.fn())
const removeMock = vi.hoisted(() => vi.fn())
const confirmMock = vi.hoisted(() =>
  vi.fn(async (_message?: unknown, _title?: unknown) => 'confirm'),
)
const settingsGetMock = vi.hoisted(() =>
  vi.fn(async () => ({ data: { ai_include_logs: false } })),
)
const instancesListMock = vi.hoisted(() => vi.fn(async () => ({ data: [] as unknown[] })))

vi.mock('vue-router', () => ({ useRouter: () => ({ push: pushMock }) }))

vi.mock('@/api/ai', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/ai')>()
  return {
    ...actual,
    aiApi: { ...actual.aiApi, list: listMock, remove: removeMock, create: vi.fn() },
  }
})

vi.mock('@/api/instances', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/instances')>()
  return { ...actual, instancesApi: { ...actual.instancesApi, list: instancesListMock } }
})

vi.mock('@/api/settings', () => ({ settingsApi: { all: settingsGetMock } }))

vi.mock('element-plus', async (importOriginal) => {
  const actual = await importOriginal<typeof import('element-plus')>()
  return {
    ...actual,
    ElMessageBox: { ...actual.ElMessageBox, confirm: confirmMock },
    ElMessage: { ...actual.ElMessage, success: vi.fn(), error: vi.fn(), warning: vi.fn() },
  }
})

const REPORTS = [
  {
    id: 1,
    instance_id: 2,
    instance_name: 'pg-1',
    display_name: 'pg-1_20261210100506',
    start_ts: '2026-12-10T09:00:00+08:00',
    end_ts: '2026-12-10T10:00:00+08:00',
    status: 'done',
    provider: 'local',
    model: 'qwen2.5',
    progress: 100,
    kind: 'diagnosis',
    result: null,
    error: null,
    created_at: '2026-12-10T10:05:06+08:00',
    finished_at: '2026-12-10T10:06:00+08:00',
  },
]

const mountedWrappers: ReturnType<typeof mount>[] = []

function mountView(data: unknown[] = REPORTS) {
  listMock.mockResolvedValue({ data: [...data] })
  const pinia = createPinia()
  setActivePinia(pinia)
  const wrapper = mount(AiReportsView, {
    global: {
      plugins: [ElementPlus, pinia],
      stubs: { TimeRangeBar: true },
    },
    attachTo: document.body,
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

function buttonByText(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((item) => item.text().includes(text))
  expect(button, `未找到按钮：${text}`).toBeTruthy()
  return button!
}

afterEach(() => {
  while (mountedWrappers.length > 0) mountedWrappers.pop()?.unmount()
  pushMock.mockReset()
  listMock.mockReset()
  removeMock.mockReset()
  confirmMock.mockClear()
  vi.mocked(aiApi.create).mockReset()
  settingsGetMock.mockReset()
  settingsGetMock.mockResolvedValue({ data: { ai_include_logs: false } })
  instancesListMock.mockReset()
  instancesListMock.mockResolvedValue({ data: [] })
})

describe('AiReportsView 报告列表序号改为生成时间（v2.6）', () => {
  it('首列表头为报告名称，生成时间列紧随其后并按 YYYY-MM-DD HH:mm:ss 渲染', async () => {
    const wrapper = mountView()
    await flushPromises()

    const headers = wrapper.findAll('th').map((th) => th.text())
    expect(headers[0]).toBe('报告名称')
    expect(headers[1]).toBe('生成时间')
    expect(wrapper.text()).toContain('2026-12-10 10:05:06')
  })

  it('不再存在数字序号列与原「创建时间」列', async () => {
    const wrapper = mountView()
    await flushPromises()

    const headers = wrapper.findAll('th').map((th) => th.text())
    expect(headers).not.toContain('#')
    expect(headers).not.toContain('创建时间')
    expect(headers.filter((text) => text.includes('生成时间')).length).toBe(1)
  })

  it('查看操作仍跳转报告详情', async () => {
    const wrapper = mountView()
    await flushPromises()

    await buttonByText(wrapper, '查看').trigger('click')
    await flushPromises()
    expect(pushMock).toHaveBeenCalledWith('/ai-reports/1')
  })

  it('删除操作仍需确认并调用删除接口', async () => {
    const wrapper = mountView()
    await flushPromises()

    await buttonByText(wrapper, '删除').trigger('click')
    await flushPromises()

    expect(confirmMock).toHaveBeenCalled()
    expect(String(confirmMock.mock.calls[0][0])).toContain('确认删除报告「pg-1_20261210100506」')
    expect(removeMock).toHaveBeenCalledWith(1)
  })

  it('类型筛选与刷新仍按原参数请求列表', async () => {
    const wrapper = mountView()
    await flushPromises()
    expect(listMock).toHaveBeenCalledWith(100, 0, undefined)

    const logLabel = wrapper.findAll('label').find((item) => item.text().trim() === '日志分析')
    expect(logLabel, '未找到日志分析筛选项').toBeTruthy()
    await logLabel!.trigger('click')
    await flushPromises()
    expect(listMock).toHaveBeenLastCalledWith(100, 0, 'log_analysis')

    await buttonByText(wrapper, '刷新').trigger('click')
    await flushPromises()
    expect(listMock).toHaveBeenLastCalledWith(100, 0, 'log_analysis')
  })
})

describe('AiReportsView 报告名称列（v2.9）', () => {
  it('优先渲染后端返回的 display_name', async () => {
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('pg-1_20261210100506')
  })

  it('display_name 缺失时回退为「类型 #id」', async () => {
    const wrapper = mountView([{ ...REPORTS[0], id: 2, display_name: null }])
    await flushPromises()

    const firstRowCells = wrapper.findAll('tbody tr')[0].findAll('td').map((td) => td.text())
    expect(firstRowCells[0]).toBe('性能诊断 #2')
  })
})

describe('AiReportsView 诊断关联日志（1.3）', () => {
  it('全局关闭时勾选框禁用并提示先在设置中开启', async () => {
    const wrapper = mountView()
    await flushPromises()

    await buttonByText(wrapper, '发起诊断').trigger('click')
    await flushPromises()

    const checkbox = wrapper.find('[data-test="ai-include-logs"]')
    expect(checkbox.exists()).toBe(true)
    expect(checkbox.classes()).toContain('is-disabled')
    expect(document.body.textContent).toContain('需先在设置页开启「诊断关联日志」')
  })

  it('全局开启且勾选后提交 include_logs=true', async () => {
    settingsGetMock.mockResolvedValue({ data: { ai_include_logs: true } })
    instancesListMock.mockResolvedValue({
      data: [{ id: 2, name: 'pg-1', host: 'h', port: 5432 }],
    })
    vi.mocked(aiApi.create).mockResolvedValue({ data: { id: 9 } } as never)
    const wrapper = mountView()
    await flushPromises()

    await buttonByText(wrapper, '发起诊断').trigger('click')
    await flushPromises()

    const checkbox = wrapper.find('[data-test="ai-include-logs"]')
    expect(checkbox.classes()).not.toContain('is-disabled')
    await checkbox.find('input').setValue(true)
    await flushPromises()

    const submitButton = wrapper.findAll('button').find((item) => item.text().includes('开始诊断'))
    await submitButton!.trigger('click')
    await flushPromises()

    const createMock = vi.mocked(aiApi.create)
    expect(createMock).toHaveBeenCalledTimes(1)
    expect(createMock.mock.calls[0][0].include_logs).toBe(true)
  })
})
