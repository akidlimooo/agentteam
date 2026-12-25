import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import AiReportDetailView from '@/views/AiReportDetailView.vue'

const pushMock = vi.hoisted(() => vi.fn())
const getMock = vi.hoisted(() => vi.fn())

vi.mock('vue-router', () => ({ useRouter: () => ({ push: pushMock }) }))

vi.mock('@/api/ai', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/ai')>()
  return { ...actual, aiApi: { ...actual.aiApi, get: getMock, list: vi.fn(), remove: vi.fn() } }
})

vi.mock('@/api/logs', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/logs')>()
  return { ...actual, logsApi: { ...actual.logsApi, detail: vi.fn() } }
})

const BASE_REPORT = {
  id: 7,
  instance_id: 2,
  instance_name: 'BI 系统',
  start_ts: '2026-12-11T09:00:00+08:00',
  end_ts: '2026-12-11T10:00:00+08:00',
  status: 'failed',
  provider: 'local',
  model: 'qwen2.5',
  progress: 100,
  kind: 'diagnosis',
  result: null,
  error: null,
  created_at: '2026-12-11T09:55:10+08:00',
  finished_at: '2026-12-11T09:56:00+08:00',
}

const mountedWrappers: ReturnType<typeof mount>[] = []

function mountView(report: Record<string, unknown>) {
  getMock.mockResolvedValue({ data: { ...BASE_REPORT, ...report } })
  const pinia = createPinia()
  setActivePinia(pinia)
  const wrapper = mount(AiReportDetailView, {
    props: { id: String(report.id ?? BASE_REPORT.id) },
    global: { plugins: [ElementPlus, pinia] },
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

afterEach(() => {
  while (mountedWrappers.length > 0) mountedWrappers.pop()?.unmount()
  pushMock.mockReset()
  getMock.mockReset()
})

describe('AiReportDetailView 标题展示报告名称（v2.9）', () => {
  it('优先展示后端返回的 display_name', async () => {
    const wrapper = mountView({ display_name: 'BI_系统_20261211095510' })
    await flushPromises()

    expect(wrapper.find('.page-title').text()).toBe('BI_系统_20261211095510')
  })

  it('display_name 缺失时回退为「诊断报告 #id」', async () => {
    const wrapper = mountView({ display_name: null })
    await flushPromises()

    expect(wrapper.find('.page-title').text()).toBe('诊断报告 #7')
  })

  it('日志分析报告缺失名称时回退为「日志分析报告 #id」', async () => {
    const wrapper = mountView({ id: 8, kind: 'log_analysis', display_name: null })
    await flushPromises()

    expect(wrapper.find('.page-title').text()).toBe('日志分析报告 #8')
  })
})

describe('AiReportDetailView 关联日志展示（1.3）', () => {
  const RESULT = {
    conclusion: '存在慢查询',
    severity: 'medium',
    evidence: [],
    suggestions: [],
  }

  it('展示是否关联、时段、命中行数、级别分布与 Top 错误码', async () => {
    const wrapper = mountView({
      status: 'done',
      result: RESULT,
      log_meta: {
        enabled: true,
        start: '2026-12-11T09:00:00+08:00',
        end: '2026-12-11T10:00:00+08:00',
        lines: 12,
        levels: { ERROR: 5, WARN: 7 },
        top_codes: [{ code: 'ORA-00600', count: 3 }],
      },
    })
    await flushPromises()

    const meta = wrapper.find('[data-test="log-meta"]')
    expect(meta.exists()).toBe(true)
    expect(meta.text()).toContain('已关联')
    expect(meta.text()).toContain('12')
    expect(wrapper.text()).toContain('WARN 7 / ERROR 5')
    expect(wrapper.text()).toContain('ORA-00600(3)')
  })

  it('日志拉取失败时展示失败原因且不影响诊断结论', async () => {
    const wrapper = mountView({
      status: 'done',
      result: RESULT,
      log_meta: { enabled: true, error: '认证失败：用户名或密码错误', lines: 0 },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('拉取失败')
    expect(wrapper.text()).toContain('认证失败：用户名或密码错误')
    expect(wrapper.text()).toContain('存在慢查询')
  })

  it('未关联日志时不展示关联日志面板', async () => {
    const wrapper = mountView({ status: 'done', result: RESULT, log_meta: null })
    await flushPromises()

    expect(wrapper.find('[data-test="log-meta"]').exists()).toBe(false)
  })
})
