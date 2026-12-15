import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import LogPanel from '@/components/LogPanel.vue'
import { useAuthStore } from '@/stores/auth'
import { logsApi } from '@/api/logs'

const pushMock = vi.hoisted(() => vi.fn())

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: pushMock }),
}))

vi.mock('@/api/logs', () => ({
  logsApi: {
    list: vi.fn(),
    collect: vi.fn(),
    detail: vi.fn(),
    analyze: vi.fn(),
  },
}))

const RECORD = {
  id: 1,
  instance_id: 9,
  instance_name: 'prod-pg',
  db_type: 'postgresql',
  status: 'done' as const,
  lines: 2,
  error_kind: null,
  error_message: null,
  created_at: '2026-11-17T10:00:00+08:00',
}

function mountPanel(role: 'admin' | 'viewer' = 'admin') {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.token = 't'
  auth.username = 'tester'
  auth.role = role
  return mount(LogPanel, {
    props: { instanceId: 9 },
    global: { plugins: [ElementPlus, pinia] },
    attachTo: document.body,
  })
}

describe('LogPanel', () => {
  beforeEach(() => {
    pushMock.mockReset()
    vi.mocked(logsApi.list).mockResolvedValue({ data: [RECORD] } as never)
    vi.mocked(logsApi.collect).mockResolvedValue({ data: RECORD } as never)
    vi.mocked(logsApi.analyze).mockResolvedValue({ data: { id: 12 } } as never)
    vi.mocked(logsApi.detail).mockResolvedValue({
      data: { ...RECORD, content: 'ERROR: boom\nWARNING: slow' },
    } as never)
  })

  it('挂载时加载采集历史', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    expect(logsApi.list).toHaveBeenCalledWith(9)
    expect(wrapper.text()).toContain('成功')
    expect(wrapper.text()).toContain('2')
  })

  it('管理员可见采集按钮，只读用户不可见', async () => {
    const admin = mountPanel('admin')
    await flushPromises()
    expect(admin.text()).toContain('采集日志')

    const viewer = mountPanel('viewer')
    await flushPromises()
    expect(viewer.text()).not.toContain('采集日志')
    expect(viewer.text()).toContain('刷新')
  })

  it('采集成功后写入列表首位', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    vi.mocked(logsApi.list).mockResolvedValue({ data: [] } as never)
    await wrapper.findAll('button').find((btn) => btn.text().includes('采集日志'))!.trigger('click')
    await flushPromises()

    expect(logsApi.collect).toHaveBeenCalledWith(9, 500)
    expect(wrapper.text()).toContain('成功')
  })

  it('采集失败展示可读原因', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    vi.mocked(logsApi.collect).mockResolvedValue({
      data: {
        ...RECORD,
        status: 'failed',
        lines: 0,
        error_kind: 'permission',
        error_message: '权限不足：需授予 pg_read_server_files 角色',
      },
    } as never)

    await wrapper.findAll('button').find((btn) => btn.text().includes('采集日志'))!.trigger('click')
    await flushPromises()

    expect(document.body.textContent).toContain('权限不足')
  })

  it('查看详情渲染日志内容', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    const viewButton = wrapper.findAll('button').find((btn) => btn.text() === '查看')!
    await viewButton.trigger('click')
    await flushPromises()

    expect(logsApi.detail).toHaveBeenCalledWith(1)
    expect(document.body.textContent).toContain('ERROR: boom')
    expect(document.body.textContent).toContain('WARNING: slow')
  })

  it('只读用户也可发起 AI 日志分析并跳转报告', async () => {
    const wrapper = mountPanel('viewer')
    await flushPromises()

    const analyzeButton = wrapper.findAll('button').find((btn) => btn.text().includes('AI 分析'))
    expect(analyzeButton).toBeTruthy()
    await analyzeButton!.trigger('click')
    await flushPromises()

    expect(logsApi.analyze).toHaveBeenCalledWith(1)
    expect(pushMock).toHaveBeenCalledWith('/ai-reports/12')
  })

  it('采集失败的记录不提供 AI 分析入口', async () => {
    vi.mocked(logsApi.list).mockResolvedValue({
      data: [{ ...RECORD, status: 'failed', lines: 0, error_message: '权限不足' }],
    } as never)
    const wrapper = mountPanel('admin')
    await flushPromises()

    expect(wrapper.findAll('button').some((btn) => btn.text().includes('AI 分析'))).toBe(false)
  })
})
