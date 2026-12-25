import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import InstanceDetailView from '@/views/InstanceDetailView.vue'
import TrendChart from '@/components/TrendChart.vue'
import TimeRangeBar from '@/components/TimeRangeBar.vue'
import { useAuthStore } from '@/stores/auth'
import { aiApi } from '@/api/ai'
import { settingsApi } from '@/api/settings'
import { resetRequestCache } from '@/utils/requestCache'
import { resolveRange } from '@/utils/time'

const calls = vi.hoisted(() => ({
  overview: [] as Record<string, unknown>[],
  sessions: [] as Record<string, unknown>[],
  waits: [] as Record<string, unknown>[],
  waitEvents: [] as Record<string, unknown>[],
  waitSessions: [] as Record<string, unknown>[],
  sessionSummary: [] as Record<string, unknown>[],
  sessionRaw: [] as Record<string, unknown>[],
  sessionRawIds: [] as number[],
  sessionSummaryIds: [] as number[],
}))

const rawState = vi.hoisted(() => ({
  total: 0,
  blocking_total: 0,
  snapshot_missing: false,
}))

// v2.5：概览请求可控挂起，用于验证骨架屏与过期响应丢弃
const overviewState = vi.hoisted(() => ({
  manual: false,
  pending: [] as Array<() => void>,
}))

// 1.2：汇总行数据可控，用于验证「查看明细」下钻
const summaryState = vi.hoisted(() => ({
  items: [] as Record<string, unknown>[],
}))

// 1.2：会话汇总/原始请求可控挂起，用于验证快速切换时间范围时的响应时序
const sessionState = vi.hoisted(() => ({
  manualRaw: false,
  pendingRaw: [] as Array<() => void>,
  manualSummary: false,
  pendingSummary: [] as Array<() => void>,
}))

const route = vi.hoisted(() => ({ query: {} as Record<string, unknown> }))
const router = vi.hoisted(() => ({ replace: vi.fn(), push: vi.fn() }))

vi.mock('echarts', () => {
  const chart = {
    setOption: vi.fn(),
    on: vi.fn(),
    off: vi.fn(),
    resize: vi.fn(),
    dispose: vi.fn(),
    getZr: vi.fn(() => ({ on: vi.fn() })),
    containPixel: vi.fn(() => false),
    convertFromPixel: vi.fn(() => 0),
  }
  return { init: vi.fn(() => chart) }
})

vi.mock('vue-router', () => ({
  useRoute: () => route,
  useRouter: () => router,
}))

vi.mock('@/api/instances', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/instances')>()
  return {
    ...actual,
    instancesApi: {
      get: vi.fn(async (id: number) => ({
        data: {
          id,
          name: 'pg-test',
          db_type: 'postgresql',
          host: '127.0.0.1',
          port: 5432,
          environment: 'production',
          enabled: true,
          last_collect_at: null,
          last_success_at: null,
          last_error: null,
          current_interval_s: 5,
          consecutive_failures: 0,
          total_collections: 0,
          total_failures: 0,
        },
      })),
    },
  }
})

vi.mock('@/api/instanceDetail', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/instanceDetail')>()
  return {
    ...actual,
    instanceDetailApi: {
      overview: vi.fn(async (_id: number, params: Record<string, unknown>) => {
        calls.overview.push(params)
        const body = {
          data: {
            instance_id: 1,
            latest: {},
            series: {},
            bucket_seconds: 5,
            start: String(params.start ?? ''),
            end: String(params.end ?? ''),
          },
        }
        if (overviewState.manual) {
          return new Promise((resolve) => {
            overviewState.pending.push(() => resolve(body))
          })
        }
        return body
      }),
      sessions: vi.fn(async (_id: number, params: Record<string, unknown>) => {
        calls.sessions.push(params)
        return { data: { ts: null, count: 0, items: [] } }
      }),
      waits: vi.fn(async (_id: number, params: Record<string, unknown>) => {
        calls.waits.push(params)
        return { data: { start: '', end: '', source: 'detail', top: [], by_class: [], trend: [] } }
      }),
      waitEvents: vi.fn(async (_id: number, params: Record<string, unknown>) => {
        calls.waitEvents.push(params)
        return {
          data: {
            start: '',
            end: '',
            source: 'detail',
            items: [
              { event_name: 'enq: TX - row lock contention', wait_class: 'LOCK', samples: 12 },
              { event_name: 'ClientRead', wait_class: 'NETWORK', samples: 6 },
            ],
          },
        }
      }),
      waitSessions: vi.fn(async (_id: number, params: Record<string, unknown>) => {
        calls.waitSessions.push(params)
        return {
          data: {
            start: '',
            end: '',
            total: 120,
            page: 1,
            page_size: 50,
            sql_source_limit: 1024,
            items: [
              {
                ts: '2026-12-07T10:00:00Z',
                session_id: '123',
                db_user: 'app',
                client_addr: '10.0.0.1',
                wait_event: 'db file sequential read',
                wait_class: 'IO',
                wait_ms: 3200,
                sql_text: 'SELECT 1',
                sql_source_limit: 1024,
              },
            ],
          },
        }
      }),
      sessionSummary: vi.fn(async (_id: number, params: Record<string, unknown>) => {
        calls.sessionSummary.push(params)
        calls.sessionSummaryIds.push(_id)
        const body = {
          data: {
            start: String(params.start ?? ''),
            end: '',
            total: 0,
            page: Number(params.page ?? 1),
            page_size: 100,
            unsupported_fields: [],
            sql_source_limit: 1024,
            items: summaryState.items,
          },
        }
        if (sessionState.manualSummary) {
          return new Promise((resolve) => {
            sessionState.pendingSummary.push(() => resolve(body))
          })
        }
        return body
      }),
      sessionRaw: vi.fn(async (_id: number, params: Record<string, unknown>) => {
        calls.sessionRaw.push(params)
        calls.sessionRawIds.push(_id)
        const body = {
          data: {
            start: String(params.start ?? ''),
            end: '',
            total: rawState.total,
            blocking_total: rawState.blocking_total,
            snapshot_missing: rawState.snapshot_missing,
            page: Number(params.page ?? 1),
            page_size: 100,
            unsupported_fields: [],
            sql_source_limit: 1024,
            items: [],
          },
        }
        if (sessionState.manualRaw) {
          return new Promise((resolve) => {
            sessionState.pendingRaw.push(() => resolve(body))
          })
        }
        return body
      }),
    },
  }
})

vi.mock('@/api/ai', () => ({ aiApi: { create: vi.fn() } }))

vi.mock('@/api/settings', () => ({ settingsApi: { all: vi.fn() } }))

const stubs = {
  KpiCard: true,
  TrendChart: true,
  WaitTopList: true,
  SessionDrawer: true,
  SessionSummaryTable: true,
  SessionRawTable: true,
  LogPanel: true,
}

const mountedWrappers: ReturnType<typeof mount>[] = []

function mountView(
  tab: string,
  stubsOverride: Record<string, unknown> = {},
  query: Record<string, unknown> = {},
) {
  route.query = { tab, ...query }
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.token = 'test-token'
  auth.username = 'tester'
  auth.role = 'admin'
  const wrapper = mount(InstanceDetailView, {
    props: { id: '1' },
    global: { plugins: [ElementPlus, pinia], stubs: { ...stubs, ...stubsOverride } },
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

function resetCalls() {
  calls.overview.length = 0
  calls.sessions.length = 0
  calls.waits.length = 0
  calls.waitEvents.length = 0
  calls.waitSessions.length = 0
  calls.sessionSummary.length = 0
  calls.sessionRaw.length = 0
  calls.sessionRawIds.length = 0
  calls.sessionSummaryIds.length = 0
  rawState.total = 0
  rawState.blocking_total = 0
  rawState.snapshot_missing = false
  overviewState.manual = false
  overviewState.pending.length = 0
  sessionState.manualRaw = false
  sessionState.pendingRaw.length = 0
  sessionState.manualSummary = false
  sessionState.pendingSummary.length = 0
  summaryState.items = []
  resetRequestCache()
}

beforeEach(() => {
  // 1.3：默认全局未开启「诊断关联日志」
  vi.mocked(settingsApi.all).mockResolvedValue({ data: { ai_include_logs: false } } as never)
})

function clickQuery(wrapper: ReturnType<typeof mount>) {
  const button = wrapper.findAll('button').find((item) => item.text() === '查询')
  expect(button, '未找到查询按钮').toBeTruthy()
  return button!.trigger('click')
}

afterEach(() => {
  vi.useRealTimers()
  while (mountedWrappers.length) mountedWrappers.pop()!.unmount()
  resetCalls()
  router.push.mockClear()
  router.replace.mockClear()
})

describe('实例详情 · 三页组合筛选', () => {
  for (const tab of ['waits']) {
    it(`${tab} 页展示时间窗口与等待事件控件`, async () => {
      const wrapper = mountView(tab)
      await flushPromises()
      expect(wrapper.find('input[placeholder="开始时间"]').exists()).toBe(true)
      expect(wrapper.html()).toContain('等待事件（可搜索）')
      expect(calls.waitEvents.length).toBeGreaterThan(0)
    })
  }

  it('会话页使用时间范围下拉且不展示等待事件筛选', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    expect(wrapper.find('[data-test="session-range"]').exists()).toBe(true)
    expect(wrapper.html()).not.toContain('等待事件（可搜索）')
  })

  it('会话时间下拉为九项快捷并默认近10秒', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      rawRangeKey: string
      RANGE_OPTIONS: { label: string; value: string }[]
    }
    expect(vm.rawRangeKey).toBe('10s')
    expect(vm.RANGE_OPTIONS.map((item) => item.value)).toEqual([
      '10s',
      '1m',
      '10m',
      '1h',
      'today',
      'yesterday',
      'beforeYesterday',
      '7d',
      'custom',
    ])

    const params = calls.sessionRaw.at(-1) as { start: string; end: string }
    const seconds = (new Date(params.end).getTime() - new Date(params.start).getTime()) / 1000
    expect(Math.round(seconds)).toBe(10)
  })

  it('概览页时间栏吸顶右对齐，等待事件页保持原样', async () => {
    const overview = mountView('overview')
    await flushPromises()
    const overviewBar = overview.find('[data-test="detail-time-bar"]')
    expect(overviewBar.exists()).toBe(true)
    expect(overviewBar.classes()).toContain('detail-time-bar--sticky')

    const waits = mountView('waits')
    await flushPromises()
    const waitsBar = waits.find('[data-test="detail-time-bar"]')
    expect(waitsBar.exists()).toBe(true)
    expect(waitsBar.classes()).not.toContain('detail-time-bar--sticky')
  })

  it('会话与日志页不渲染概览时间栏', async () => {
    for (const tab of ['sessions', 'logs']) {
      const wrapper = mountView(tab)
      await flushPromises()
      expect(wrapper.find('[data-test="detail-time-bar"]').exists()).toBe(false)
    }
  })

  it('选择快捷项后起止输入框自动同步并按该区间查询', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      rawRangeKey: string
      rawStart: string
      rawEnd: string
      onSessionPresetChange: (view: 'raw' | 'summary') => void
    }
    vm.rawRangeKey = '1h'
    vm.onSessionPresetChange('raw')
    await flushPromises()

    expect(vm.rawStart).toBeTruthy()
    expect(vm.rawEnd).toBeTruthy()
    const params = calls.sessionRaw.at(-1) as { start: string; end: string }
    const seconds = (new Date(params.end).getTime() - new Date(params.start).getTime()) / 1000
    expect(Math.round(seconds)).toBe(3600)
    expect(params.start).toBe(vm.rawStart)
    expect(params.end).toBe(vm.rawEnd)
  })

  it('原始页手动修改起止时间会切自定义并按自定义查询', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      rawRangeKey: string
      rawStart: string
      rawEnd: string
      onSessionTimeChange: (view: 'raw' | 'summary') => void
    }
    vm.rawStart = '2026-12-01T00:00:00Z'
    vm.rawEnd = '2026-12-01T01:00:00Z'
    vm.onSessionTimeChange('raw')
    await flushPromises()

    expect(vm.rawRangeKey).toBe('custom')
    expect(calls.sessionRaw.at(-1)).toMatchObject({
      start: '2026-12-01T00:00:00Z',
      end: '2026-12-01T01:00:00Z',
    })
  })

  it('汇总页与原始页时间互不影响', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      sessionView: string
      summaryStart: string
      summaryEnd: string
      onSessionTimeChange: (view: 'raw' | 'summary') => void
      loadSessionRaw: () => void
    }
    vm.sessionView = 'summary'
    await flushPromises()
    vm.summaryStart = '2026-12-01T02:00:00Z'
    vm.summaryEnd = '2026-12-01T03:00:00Z'
    vm.onSessionTimeChange('summary')
    await flushPromises()
    expect(calls.sessionSummary.at(-1)).toMatchObject({
      start: '2026-12-01T02:00:00Z',
      end: '2026-12-01T03:00:00Z',
    })

    // 原始页仍按自己的默认区间（近10秒）查询
    vm.sessionView = 'raw'
    vm.loadSessionRaw()
    await flushPromises()
    const rawParams = calls.sessionRaw.at(-1) as { start: string; end: string }
    expect(rawParams.start).not.toBe('2026-12-01T02:00:00Z')
    const seconds = (new Date(rawParams.end).getTime() - new Date(rawParams.start).getTime()) / 1000
    expect(Math.round(seconds)).toBe(10)
  })

  it('开始时间晚于结束时间时提示且不发请求', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      summaryStart: string
      summaryEnd: string
    }
    const before = calls.sessionSummary.length
    vm.summaryStart = '2026-12-02T00:00:00Z'
    vm.summaryEnd = '2026-12-01T00:00:00Z'
    await clickQuery(wrapper)
    await flushPromises()

    expect(calls.sessionSummary.length).toBe(before)
  })

  it('切换预设会覆盖自定义起止并按预设查询', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      rawRangeKey: string
      rawStart: string
      rawEnd: string
      onSessionTimeChange: (view: 'raw' | 'summary') => void
      onSessionPresetChange: (view: 'raw' | 'summary') => void
    }
    vm.rawStart = '2026-12-01T00:00:00Z'
    vm.rawEnd = '2026-12-01T01:00:00Z'
    vm.onSessionTimeChange('raw')
    await flushPromises()

    vm.rawRangeKey = '1h'
    vm.onSessionPresetChange('raw')
    await flushPromises()

    expect(vm.rawRangeKey).toBe('1h')
    expect(vm.rawStart).not.toBe('2026-12-01T00:00:00Z')
    const params = calls.sessionRaw.at(-1) as { start: string; end: string }
    const seconds = (new Date(params.end).getTime() - new Date(params.start).getTime()) / 1000
    expect(Math.round(seconds)).toBe(3600)
  })

  it('快照下钻不受时间控件影响', async () => {
    const snapshotTs = '2026-12-08T10:00:00.000Z'
    const wrapper = mountView('sessions', {}, { view: 'raw', at: snapshotTs })
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      rawStart: string
      rawEnd: string
      loadSessionRaw: () => void
    }
    vm.rawStart = '2026-12-01T00:00:00Z'
    vm.rawEnd = '2026-12-01T01:00:00Z'
    vm.loadSessionRaw()
    await flushPromises()

    const last = calls.sessionRaw.at(-1)!
    expect(last).toMatchObject({ at: snapshotTs, exact: true })
    expect(last).not.toHaveProperty('start')
    expect(last).not.toHaveProperty('end')
  })

  it('等待事件页查询把事件作为 event 参数', async () => {
    const wrapper = mountView('waits')
    await flushPromises()
    const vm = wrapper.vm as unknown as { filters: Record<string, unknown> }
    vm.filters.timeWindow = ['2026-12-01T00:00:00Z', '2026-12-01T02:00:00Z']
    vm.filters.wait_event = 'ClientRead'
    await clickQuery(wrapper)
    await flushPromises()
    expect(calls.waits.at(-1)).toMatchObject({
      start: '2026-12-01T00:00:00Z',
      end: '2026-12-01T02:00:00Z',
      event: 'ClientRead',
    })
  })

  it('等待事件下拉选项来自 wait-events 接口', async () => {
    const wrapper = mountView('waits')
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      waitEventOptions: { event_name: string }[]
    }
    expect(vm.waitEventOptions.map((item) => item.event_name)).toEqual([
      'enq: TX - row lock contention',
      'ClientRead',
    ])
  })

  it('会话页不再自动刷新', async () => {
    vi.useFakeTimers()
    mountView('sessions')
    await flushPromises()
    const before = calls.sessionSummary.length
    vi.advanceTimersByTime(60_000)
    await flushPromises()
    expect(calls.sessionSummary.length).toBe(before)
  })
})

describe('实例详情 · 等待事件会话明细', () => {
  type WaitSessionsVm = {
    filters: Record<string, unknown>
    onWaitSessionsPageChange: (page: number) => void
    onWaitSessionsSortChange: (payload: { prop: string | null; order: string | null }) => void
  }

  it('明细表渲染 7 列', async () => {
    const wrapper = mountView('waits')
    await flushPromises()
    const section = wrapper.find('[data-test="wait-sessions"]')
    expect(section.exists()).toBe(true)
    const headers = section
      .findAll('.el-table__header th')
      .map((item) => item.text())
    for (const label of [
      '采集时间',
      '会话 ID',
      '数据库用户',
      '来源 IP',
      '等待事件',
      '等待时长',
      'SQL',
    ]) {
      expect(headers).toContain(label)
    }
  })

  it('切换页码传 page 参数', async () => {
    const wrapper = mountView('waits')
    await flushPromises()
    const vm = wrapper.vm as unknown as WaitSessionsVm
    vm.onWaitSessionsPageChange(3)
    await flushPromises()
    expect(calls.waitSessions.at(-1)).toMatchObject({ page: 3 })
  })

  it('排序传 sort_by 与 sort_order', async () => {
    const wrapper = mountView('waits')
    await flushPromises()
    const vm = wrapper.vm as unknown as WaitSessionsVm
    vm.onWaitSessionsSortChange({ prop: 'ts', order: 'ascending' })
    await flushPromises()
    expect(calls.waitSessions.at(-1)).toMatchObject({ sort_by: 'ts', sort_order: 'asc' })

    vm.onWaitSessionsSortChange({ prop: 'wait_ms', order: 'descending' })
    await flushPromises()
    expect(calls.waitSessions.at(-1)).toMatchObject({ sort_by: 'wait_ms', sort_order: 'desc' })
  })

  it('时间窗口与等待事件筛选传入明细表请求', async () => {
    const wrapper = mountView('waits')
    await flushPromises()
    const vm = wrapper.vm as unknown as WaitSessionsVm
    vm.filters.timeWindow = ['2026-12-01T00:00:00Z', '2026-12-01T01:00:00Z']
    vm.filters.wait_event = 'ClientRead'
    await clickQuery(wrapper)
    await flushPromises()
    expect(calls.waitSessions.at(-1)).toMatchObject({
      start: '2026-12-01T00:00:00Z',
      end: '2026-12-01T01:00:00Z',
      event: 'ClientRead',
      page: 1,
    })
  })
})

describe('实例详情 · 会话记录改版', () => {
  type SessionsVm = {
    sessionView: 'summary' | 'raw'
    blockingOnly: boolean
    drawerVisible: boolean
    onSessionSummarySortChange: (payload: { prop: string | null; order: string | null }) => void
    onSessionSummaryPageChange: (page: number) => void
    onSessionSummarySizeChange: (size: number) => void
    onSessionRawSortChange: (payload: { prop: string | null; order: string | null }) => void
    onSessionRawPageChange: (page: number) => void
    onBlockingOnlyChange: (value: boolean) => void
    openRawSession: (row: Record<string, unknown>) => void
  }

  it('只显示汇总数据/原始数据两个子页签', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const tabs = wrapper.find('[data-test="session-subtabs"]')
    expect(tabs.exists()).toBe(true)
    const labels = tabs.findAll('.el-tabs__item').map((item) => item.text())
    expect(labels).toEqual(['汇总数据', '原始数据'])
    expect(wrapper.html()).not.toContain('自定义会话')
  })

  it('默认按近10秒查询', async () => {
    mountView('sessions')
    await flushPromises()
    const params = calls.sessionSummary.at(-1) as { start: string; end: string }
    const seconds = (new Date(params.end).getTime() - new Date(params.start).getTime()) / 1000
    expect(Math.round(seconds)).toBe(10)
  })

  it('汇总数据排序与分页传参', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionsVm

    vm.onSessionSummarySortChange({ prop: 'wait_count', order: 'ascending' })
    await flushPromises()
    expect(calls.sessionSummary.at(-1)).toMatchObject({
      sort_by: 'wait_count',
      sort_order: 'asc',
    })

    vm.onSessionSummaryPageChange(2)
    await flushPromises()
    expect(calls.sessionSummary.at(-1)).toMatchObject({ page: 2 })

    vm.onSessionSummarySizeChange(50)
    await flushPromises()
    expect(calls.sessionSummary.at(-1)).toMatchObject({ page: 1, page_size: 50 })
  })

  it('原始数据切换阻塞视图并排序分页', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionsVm

    vm.sessionView = 'raw'
    vm.onBlockingOnlyChange(true)
    await flushPromises()
    expect(calls.sessionRaw.at(-1)).toMatchObject({ blocking_only: true, page: 1 })

    vm.onSessionRawSortChange({ prop: 'wait_ms', order: 'descending' })
    await flushPromises()
    expect(calls.sessionRaw.at(-1)).toMatchObject({
      sort_by: 'wait_ms',
      sort_order: 'desc',
    })

    vm.onSessionRawPageChange(3)
    await flushPromises()
    expect(calls.sessionRaw.at(-1)).toMatchObject({ page: 3 })
  })

  it('打开原始会话详情抽屉', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionsVm
    vm.openRawSession({
      session_id: '42',
      ts: '2026-12-01T00:00:00Z',
      sql_text: 'SELECT 1',
      blocker_session_id: '1',
      blocked_sessions: '2|SELECT 2',
    })
    await flushPromises()
    expect(vm.drawerVisible).toBe(true)
  })
})

describe('实例详情 · 会话七维筛选', () => {
  type FilterValues = {
    db_user: string
    client_addr: string
    database_name: string
    active_only: boolean
    wait_event: string
    wait_class: string
    sql_keyword: string
  }
  type SessionsVm = {
    sessionView: 'summary' | 'raw'
    sessionSummaryPage: number
    blockingOnly: boolean
    summaryFilters: FilterValues
    rawFilters: FilterValues
    applySummaryFilters: (value: FilterValues) => void
    resetSummaryFilters: () => void
    applyRawFilters: (value: FilterValues) => void
    resetRawFilters: () => void
    onBlockingOnlyChange: (value: boolean) => void
    loadSessionRaw: (resetPage?: boolean) => void
    querySessions: () => void
  }

  const FULL: FilterValues = {
    db_user: 'app',
    client_addr: '10.0.0.1',
    database_name: 'orders',
    active_only: true,
    wait_event: 'ClientRead',
    wait_class: 'LOCK',
    sql_keyword: 'FROM t',
  }

  const EMPTY: FilterValues = {
    db_user: '',
    client_addr: '',
    database_name: '',
    active_only: false,
    wait_event: '',
    wait_class: '',
    sql_keyword: '',
  }

  it('汇总筛选应用后回到第 1 页并携带全部条件', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionsVm
    vm.sessionSummaryPage = 3

    vm.applySummaryFilters({ ...FULL })
    await flushPromises()

    expect(calls.sessionSummary.at(-1)).toMatchObject({ ...FULL, page: 1 })
  })

  it('空白筛选条件不传给服务端', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionsVm

    vm.applySummaryFilters({ ...EMPTY, db_user: '   ' })
    await flushPromises()

    const params = calls.sessionSummary.at(-1) as Record<string, unknown>
    expect(params).not.toHaveProperty('db_user')
    expect(params).not.toHaveProperty('sql_keyword')
    expect(params).not.toHaveProperty('wait_class')
  })

  it('原始筛选与阻塞开关同时生效且互不影响', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionsVm
    vm.sessionView = 'raw'

    vm.onBlockingOnlyChange(true)
    await flushPromises()
    expect(calls.sessionRaw.at(-1)).toMatchObject({
      blocking_only: true,
      page: 1,
    })
    expect(calls.sessionRaw.at(-1)).not.toHaveProperty('has_sql')

    vm.applyRawFilters({ ...FULL, sql_keyword: 'SELECT' })
    await flushPromises()
    expect(calls.sessionRaw.at(-1)).toMatchObject({
      blocking_only: true,
      active_only: true,
      page: 1,
      db_user: 'app',
      wait_event: 'ClientRead',
      wait_class: 'LOCK',
      sql_keyword: 'SELECT',
    })
    expect(calls.sessionRaw.at(-1)).not.toHaveProperty('has_sql')
    // 会话汇总筛选不受原始页影响
    expect(calls.sessionSummary.at(-1)).not.toHaveProperty('db_user')
  })

  it('两个子页的筛选状态相互独立', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionsVm

    vm.applySummaryFilters({ ...FULL })
    await flushPromises()

    vm.sessionView = 'raw'
    vm.querySessions()
    await flushPromises()

    expect(calls.sessionRaw.at(-1)).not.toHaveProperty('db_user')
    expect(calls.sessionRaw.at(-1)).not.toHaveProperty('sql_keyword')
  })

  it('重置只清空当前子页条件', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionsVm

    vm.applySummaryFilters({ ...FULL })
    vm.applyRawFilters({ ...FULL })
    await flushPromises()

    vm.resetRawFilters()
    await flushPromises()
    expect(calls.sessionRaw.at(-1)).not.toHaveProperty('db_user')

    vm.sessionView = 'summary'
    vm.querySessions()
    await flushPromises()
    expect(calls.sessionSummary.at(-1)).toMatchObject({ db_user: 'app', page: 1 })
  })

  it('原始页筛选按钮紧邻阻塞开关，点击展开面板', async () => {
    const wrapper = mountView('sessions', { SessionRawTable: false })
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionsVm
    vm.sessionView = 'raw'
    await flushPromises()

    const toolbar = wrapper.find('.raw-toolbar')
    expect(toolbar.exists()).toBe(true)
    expect(toolbar.find('[data-test="blocking-toggle"]').exists()).toBe(true)
    expect(toolbar.find('[data-test="raw-filter-toggle"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="raw-filter-panel"]').exists()).toBe(false)

    await toolbar.find('[data-test="raw-filter-toggle"]').trigger('click')
    expect(wrapper.find('[data-test="raw-filter-panel"]').exists()).toBe(true)
  })

  it('汇总页展示筛选按钮与面板', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    // v2.1：会话页默认原始数据，切到汇总数据后校验筛选入口
    ;(wrapper.vm as unknown as { sessionView: string }).sessionView = 'summary'
    await flushPromises()

    expect(wrapper.find('[data-test="summary-filter-toggle"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="summary-filter-panel"]').exists()).toBe(false)
    await wrapper.find('[data-test="summary-filter-toggle"]').trigger('click')
    expect(wrapper.find('[data-test="summary-filter-panel"]').exists()).toBe(true)
  })
})

describe('实例详情 · 汇总参数化SQL开关（v2.4）', () => {
  it('汇总页展示开关且默认关闭，请求携带 parameterize_sql=false', async () => {
    const wrapper = mountView('sessions', {}, { view: 'summary' })
    await flushPromises()

    expect(wrapper.find('[data-test="summary-parameterize-sql"]').exists()).toBe(true)
    expect(calls.sessionSummary.at(-1)).toMatchObject({
      parameterize_sql: false,
      page: 1,
    })
  })

  it('原始数据页不展示参数化SQL开关', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()

    expect(wrapper.find('[data-test="summary-parameterize-sql"]').exists()).toBe(false)
  })

  it('开启参数化SQL后按模板查询并回到第一页', async () => {
    const wrapper = mountView('sessions', {}, { view: 'summary' })
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      sessionSummaryPage: number
      parameterizeSql: boolean
      onParameterizeSqlChange: () => void
    }
    vm.sessionSummaryPage = 2
    vm.parameterizeSql = true
    vm.onParameterizeSqlChange()
    await flushPromises()

    expect(calls.sessionSummary.at(-1)).toMatchObject({
      parameterize_sql: true,
      page: 1,
    })
  })
})

describe('实例详情 · 无 SQL 会话开关删除（v2.3）', () => {
  type RawVm = {
    blockingOnly: boolean
    loadSessionRaw: (resetPage?: boolean) => void
    onBlockingOnlyChange: (value: boolean) => void
  }

  it('普通浏览请求不携带 has_sql，由后端固定过滤', async () => {
    mountView('sessions')
    await flushPromises()

    const last = calls.sessionRaw.at(-1) as Record<string, unknown>
    expect(last).not.toHaveProperty('has_sql')
  })

  it('页面不存在「显示无 SQL 会话」开关', async () => {
    const wrapper = mountView('sessions', { SessionRawTable: false })
    await flushPromises()

    expect(wrapper.find('[data-test="raw-show-nosql"]').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('显示无 SQL 会话')
  })

  it('仅显示阻塞会话时仍不携带 has_sql', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as RawVm

    vm.onBlockingOnlyChange(true)
    await flushPromises()

    const last = calls.sessionRaw.at(-1) as Record<string, unknown>
    expect(last).toMatchObject({ blocking_only: true })
    expect(last).not.toHaveProperty('has_sql')
  })

  it('趋势图快照场景仍按 at + exact 查询全部会话', async () => {
    const snapshotTs = '2026-12-08T10:00:00.000Z'
    mountView('sessions', {}, { view: 'raw', at: snapshotTs })
    await flushPromises()

    const last = calls.sessionRaw.at(-1) as Record<string, unknown>
    expect(last).toMatchObject({ at: snapshotTs, exact: true })
    expect(last).not.toHaveProperty('has_sql')
  })
})

describe('实例详情 · 页签精简', () => {
  it('只保留概览、会话、等待事件、日志四个页签', async () => {
    const wrapper = mountView('overview')
    await flushPromises()
    const labels = wrapper
      .findAll('.detail-tabs .el-tabs__item')
      .map((item) => item.text())
    expect(labels).toEqual(['概览', '会话', '等待事件', '日志'])
    expect(wrapper.text()).not.toContain('历史回放')
  })

  it('已删除页签的深链回退到概览', async () => {
    for (const stale of ['blocking', 'replay']) {
      const wrapper = mountView(stale)
      await flushPromises()
      expect((wrapper.vm as unknown as { activeTab: string }).activeTab).toBe('overview')
      expect(
        wrapper.find('.detail-tabs .el-tabs__item.is-active').text(),
      ).toBe('概览')
    }
  })
})

describe('实例详情 · 数据库类型文本展示（v2.1-E2）', () => {
  it('页头类型标签完整展示 PostgreSQL 且使用不换行样式类', async () => {
    const wrapper = mountView('overview')
    await flushPromises()

    const tag = wrapper.find('[data-test="instance-db-type"]')
    expect(tag.text()).toBe('PostgreSQL')
    expect(tag.classes()).toContain('db-type-text')
  })
})

describe('实例详情 · 趋势图快照跳转（v2.1-E4）', () => {
  const snapshotTs = '2026-12-08T10:00:00.000Z'

  it('概览请求使用原始快照点模式', async () => {
    mountView('overview')
    await flushPromises()
    expect(calls.overview.at(-1)).toMatchObject({ points: 'raw' })
  })

  it('点击趋势点跳转会话原始数据并保留原有 query', async () => {
    const wrapper = mountView('overview', {}, { keep: '1' })
    await flushPromises()

    wrapper
      .findComponent(TrendChart)
      .vm.$emit('point-click', { ts: snapshotTs, values: { 活跃会话: 47 } })
    await flushPromises()

    expect(router.push).toHaveBeenCalledWith({
      query: { tab: 'sessions', view: 'raw', at: snapshotTs, keep: '1' },
    })
    // 同一路由仅改 query 不会重新挂载，页面必须直接切到会话原始数据并精确查询该快照
    expect((wrapper.vm as unknown as { activeTab: string }).activeTab).toBe('sessions')
    expect((wrapper.vm as unknown as { sessionView: string }).sessionView).toBe('raw')
    expect(calls.sessionRaw.at(-1)).toMatchObject({
      at: snapshotTs,
      exact: true,
    })
  })

  it('从会话页切回概览时清除快照定位并从 URL 移除 at', async () => {
    const wrapper = mountView('sessions', {}, { view: 'raw', at: snapshotTs })
    await flushPromises()

    ;(wrapper.vm as unknown as { onTabChange: (name: string) => void }).onTabChange('overview')
    await flushPromises()

    expect((wrapper.vm as unknown as { snapshotAt: string | null }).snapshotAt).toBeNull()
    expect(router.replace).toHaveBeenCalledWith({ query: { tab: 'overview' } })
    expect(calls.overview.length).toBeGreaterThan(0)
  })

  it('带 at 与 view=raw 进入时精确查询并展示快照条数', async () => {
    rawState.total = 47
    rawState.blocking_total = 5
    const wrapper = mountView('sessions', {}, { view: 'raw', at: snapshotTs })
    await flushPromises()

    expect((wrapper.vm as unknown as { sessionView: string }).sessionView).toBe('raw')
    expect(calls.sessionRaw.at(-1)).toMatchObject({
      at: snapshotTs,
      exact: true,
    })

    const banner = wrapper.find('[data-test="snapshot-banner"]')
    expect(banner.text()).toContain('会话 47 条')
    expect(banner.text()).toContain('阻塞 5 条')
  })

  it('该时刻没有快照时提示且不展示错误数据', async () => {
    rawState.snapshot_missing = true
    const wrapper = mountView('sessions', {}, { view: 'raw', at: snapshotTs })
    await flushPromises()

    expect(wrapper.find('[data-test="snapshot-missing"]').text()).toContain('该时刻暂无会话快照')
    expect(wrapper.find('[data-test="snapshot-banner"]').exists()).toBe(false)
  })

  it('切换时间范围后清除快照定位，回到按范围查询', async () => {
    rawState.total = 3
    const wrapper = mountView('sessions', {}, { view: 'raw', at: snapshotTs })
    await flushPromises()

    ;(wrapper.vm as unknown as {
      onSessionPresetChange: (view: 'raw' | 'summary') => void
    }).onSessionPresetChange('raw')
    await flushPromises()

    const last = calls.sessionRaw.at(-1)!
    expect(last).not.toHaveProperty('at')
    expect(last).toHaveProperty('start')
    expect(wrapper.find('[data-test="snapshot-banner"]').exists()).toBe(false)
  })
})

describe('实例详情 · 下钻时间同步（1.1 T5）', () => {
  const snapshotTs = '2026-12-15T15:44:35.000Z'
  type RangeVm = {
    timeRange: { key: string; start: string; end: string }
    snapshotAt: string | null
    activeTab: string
    onTabChange: (name: string) => void
    applySnapshotRange: (ts: string, seconds?: number) => void
  }

  it('点击趋势点后时间栏同步为快照 ±5 秒', async () => {
    const wrapper = mountView('overview')
    await flushPromises()

    wrapper
      .findComponent(TrendChart)
      .vm.$emit('point-click', { ts: snapshotTs, values: { 活跃会话: 47 } })
    await flushPromises()

    const vm = wrapper.vm as unknown as RangeVm
    expect(vm.timeRange.key).toBe('custom')
    expect(vm.timeRange.start).toBe('2026-12-15T15:44:30.000Z')
    expect(vm.timeRange.end).toBe('2026-12-15T15:44:40.000Z')

    // 回到概览页时时间栏展示同步后的区间
    vm.onTabChange('overview')
    await flushPromises()
    const bar = wrapper.findComponent(TimeRangeBar)
    expect(bar.exists()).toBe(true)
    expect(bar.props('modelValue')).toMatchObject({
      key: 'custom',
      start: '2026-12-15T15:44:30.000Z',
      end: '2026-12-15T15:44:40.000Z',
    })
  })

  it('带 at 参数刷新进入时时间栏同样为 ±5 秒', async () => {
    const wrapper = mountView('sessions', {}, { view: 'raw', at: snapshotTs })
    await flushPromises()

    const vm = wrapper.vm as unknown as RangeVm
    expect(vm.timeRange.key).toBe('custom')
    expect(vm.timeRange.start).toBe('2026-12-15T15:44:30.000Z')
    expect(vm.timeRange.end).toBe('2026-12-15T15:44:40.000Z')
  })

  it('时间栏同步不改变会话明细的精确快照查询', async () => {
    const wrapper = mountView('overview')
    await flushPromises()

    wrapper.findComponent(TrendChart).vm.$emit('point-click', { ts: snapshotTs, values: {} })
    await flushPromises()

    const last = calls.sessionRaw.at(-1) as Record<string, unknown>
    expect(last).toMatchObject({ at: snapshotTs, exact: true })
    expect(last).not.toHaveProperty('start')
    expect(last).not.toHaveProperty('end')
  })

  it('所有可点击趋势图共用同一套下钻逻辑', async () => {
    const wrapper = mountView('overview', { TrendChart: false })
    await flushPromises()

    const clickable = wrapper
      .findAllComponents(TrendChart)
      .filter((chart) => chart.props('clickable'))
    expect(clickable.length).toBeGreaterThan(0)

    for (const chart of clickable) {
      chart.vm.$emit('point-click', { ts: snapshotTs, values: {} })
      await flushPromises()
      const vm = wrapper.vm as unknown as RangeVm
      expect(vm.timeRange.start).toBe('2026-12-15T15:44:30.000Z')
      expect(vm.timeRange.end).toBe('2026-12-15T15:44:40.000Z')
    }
  })

  it('applySnapshotRange 允许毫秒与秒级时间输入且结果一致', async () => {
    const wrapper = mountView('overview')
    await flushPromises()
    const vm = wrapper.vm as unknown as RangeVm

    vm.applySnapshotRange('2026-12-15T15:44:35Z')
    await flushPromises()
    expect(vm.timeRange.start).toBe('2026-12-15T15:44:30.000Z')

    vm.applySnapshotRange('2026-12-15T15:44:35.000Z', 10)
    await flushPromises()
    expect(vm.timeRange.start).toBe('2026-12-15T15:44:25.000Z')
    expect(vm.timeRange.end).toBe('2026-12-15T15:44:45.000Z')
  })
})

describe('实例详情 · 概览首屏与请求合并（v2.5）', () => {
  type OverviewVm = {
    overview: { start: string } | null
    timeRange: { key: string; start: string; end: string }
    loadOverview: (force?: boolean) => Promise<void>
  }

  it('数据返回前展示 KPI 与图表骨架，且不使用整页 loading', async () => {
    overviewState.manual = true
    const wrapper = mountView('overview')
    await flushPromises()

    expect(wrapper.find('[data-test="overview-skeleton"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="overview-chart-skeleton"]').exists()).toBe(true)
    expect(wrapper.find('.el-loading-mask').exists()).toBe(false)

    overviewState.pending.forEach((resolve) => resolve())
    await flushPromises()
    expect(wrapper.find('[data-test="overview-skeleton"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="overview-chart-skeleton"]').exists()).toBe(false)
  })

  it('同参数并发只发一次请求（短期缓存与并发合并）', async () => {
    const wrapper = mountView('overview')
    await flushPromises()
    const before = calls.overview.length

    const vm = wrapper.vm as unknown as OverviewVm
    vm.loadOverview()
    vm.loadOverview()
    await flushPromises()

    expect(calls.overview.length).toBe(before)
  })

  it('手动刷新绕过缓存并重新请求', async () => {
    const wrapper = mountView('overview')
    await flushPromises()
    const before = calls.overview.length

    await (wrapper.vm as unknown as OverviewVm).loadOverview(true)
    await flushPromises()

    expect(calls.overview.length).toBe(before + 1)
  })

  it('快速切换时间时只保留最后一次响应', async () => {
    const wrapper = mountView('overview')
    await flushPromises()
    overviewState.manual = true
    const vm = wrapper.vm as unknown as OverviewVm
    const now = Date.now()

    vm.timeRange.key = 'custom'
    vm.timeRange.start = new Date(now - 7_200_000).toISOString()
    vm.timeRange.end = new Date(now - 3_600_000).toISOString()
    await flushPromises()

    vm.timeRange.start = new Date(now - 10_800_000).toISOString()
    vm.timeRange.end = new Date(now - 7_200_000).toISOString()
    await flushPromises()
    expect(overviewState.pending.length).toBe(2)

    // 后发请求先返回、先发请求后返回：旧响应必须被丢弃
    overviewState.pending[1]()
    overviewState.pending[0]()
    await flushPromises()

    expect(vm.overview?.start).toBe(vm.timeRange.start)
  })
})

describe('实例详情 · 会话默认原始数据（v2.1-E5）', () => {
  it('默认进入会话页落在原始数据子页', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()

    expect((wrapper.vm as unknown as { sessionView: string }).sessionView).toBe('raw')
    expect(wrapper.find('session-raw-table-stub').exists()).toBe(true)
    expect(wrapper.find('session-summary-table-stub').exists()).toBe(false)
  })

  it('URL 指定 view=summary 时保留汇总数据子页', async () => {
    const wrapper = mountView('sessions', {}, { view: 'summary' })
    await flushPromises()

    expect((wrapper.vm as unknown as { sessionView: string }).sessionView).toBe('summary')
    expect(wrapper.find('session-summary-table-stub').exists()).toBe(true)
  })

  it('手动切换子页后同步 URL 中的 view', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()

    ;(wrapper.vm as unknown as { sessionView: string }).sessionView = 'summary'
    await flushPromises()

    expect(router.replace).toHaveBeenCalledWith({
      query: { tab: 'sessions', view: 'summary' },
    })
  })
})

describe('实例详情 · 会话四范围与实例切换（1.2）', () => {
  interface SessionVm {
    rawRangeKey: string
    rawStart: string
    rawEnd: string
    rawFilters: Record<string, unknown>
    blockingOnly: boolean
    sessionRawPage: number
    onSessionPresetChange: (view: 'raw' | 'summary') => void
    applyRawFilters: (value: Record<string, unknown>) => void
    onSessionRawPageChange: (page: number) => void
    loadSessionRaw: (resetPage?: boolean) => Promise<void>
    sessionRaw: { start?: string; total?: number } | null
    sessionRawLoading: boolean
  }

  const emptyFilters = {
    db_user: '',
    client_addr: '',
    database_name: '',
    active_only: false,
    wait_event: '',
    wait_class: '',
    sql_keyword: '',
  }

  it('四个时间快捷项按自然日生成参数并携带 blocking_only', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionVm

    // 只伪造 Date，保持 setTimeout 真实，避免 flushPromises 挂起
    vi.useFakeTimers({ toFake: ['Date'] })
    const now = new Date('2026-12-18T10:30:00+08:00')
    vi.setSystemTime(now)
    vm.blockingOnly = true

    for (const key of ['today', 'yesterday', 'beforeYesterday', '7d'] as const) {
      vm.rawRangeKey = key
      vm.onSessionPresetChange('raw')
      await flushPromises()

      const params = calls.sessionRaw.at(-1) as { start: string; end: string; blocking_only: boolean }
      const expected = resolveRange(key, null, null, now)
      expect(params.start, key).toBe(expected.start.toISOString())
      expect(params.end, key).toBe(expected.end.toISOString())
      expect(params.blocking_only, key).toBe(true)
      expect(vm.rawStart, key).toBe(expected.start.toISOString())
    }
    vi.useRealTimers()
  })

  it('翻页保留时间范围、阻塞开关与筛选', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionVm

    vm.blockingOnly = true
    vm.rawRangeKey = '7d'
    vm.onSessionPresetChange('raw')
    await flushPromises()
    vm.applyRawFilters({
      ...emptyFilters,
      db_user: 'alice',
      wait_event: 'Lock',
      active_only: true,
    })
    await flushPromises()

    vm.onSessionRawPageChange(2)
    await flushPromises()

    const params = calls.sessionRaw.at(-1) as Record<string, unknown>
    expect(params.page).toBe(2)
    expect(params.start).toBe(vm.rawStart)
    expect(params.end).toBe(vm.rawEnd)
    expect(params.blocking_only).toBe(true)
    expect(params.db_user).toBe('alice')
    expect(params.wait_event).toBe('Lock')
    expect(params.active_only).toBe(true)
  })

  it('快速切换时间范围只应用最后一次响应', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionVm

    sessionState.manualRaw = true
    vm.rawRangeKey = 'today'
    vm.onSessionPresetChange('raw')
    await flushPromises()
    const firstStart = vm.rawStart

    vm.rawRangeKey = '7d'
    vm.onSessionPresetChange('raw')
    await flushPromises()
    const secondStart = vm.rawStart
    expect(firstStart).not.toBe(secondStart)
    expect(sessionState.pendingRaw.length).toBe(2)

    // 后发请求先返回、先发请求后返回：旧响应必须被丢弃
    sessionState.pendingRaw[1]()
    sessionState.pendingRaw[0]()
    await flushPromises()

    expect(vm.sessionRaw?.start).toBe(secondStart)
    expect(vm.sessionRawLoading).toBe(false)
  })

  it('实例 id 变化后重新加载并重置页码与快照定位', async () => {
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as SessionVm

    vm.onSessionRawPageChange(3)
    await flushPromises()
    expect((calls.sessionRaw.at(-1) as Record<string, unknown>).page).toBe(3)

    await wrapper.setProps({ id: '2' })
    await flushPromises()

    const latest = calls.sessionRaw.at(-1) as Record<string, unknown>
    expect(calls.sessionRawIds.at(-1)).toBe(2)
    expect(latest.page).toBe(1)
    expect(vm.sessionRawPage).toBe(1)
    expect(vm.rawFilters.db_user).toBe('')
  })
})

describe('实例详情 · 阻塞汇总与下钻（1.2）', () => {
  interface DrillVm {
    sessionView: 'summary' | 'raw'
    blockingOnly: boolean
    onBlockingOnlyChange: (value: boolean) => void
    loadSessionSummary: () => Promise<void>
    onSummaryDrill: (item: Record<string, unknown>) => void
  }

  const summaryRow = {
    sql_text: 'SELECT * FROM orders',
    database_name: 'db1',
    wait_count: 3,
    sql_hash: 12345,
    first_ts: '2026-01-01T10:00:00Z',
    last_ts: '2026-01-01T10:00:30Z',
  }

  it('汇总页「仅阻塞会话」开关驱动当前子页请求', async () => {
    summaryState.items = [summaryRow]
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as DrillVm

    vm.sessionView = 'summary'
    vm.onBlockingOnlyChange(true)
    await flushPromises()
    expect((calls.sessionSummary.at(-1) as Record<string, unknown>).blocking_only).toBe(true)

    vm.sessionView = 'raw'
    vm.onBlockingOnlyChange(false)
    await flushPromises()
    expect((calls.sessionRaw.at(-1) as Record<string, unknown>).blocking_only).toBe(false)
  })

  it('汇总行「查看明细」按时间边界与 SQL 指纹下钻', async () => {
    summaryState.items = [summaryRow]
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as DrillVm

    vm.sessionView = 'summary'
    await flushPromises()
    vm.onSummaryDrill(summaryRow)
    await flushPromises()

    const params = calls.sessionRaw.at(-1) as Record<string, unknown>
    expect(vm.sessionView).toBe('raw')
    expect(params.start).toBe('2026-01-01T09:59:59.000Z')
    expect(params.end).toBe('2026-01-01T10:00:31.000Z')
    expect(params.sql_hash).toBe(12345)
    expect(params.database_name).toBe('db1')
    expect(wrapper.find('[data-test="drill-banner"]').exists()).toBe(true)

    await wrapper.find('[data-test="drill-clear"]').trigger('click')
    await flushPromises()
    expect(vm.sessionView).toBe('summary')
  })

  it('缺少 SQL 指纹时下钻退化为时间窗 + 数据库并提示精度', async () => {
    const row = { ...summaryRow, sql_hash: null }
    summaryState.items = [row]
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as DrillVm

    vm.sessionView = 'summary'
    await flushPromises()
    vm.onSummaryDrill(row)
    await flushPromises()

    const params = calls.sessionRaw.at(-1) as Record<string, unknown>
    expect(params.sql_hash).toBeUndefined()
    expect(params.database_name).toBe('db1')
    expect(wrapper.find('[data-test="drill-banner"]').text()).toContain('精度较粗')
  })

  it('缺少采样时间的汇总行不下钻', async () => {
    const row = { ...summaryRow, first_ts: null, last_ts: null }
    const wrapper = mountView('sessions')
    await flushPromises()
    const vm = wrapper.vm as unknown as DrillVm

    const before = calls.sessionRaw.length
    vm.sessionView = 'summary'
    await flushPromises()
    vm.onSummaryDrill(row)
    await flushPromises()

    expect(calls.sessionRaw.length).toBe(before)
    expect(vm.sessionView).toBe('summary')
  })

  // ---- 1.3 P6：AI 诊断关联日志勾选 ----
  it('全局开关关闭时「关联日志」勾选框禁用且不提交 include_logs', async () => {
    vi.mocked(aiApi.create).mockResolvedValue({ data: { id: 7 } } as never)
    const wrapper = mountView('overview')
    await flushPromises()

    const checkbox = wrapper.find('[data-test="ai-include-logs"]')
    expect(checkbox.exists()).toBe(true)
    expect(checkbox.classes()).toContain('is-disabled')

    await wrapper.findAll('button').find((btn) => btn.text().includes('AI 诊断'))!.trigger('click')
    await flushPromises()

    expect(aiApi.create).toHaveBeenCalledTimes(1)
    expect(vi.mocked(aiApi.create).mock.calls[0][0].include_logs).toBe(false)
  })

  it('全局开启且勾选后诊断请求 include_logs=true', async () => {
    vi.mocked(settingsApi.all).mockResolvedValue({ data: { ai_include_logs: true } } as never)
    vi.mocked(aiApi.create).mockResolvedValue({ data: { id: 8 } } as never)
    const wrapper = mountView('overview')
    await flushPromises()

    const vm = wrapper.vm as unknown as { includeLogs: boolean }
    expect(vm.includeLogs).toBe(false)
    const checkbox = wrapper.find('[data-test="ai-include-logs"]')
    expect(checkbox.classes()).not.toContain('is-disabled')
    await checkbox.find('input').setValue(true)
    await flushPromises()
    await wrapper.findAll('button').find((btn) => btn.text().includes('AI 诊断'))!.trigger('click')
    await flushPromises()

    expect(vi.mocked(aiApi.create).mock.calls.at(-1)![0].include_logs).toBe(true)
  })
})

