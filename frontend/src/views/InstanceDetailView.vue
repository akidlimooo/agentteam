<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter, type LocationQueryRaw } from 'vue-router'
import { ElMessage } from 'element-plus'
import { instancesApi, type Instance } from '@/api/instances'
import { TYPE_LABELS, type DBType } from '@/api/assets'
import {
  instanceDetailApi,
  type OverviewResponse,
  type SessionDrawerData,
  type SessionRawItem,
  type SessionRawParams,
  type SessionRawResponse,
  type SessionSummaryItem,
  type SessionSummaryParams,
  type SessionSummaryResponse,
  type WaitEventOption,
  type WaitSessionsResponse,
  type WaitsResponse,
} from '@/api/instanceDetail'
import { aiApi } from '@/api/ai'
import { settingsApi } from '@/api/settings'
import { apiErrorMessage } from '@/api/client'
import { cachedRequest, invalidateRequestCache } from '@/utils/requestCache'
import { usePageTimeRange } from '@/composables/usePageTimeRange'
import { formatBytes, formatNumber, formatPercent, shortSql } from '@/utils/format'
import {
  formatDateTime,
  formatDuration,
  RANGE_OPTIONS,
  resolveRange,
  type RangeKey,
} from '@/utils/time'
import KpiCard from '@/components/KpiCard.vue'
import TimeRangeBar from '@/components/TimeRangeBar.vue'
import TrendChart from '@/components/TrendChart.vue'
import WaitTopList from '@/components/WaitTopList.vue'
import SessionDrawer from '@/components/SessionDrawer.vue'
import SessionSummaryTable from '@/components/SessionSummaryTable.vue'
import SessionRawTable from '@/components/SessionRawTable.vue'
import SessionFilterPanel, { type SessionFilterValues } from '@/components/SessionFilterPanel.vue'
import LogPanel from '@/components/LogPanel.vue'

const props = defineProps<{ id: string }>()

const route = useRoute()
const router = useRouter()
// 概览 / 等待事件使用页内独立时间，会话子页仍使用自己的时间控件
const {
  range: timeRange,
  params: timeParams,
  label: timeLabel,
  setValue: setTimeRange,
} = usePageTimeRange('today')

const TAB_KEYS = ['overview', 'sessions', 'waits', 'logs'] as const
type TabKey = (typeof TAB_KEYS)[number]

function initialTab(): TabKey {
  const tab = route.query.tab
  return typeof tab === 'string' && (TAB_KEYS as readonly string[]).includes(tab)
    ? (tab as TabKey)
    : 'overview'
}

const instanceId = computed(() => Number(props.id))
const activeTab = ref<TabKey>(initialTab())
const instance = ref<Instance | null>(null)

const overview = ref<OverviewResponse | null>(null)
const waits = ref<WaitsResponse | null>(null)
const waitSessions = ref<WaitSessionsResponse | null>(null)
const sessionSummary = ref<SessionSummaryResponse | null>(null)
const sessionRaw = ref<SessionRawResponse | null>(null)

const overviewLoading = ref(false)
/** v2.5：概览请求序号，用于丢弃过期响应 */
let overviewRequestSeq = 0
const waitsLoading = ref(false)
const waitSessionsLoading = ref(false)
const sessionSummaryLoading = ref(false)
const sessionRawLoading = ref(false)
/** 1.2：会话子页请求序号，用于丢弃过期响应（与概览同口径） */
let sessionSummaryRequestSeq = 0
let sessionRawRequestSeq = 0
const aiLoading = ref(false)

const waitSessionsPage = ref(1)
const waitSessionsPageSize = ref(50)
const waitSessionsSort = reactive<{ sort_by: 'wait_ms' | 'ts'; sort_order: 'asc' | 'desc' }>({
  sort_by: 'wait_ms',
  sort_order: 'desc',
})

/** v2.1：会话页默认「原始数据」；URL 显式 view=summary 时保留汇总数据 */
function initialSessionView(): 'summary' | 'raw' {
  return route.query.view === 'summary' ? 'summary' : 'raw'
}
const sessionView = ref<'summary' | 'raw'>(initialSessionView())
/** v2.1：趋势图跳转带入的快照时刻（exact 查询） */
const snapshotAt = ref<string | null>(
  typeof route.query.at === 'string' && route.query.at ? route.query.at : null,
)
/** v2.4：原始/汇总两页各自独立的时间快捷项与起止时间，互不影响 */
const SESSION_DEFAULT_RANGE: RangeKey = '10s'
function initialRange(key: RangeKey): { start: string; end: string } {
  const { start, end } = resolveRange(key)
  return { start: start.toISOString(), end: end.toISOString() }
}
const rawInitial = initialRange(SESSION_DEFAULT_RANGE)
const rawRangeKey = ref<RangeKey>(SESSION_DEFAULT_RANGE)
const rawStart = ref<string>(rawInitial.start)
const rawEnd = ref<string>(rawInitial.end)
const summaryInitial = initialRange(SESSION_DEFAULT_RANGE)
const summaryRangeKey = ref<RangeKey>(SESSION_DEFAULT_RANGE)
const summaryStart = ref<string>(summaryInitial.start)
const summaryEnd = ref<string>(summaryInitial.end)
const sessionSummaryPage = ref(1)
const sessionSummaryPageSize = ref(100)
const sessionSummarySort = reactive<{ sort_by: string; sort_order: 'asc' | 'desc' }>({
  sort_by: 'avg_wait_ms',
  sort_order: 'desc',
})
const sessionRawPage = ref(1)
const sessionRawPageSize = ref(100)
const sessionRawSort = reactive<{ sort_by: 'ts' | 'wait_ms'; sort_order: 'asc' | 'desc' }>({
  sort_by: 'ts',
  sort_order: 'desc',
})
const blockingOnly = ref(false)
/** 1.2：汇总行下钻目标（时间窗 + 可选 SQL 指纹/数据库），与快照定位互斥 */
const drillTarget = ref<{
  start: string
  end: string
  sql_hash?: number
  database_name?: string
} | null>(null)
/** v2.4：汇总页默认按快照原样 SQL 分组，开启后按参数化 SQL 模板归并 */
const parameterizeSql = ref(false)

function onParameterizeSqlChange() {
  loadSessionSummary()
}

function emptySessionFilters(): SessionFilterValues {
  return {
    db_user: '',
    client_addr: '',
    database_name: '',
    active_only: false,
    wait_event: '',
    wait_class: '',
    sql_keyword: '',
  }
}

// 汇总/原始两个子页各自维护独立筛选条件
const summaryFilters = ref<SessionFilterValues>(emptySessionFilters())
const rawFilters = ref<SessionFilterValues>(emptySessionFilters())
const summaryFilterVisible = ref(false)
const rawFilterVisible = ref(false)

const sqlDialogVisible = ref(false)
const sqlPreviewText = ref('')
const sqlPreviewLimit = ref<number | null>(null)

const drawerVisible = ref(false)
const selectedSession = ref<SessionDrawerData | null>(null)

const filters = reactive({
  db_user: '',
  client_addr: '',
  wait_class: '',
  wait_event: '',
  status: '',
  search: '',
  // 时间窗口：[开始, 结束]；空数组表示不限制
  timeWindow: [] as string[],
})

const waitEventOptions = ref<WaitEventOption[]>([])

const overviewCards = computed<
  { title: string; value: string; hint?: string; tone?: 'default' | 'danger' | 'warning' | 'success' }[]
>(() => {
  const latest = overview.value?.latest ?? {}
  return [
    {
      title: '连接数',
      value: formatNumber(latest.connections_total, 0),
      hint: `会话 ${formatNumber(latest.sessions_active, 0)} 个`,
    },
    {
      title: '活跃会话',
      value: formatNumber(latest.sessions_active, 0),
      hint: '当前活跃会话数',
    },
    {
      title: '阻塞会话',
      value: formatNumber(latest.blocking_sessions, 0),
      tone: (latest.blocking_sessions ?? 0) > 0 ? 'danger' : 'default',
      hint: (latest.blocking_sessions ?? 0) > 0 ? '存在阻塞' : '无阻塞',
    },
    { title: 'QPS', value: formatNumber(latest.qps, 2) },
    { title: 'TPS', value: formatNumber(latest.tps, 2) },
    {
      title: '缓存命中率',
      value: latest.cache_hit_ratio === undefined ? '-' : formatPercent(latest.cache_hit_ratio),
    },
    { title: '慢查询', value: formatNumber(latest.slow_queries, 0) },
    {
      title: '连接使用率',
      value:
        latest.connections_used_pct === undefined ? '-' : formatPercent(latest.connections_used_pct),
    },
    {
      title: '容量使用率',
      value: latest.capacity_used_pct === undefined ? '-' : formatPercent(latest.capacity_used_pct),
    },
    { title: '数据量', value: formatBytes(latest.database_size_bytes) },
  ]
})

const overviewSeries = computed(() => {  const series = overview.value?.series ?? {}
  return [
    { name: '活跃会话', points: series.sessions_active ?? [] },
    { name: '阻塞会话', points: series.blocking_sessions ?? [] },
    { name: 'QPS', points: series.qps ?? [] },
  ]
})

const drawerSqlSourceLimit = computed(
  () =>
    sessionRaw.value?.sql_source_limit ??
    sessionSummary.value?.sql_source_limit ??
    waitSessions.value?.sql_source_limit ??
    null,
)

const waitsTrendSeries = computed(() => {
  const buckets = new Map<string, Map<string, number>>()
  for (const point of waits.value?.trend ?? []) {
    if (!buckets.has(point.wait_class)) buckets.set(point.wait_class, new Map())
    buckets.get(point.wait_class)!.set(point.ts, point.total_ms)
  }
  return Array.from(buckets.entries()).map(([waitClass, values]) => ({
    name: waitClass,
    points: Array.from(values.entries())
      .map(([ts, value]) => ({ ts, value }))
      .sort((a, b) => a.ts.localeCompare(b.ts)),
  }))
})

async function loadInstance() {
  try {
    const { data } = await instancesApi.get(instanceId.value)
    instance.value = data
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

async function loadOverview(force = false) {
  // v2.5：快速切换时间时只保留最后一次响应，避免旧数据覆盖新数据
  const seq = ++overviewRequestSeq
  overviewLoading.value = true
  try {
    // v2.1：趋势图使用原始快照点，图点与跳转明细一一对应
    const params = { ...timeParams.value, points: 'raw' as const }
    const key = `overview:${instanceId.value}:${params.start}:${params.end}:raw`
    if (force) invalidateRequestCache(key)
    const { data } = await cachedRequest(
      key,
      () => instanceDetailApi.overview(instanceId.value, params),
      5_000,
    )
    if (seq !== overviewRequestSeq) return
    overview.value = data
  } catch (error) {
    if (seq === overviewRequestSeq) ElMessage.error(apiErrorMessage(error))
  } finally {
    if (seq === overviewRequestSeq) overviewLoading.value = false
  }
}

/** v2.5：手动刷新跳过短期缓存，强制取最新数据。 */
function refreshCurrentTab() {
  if (activeTab.value === 'overview') {
    loadOverview(true)
    return
  }
  loadTab(activeTab.value)
}

function currentWindow(): { start?: string; end?: string } {
  const [start, end] = filters.timeWindow
  return start && end ? { start, end } : {}
}

/** 该子页的起止时间（选择快捷项时已固定写入）。 */
function pageRange(view: 'raw' | 'summary'): { start: string; end: string } {
  return view === 'raw'
    ? { start: rawStart.value, end: rawEnd.value }
    : { start: summaryStart.value, end: summaryEnd.value }
}

function setPageRange(view: 'raw' | 'summary', start: string, end: string) {
  if (view === 'raw') {
    rawStart.value = start
    rawEnd.value = end
  } else {
    summaryStart.value = start
    summaryEnd.value = end
  }
}

const RANGE_INVALID_MESSAGE = '开始时间必须早于结束时间'

/** 该子页的查询窗口：起止由时间控件维护，非法区间返回 null。 */
function pageWindow(view: 'raw' | 'summary'): { start: string; end: string } | null {
  const { start, end } = pageRange(view)
  if (!start || !end) return null
  if (new Date(start).getTime() >= new Date(end).getTime()) return null
  return { start, end }
}

async function loadSessionSummary(resetPage = true) {
  const windowParams = pageWindow('summary')
  if (!windowParams) {
    ElMessage.warning(RANGE_INVALID_MESSAGE)
    return
  }
  if (resetPage) sessionSummaryPage.value = 1
  // 1.2：请求序号保护，快速切换时间范围时丢弃过期响应
  const seq = ++sessionSummaryRequestSeq
  sessionSummaryLoading.value = true
  try {
    const { data } = await instanceDetailApi.sessionSummary(instanceId.value, {
      ...windowParams,
      ...filterParams(summaryFilters.value),
      parameterize_sql: parameterizeSql.value,
      blocking_only: blockingOnly.value,
      page: sessionSummaryPage.value,
      page_size: sessionSummaryPageSize.value,
      sort_by: sessionSummarySort.sort_by,
      sort_order: sessionSummarySort.sort_order,
    })
    if (seq !== sessionSummaryRequestSeq) return
    sessionSummary.value = data
  } catch (error) {
    if (seq === sessionSummaryRequestSeq) ElMessage.error(apiErrorMessage(error))
  } finally {
    if (seq === sessionSummaryRequestSeq) sessionSummaryLoading.value = false
  }
}

async function loadSessionRaw(resetPage = true) {
  // 快照下钻与汇总下钻都不受自定义区间影响
  const drill = drillTarget.value
  const windowParams = snapshotAt.value || drill ? null : pageWindow('raw')
  if (!snapshotAt.value && !drill && !windowParams) {
    ElMessage.warning(RANGE_INVALID_MESSAGE)
    return
  }
  if (resetPage) sessionRawPage.value = 1
  // 1.2：请求序号保护，快速切换时间范围时丢弃过期响应
  const seq = ++sessionRawRequestSeq
  sessionRawLoading.value = true
  try {
    const filtersPayload = filterParams(rawFilters.value)
    // 下钻时数据库/SQL 指纹以汇总行为准
    const drillParams: Partial<SessionRawParams> = {}
    if (drill?.database_name) drillParams.database_name = drill.database_name
    if (drill?.sql_hash !== undefined) drillParams.sql_hash = drill.sql_hash
    const windowOrSnapshot: Partial<SessionRawParams> = snapshotAt.value
      ? { at: snapshotAt.value, exact: true }
      : drill
        ? { start: drill.start, end: drill.end }
        : windowParams!
    const params: SessionRawParams = {
      ...windowOrSnapshot,
      blocking_only: blockingOnly.value,
      // v2.3：普通列表由后端固定过滤监控账号与空 SQL 历史会话；快照下钻展示全部
      ...filtersPayload,
      ...drillParams,
      page: sessionRawPage.value,
      page_size: sessionRawPageSize.value,
      sort_by: sessionRawSort.sort_by,
      sort_order: sessionRawSort.sort_order,
    }
    const { data } = await instanceDetailApi.sessionRaw(instanceId.value, params)
    if (seq !== sessionRawRequestSeq) return
    sessionRaw.value = data
  } catch (error) {
    if (seq === sessionRawRequestSeq) ElMessage.error(apiErrorMessage(error))
  } finally {
    if (seq === sessionRawRequestSeq) sessionRawLoading.value = false
  }
}

/** 仅保留非空筛选值，空白值不参与服务端过滤。 */
/** 仅保留非空筛选值；活跃开关打开时传 active_only。 */
function filterParams(source: SessionFilterValues): Partial<SessionSummaryParams> {
  const params: Partial<SessionSummaryParams> = {}
  if (source.db_user.trim()) params.db_user = source.db_user.trim()
  if (source.client_addr.trim()) params.client_addr = source.client_addr.trim()
  if (source.database_name.trim()) params.database_name = source.database_name.trim()
  if (source.wait_event.trim()) params.wait_event = source.wait_event.trim()
  if (source.wait_class.trim()) params.wait_class = source.wait_class.trim()
  if (source.sql_keyword.trim()) params.sql_keyword = source.sql_keyword.trim()
  if (source.active_only) params.active_only = true
  return params
}

function applySummaryFilters(value: SessionFilterValues) {
  summaryFilters.value = { ...value }
  loadSessionSummary()
}

function resetSummaryFilters() {
  summaryFilters.value = emptySessionFilters()
  loadSessionSummary()
}

function applyRawFilters(value: SessionFilterValues) {
  rawFilters.value = { ...value }
  loadSessionRaw()
}

function resetRawFilters() {
  rawFilters.value = emptySessionFilters()
  loadSessionRaw()
}

function querySessions() {
  loadSessionSummary()
  loadSessionRaw()
}

/** 选择快捷项：按当前时刻计算一次起止并填入输入框，然后按该页重新查询。 */
function onSessionPresetChange(view: 'raw' | 'summary') {
  const key = view === 'raw' ? rawRangeKey.value : summaryRangeKey.value
  if (key !== 'custom') {
    const { start, end } = initialRange(key)
    setPageRange(view, start, end)
  }
  snapshotAt.value = null
  drillTarget.value = null
  if (view === 'raw') loadSessionRaw()
  else loadSessionSummary()
}

/** 手动修改起止时间：切「自定义」，合法才查询，非法提示并阻止。 */
function onSessionTimeChange(view: 'raw' | 'summary') {
  const key = view === 'raw' ? rawRangeKey : summaryRangeKey
  key.value = 'custom'
  const { start, end } = pageRange(view)
  if (!start || !end) return
  if (new Date(start).getTime() >= new Date(end).getTime()) {
    ElMessage.warning(RANGE_INVALID_MESSAGE)
    return
  }
  snapshotAt.value = null
  drillTarget.value = null
  if (view === 'raw') loadSessionRaw()
  else loadSessionSummary()
}

/** 手动点击「查询」：以当前时间范围为准，清除趋势图带入的快照定位 */
function onManualQuery() {
  if (pageWindow('raw') === null || pageWindow('summary') === null) {
    ElMessage.warning(RANGE_INVALID_MESSAGE)
    return
  }
  snapshotAt.value = null
  drillTarget.value = null
  querySessions()
}

function clearSnapshot() {
  snapshotAt.value = null
  loadSessionRaw()
}

/** 1.2：汇总行下钻——切到原始数据并按该行时间边界（±1 秒）+ 指纹/数据库过滤 */
function onSummaryDrill(item: SessionSummaryItem) {
  const first = item.first_ts ? new Date(item.first_ts).getTime() : Number.NaN
  const last = item.last_ts ? new Date(item.last_ts).getTime() : Number.NaN
  if (!Number.isFinite(first) || !Number.isFinite(last)) {
    ElMessage.warning('该汇总行缺少采样时间，无法下钻')
    return
  }
  drillTarget.value = {
    start: new Date(first - 1000).toISOString(),
    end: new Date(last + 1000).toISOString(),
    sql_hash: item.sql_hash ?? undefined,
    database_name: item.database_name ?? undefined,
  }
  snapshotAt.value = null
  sessionRawPage.value = 1
  sessionView.value = 'raw'
  loadSessionRaw()
}

function clearDrill() {
  drillTarget.value = null
  sessionView.value = 'summary'
}

/** 概览趋势图点击：留在当前实例详情，切到会话原始数据并定位到该快照时刻 */
function onOverviewPointClick(payload: { ts: string }) {
  // 1.1：时间栏同步为「快照 ±5 秒」，所有可下钻图表共用该入口
  applySnapshotRange(payload.ts)
  // 同一路由仅改 query 不会重新挂载组件，这里直接同步页面状态，保证点击立即生效
  suppressSessionViewSync = true
  snapshotAt.value = payload.ts
  sessionView.value = 'raw'
  activeTab.value = 'sessions'
  router.push({
    query: { ...route.query, tab: 'sessions', view: 'raw', at: payload.ts },
  })
  // 跳转自身已写入 URL，跳过本次子页 watcher 的 replace，避免覆盖 at 参数
  void nextTick(() => {
    suppressSessionViewSync = false
  })
}

/** 1.1：下钻统一下钻入口——页面时间范围 = 快照时刻 ±seconds 秒（毫秒运算后转 ISO，秒级对齐） */
function applySnapshotRange(ts: string, seconds = 5) {
  const center = new Date(ts).getTime()
  if (!Number.isFinite(center)) return
  setTimeRange({
    key: 'custom',
    start: new Date(center - seconds * 1000).toISOString(),
    end: new Date(center + seconds * 1000).toISOString(),
  })
}

function onSessionSummarySortChange(payload: { prop: string | null; order: string | null }) {
  sessionSummarySort.sort_by = payload.prop || 'avg_wait_ms'
  sessionSummarySort.sort_order = payload.order === 'ascending' ? 'asc' : 'desc'
  loadSessionSummary(false)
}

function onSessionSummaryPageChange(page: number) {
  sessionSummaryPage.value = page
  loadSessionSummary(false)
}

function onSessionSummarySizeChange(size: number) {
  sessionSummaryPageSize.value = size
  loadSessionSummary()
}

function onSessionRawSortChange(payload: { prop: string | null; order: string | null }) {
  sessionRawSort.sort_by = payload.prop === 'wait_ms' ? 'wait_ms' : 'ts'
  sessionRawSort.sort_order = payload.order === 'ascending' ? 'asc' : 'desc'
  loadSessionRaw(false)
}

function onSessionRawPageChange(page: number) {
  sessionRawPage.value = page
  loadSessionRaw(false)
}

function onSessionRawSizeChange(size: number) {
  sessionRawPageSize.value = size
  loadSessionRaw()
}

function onBlockingOnlyChange(value: boolean) {
  blockingOnly.value = value
  if (sessionView.value === 'summary') loadSessionSummary()
  else loadSessionRaw()
}

function openRawSession(row: SessionRawItem) {
  selectedSession.value = {
    session_id: row.session_id,
    status: row.status,
    wait_event: row.wait_event,
    wait_ms: row.wait_ms ?? 0,
    blocking_session_id: row.blocker_session_id ?? null,
    sql_text: row.sql_text ?? null,
    database_name: row.database_name,
    cpu_delta_ms: row.cpu_delta_ms,
    logical_reads_delta: row.logical_reads_delta,
    blocker_session_id: row.blocker_session_id,
    blocker_sql: row.blocker_sql,
    blocked_sessions: row.blocked_sessions,
  }
  drawerVisible.value = true
}

function openSqlPreview(item: SessionSummaryItem) {
  sqlPreviewText.value = item.sql_text || '（无 SQL 文本）'
  sqlPreviewLimit.value = sessionSummary.value?.sql_source_limit ?? null
  sqlDialogVisible.value = true
}

async function loadWaits() {
  waitsLoading.value = true
  try {
    const { data } = await instanceDetailApi.waits(
      instanceId.value,
      {
        ...timeParams.value,
        ...currentWindow(),
        ...(filters.wait_event ? { event: filters.wait_event } : {}),
      },
      10,
    )
    waits.value = data
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    waitsLoading.value = false
  }
}

async function loadWaitSessions(resetPage = false) {
  if (resetPage) waitSessionsPage.value = 1
  waitSessionsLoading.value = true
  try {
    const { data } = await instanceDetailApi.waitSessions(instanceId.value, {
      ...currentWindow(),
      ...(filters.wait_event ? { event: filters.wait_event } : {}),
      page: waitSessionsPage.value,
      page_size: waitSessionsPageSize.value,
      sort_by: waitSessionsSort.sort_by,
      sort_order: waitSessionsSort.sort_order,
    })
    waitSessions.value = data
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    waitSessionsLoading.value = false
  }
}

function queryWaits() {
  loadWaits()
  loadWaitSessions(true)
}

function onWaitSessionsSortChange(payload: { prop: string | null; order: string | null }) {
  waitSessionsSort.sort_by = payload.prop === 'ts' ? 'ts' : 'wait_ms'
  waitSessionsSort.sort_order = payload.order === 'ascending' ? 'asc' : 'desc'
  loadWaitSessions(true)
}

function onWaitSessionsPageChange(page: number) {
  waitSessionsPage.value = page
  loadWaitSessions()
}

function onWaitSessionsSizeChange(size: number) {
  waitSessionsPageSize.value = size
  loadWaitSessions(true)
}

function isWaitSqlLimited(sql?: string | null) {
  const limit = waitSessions.value?.sql_source_limit
  return Boolean(limit && sql && sql.length >= limit)
}

async function loadWaitEventOptions() {
  try {
    const { data } = await instanceDetailApi.waitEvents(instanceId.value, {
      ...timeParams.value,
      ...currentWindow(),
    })
    waitEventOptions.value = data.items
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

function loadTab(tab: TabKey) {
  if (tab === 'overview') return loadOverview()
  if (tab === 'sessions') {
    loadWaitEventOptions()
    return querySessions()
  }
  if (tab === 'waits') {
    loadWaitEventOptions()
    loadWaits()
    return loadWaitSessions(true)
  }
  return
}

function onTabChange(name: unknown) {
  if (typeof name !== 'string' || !(TAB_KEYS as readonly string[]).includes(name)) return
  activeTab.value = name as TabKey
  const leavingSessions = name !== 'sessions'
  if (leavingSessions) {
    // 离开会话页时清除趋势图带入的快照定位，避免下次进入会话页仍停留在旧快照
    snapshotAt.value = null
  }
  const query: LocationQueryRaw = {}
  for (const [key, value] of Object.entries(route.query)) {
    if (leavingSessions && (key === 'at' || key === 'view')) continue
    query[key] = value
  }
  query.tab = name
  router.replace({ query })
}

function resetFilters() {
  filters.db_user = ''
  filters.client_addr = ''
  filters.wait_class = ''
  filters.wait_event = ''
  filters.status = ''
  filters.search = ''
  filters.timeWindow = []
  loadTab(activeTab.value)
}

// 1.3：AI 诊断关联日志（全局开关 + 本次勾选取「与」）
const aiLogsGlobal = ref(false)
const includeLogs = ref(false)

async function loadAiLogSetting() {
  try {
    const { data } = await settingsApi.all()
    aiLogsGlobal.value = Boolean(data.ai_include_logs)
  } catch {
    // 读取设置失败不影响诊断入口，按全局关闭处理
    aiLogsGlobal.value = false
  }
}

async function startDiagnosis() {
  aiLoading.value = true
  try {
    const { start, end } = timeParams.value
    const { data } = await aiApi.create({
      instance_id: instanceId.value,
      start,
      end,
      include_logs: aiLogsGlobal.value && includeLogs.value,
    })
    ElMessage.success('已发起 AI 诊断，正在生成报告')
    router.push(`/ai-reports/${data.id}`)
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    aiLoading.value = false
  }
}

watch(activeTab, (tab) => loadTab(tab))
// 1.2：同一路由切换到另一个实例时重新加载，并清空快照定位、页码与筛选，避免串数据
watch(
  () => props.id,
  () => {
    overviewRequestSeq += 1
    sessionSummaryRequestSeq += 1
    sessionRawRequestSeq += 1
    snapshotAt.value = null
    drillTarget.value = null
    sessionRawPage.value = 1
    sessionSummaryPage.value = 1
    rawFilters.value = emptySessionFilters()
    summaryFilters.value = emptySessionFilters()
    instance.value = null
    overview.value = null
    waits.value = null
    waitSessions.value = null
    sessionSummary.value = null
    sessionRaw.value = null
    overviewLoading.value = false
    sessionSummaryLoading.value = false
    sessionRawLoading.value = false
    loadInstance()
    loadTab(activeTab.value)
  },
)
// v2.1：会话子页切换同步到 URL，便于分享/返回时保持所在子页
let suppressSessionViewSync = false
watch(sessionView, (view) => {
  if (suppressSessionViewSync) return
  if (activeTab.value !== 'sessions') return
  router.replace({ query: { ...route.query, tab: 'sessions', view } })
})
watch(
  () => [timeRange.key, timeRange.start, timeRange.end],
  () => loadTab(activeTab.value),
)
watch(
  () => filters.timeWindow.join('|'),
  () => {
    if (activeTab.value === 'waits') {
      loadWaitEventOptions()
    }
  },
)

// 1.1：带 at 参数刷新/直链进入时，时间栏与快照保持一致；前进/后退同样生效
if (snapshotAt.value) applySnapshotRange(snapshotAt.value)
watch(
  () => route.query.at,
  (value) => {
    if (typeof value === 'string' && value) applySnapshotRange(value)
  },
)

onMounted(() => {
  loadInstance()
  loadTab(activeTab.value)
  loadAiLogSetting()
})
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h2 class="page-title">{{ instance?.name || `实例 #${instanceId}` }}</h2>
      <el-tag v-if="instance" size="small" class="db-type-text" data-test="instance-db-type">
        {{ TYPE_LABELS[instance.db_type as DBType] || instance.db_type }}
      </el-tag>
      <el-tag v-if="instance" :type="instance.enabled ? 'success' : 'info'" size="small">
        {{ instance.enabled ? '采集启用' : '采集停用' }}
      </el-tag>
      <span v-if="instance" class="page-subtitle">
        {{ instance.host }}:{{ instance.port }} · {{ instance.environment }} · 最近采集
        {{ formatDateTime(instance.last_collect_at) }}
      </span>
      <div class="page-actions">
        <el-button
          size="small"
          :loading="overviewLoading && activeTab === 'overview'"
          @click="refreshCurrentTab"
        >刷新</el-button>
        <el-checkbox
          v-model="includeLogs"
          size="small"
          :disabled="!aiLogsGlobal"
          :title="aiLogsGlobal ? '本次诊断关联当前时间窗的日志（实时拉取、不落库）' : '需先在设置页开启「诊断关联日志」'"
          data-test="ai-include-logs"
        >关联日志</el-checkbox>
        <el-button size="small" type="primary" :loading="aiLoading" @click="startDiagnosis">
          AI 诊断
        </el-button>
      </div>
    </div>

    <el-alert
      v-if="instance?.last_error"
      type="error"
      :title="`最近采集失败：${instance.last_error}`"
      :closable="false"
      show-icon
      style="margin-bottom: 12px"
    />

    <el-tabs :model-value="activeTab" class="detail-tabs" @tab-change="onTabChange">
      <el-tab-pane label="概览" name="overview" />
      <el-tab-pane label="会话" name="sessions" />
      <el-tab-pane label="等待事件" name="waits" />
      <el-tab-pane label="日志" name="logs" />
    </el-tabs>

    <div
      v-if="activeTab === 'overview' || activeTab === 'waits'"
      class="detail-time-bar"
      :class="{ 'detail-time-bar--sticky': activeTab === 'overview' }"
      data-test="detail-time-bar"
    >
      <TimeRangeBar :model-value="timeRange" @update:model-value="setTimeRange" />
    </div>

    <div v-if="activeTab === 'overview'">
      <!-- v2.5：首屏先展示骨架，数据返回后填充，避免整页 loading 阻塞 -->
      <div v-if="!overview" class="kpi-grid" data-test="overview-skeleton">
        <div v-for="index in 10" :key="index" class="panel kpi-skeleton">
          <el-skeleton animated :rows="2" />
        </div>
      </div>
      <div v-else class="kpi-grid">
        <KpiCard
          v-for="card in overviewCards"
          :key="card.title"
          :title="card.title"
          :value="card.value"
          :hint="card.hint"
          :tone="card.tone || 'default'"
        />
      </div>
      <section class="panel">
        <div class="panel-title">指标趋势（{{ timeLabel }}）</div>
        <el-skeleton
          v-if="!overview"
          data-test="overview-chart-skeleton"
          animated
          :rows="5"
        />
        <TrendChart
          v-else
          :series="overviewSeries"
          :height="'320px'"
          :area="true"
          clickable
          data-test="overview-trend"
          @point-click="onOverviewPointClick"
        />
      </section>
      <section class="panel" style="margin-top: 16px">
        <div class="panel-title">采集状态</div>
        <el-descriptions :column="3" border size="small">
          <el-descriptions-item label="最近采集">{{ formatDateTime(instance?.last_collect_at) }}</el-descriptions-item>
          <el-descriptions-item label="最近成功">{{ formatDateTime(instance?.last_success_at) }}</el-descriptions-item>
          <el-descriptions-item label="采集间隔">{{ instance?.current_interval_s || 5 }} 秒</el-descriptions-item>
          <el-descriptions-item label="连续失败">{{ instance?.consecutive_failures ?? 0 }} 次</el-descriptions-item>
          <el-descriptions-item label="采集总数">{{ instance?.total_collections ?? '-' }}</el-descriptions-item>
          <el-descriptions-item label="失败总数">{{ instance?.total_failures ?? '-' }}</el-descriptions-item>
        </el-descriptions>
      </section>
    </div>

    <div v-else-if="activeTab === 'sessions'">
      <el-tabs v-model="sessionView" class="session-subtabs" data-test="session-subtabs">
        <el-tab-pane label="汇总数据" name="summary" />
        <el-tab-pane label="原始数据" name="raw" />
      </el-tabs>

      <div
        v-if="sessionView === 'raw' && drillTarget"
        class="snapshot-banner"
        data-test="drill-banner"
      >
        <span>
          已按汇总行下钻：{{ formatDateTime(drillTarget.start) }} ~
          {{ formatDateTime(drillTarget.end) }}
          <template v-if="drillTarget.sql_hash">
            · SQL 指纹 {{ drillTarget.sql_hash }}
          </template>
          <template v-else>· 未按 SQL 指纹筛选（精度较粗）</template>
        </span>
        <el-button link type="primary" size="small" data-test="drill-clear" @click="clearDrill">
          返回汇总
        </el-button>
      </div>

      <div
        v-if="sessionView === 'raw' && snapshotAt && !sessionRaw?.snapshot_missing"
        class="snapshot-banner"
        data-test="snapshot-banner"
      >
        <span>
          快照时间：{{ formatDateTime(snapshotAt) }}，会话
          {{ sessionRaw?.total ?? 0 }} 条，阻塞 {{ sessionRaw?.blocking_total ?? 0 }} 条
        </span>
        <el-button link type="primary" size="small" data-test="snapshot-clear" @click="clearSnapshot">
          返回当前时间范围
        </el-button>
      </div>
      <div
        v-else-if="sessionView === 'raw' && sessionRaw?.snapshot_missing"
        class="snapshot-banner"
        data-test="snapshot-missing"
      >
        该时刻暂无会话快照
      </div>

      <section class="panel">
        <div class="filter-bar">
          <el-select
            v-if="sessionView === 'summary'"
            v-model="summaryRangeKey"
            style="width: 150px"
            data-test="session-range"
            @change="onSessionPresetChange('summary')"
          >
            <el-option
              v-for="item in RANGE_OPTIONS"
              :key="item.value"
              :label="item.label"
              :value="item.value"
            />
          </el-select>
          <el-select
            v-else
            v-model="rawRangeKey"
            style="width: 150px"
            data-test="session-range"
            @change="onSessionPresetChange('raw')"
          >
            <el-option
              v-for="item in RANGE_OPTIONS"
              :key="item.value"
              :label="item.label"
              :value="item.value"
            />
          </el-select>
          <span
            v-if="sessionView === 'summary'"
            class="custom-range"
            data-test="summary-time-range"
          >
            <el-date-picker
              v-model="summaryStart"
              type="datetime"
              placeholder="开始时间"
              value-format="YYYY-MM-DDTHH:mm:ssZ"
              style="width: 190px"
              @change="onSessionTimeChange('summary')"
            />
            <el-date-picker
              v-model="summaryEnd"
              type="datetime"
              placeholder="结束时间"
              value-format="YYYY-MM-DDTHH:mm:ssZ"
              style="width: 190px"
              @change="onSessionTimeChange('summary')"
            />
          </span>
          <span v-else class="custom-range" data-test="raw-time-range">
            <el-date-picker
              v-model="rawStart"
              type="datetime"
              placeholder="开始时间"
              value-format="YYYY-MM-DDTHH:mm:ssZ"
              style="width: 190px"
              @change="onSessionTimeChange('raw')"
            />
            <el-date-picker
              v-model="rawEnd"
              type="datetime"
              placeholder="结束时间"
              value-format="YYYY-MM-DDTHH:mm:ssZ"
              style="width: 190px"
              @change="onSessionTimeChange('raw')"
            />
          </span>
          <el-button type="primary" @click="onManualQuery">查询</el-button>
          <el-switch
            v-if="sessionView === 'summary'"
            v-model="blockingOnly"
            size="small"
            active-text="仅阻塞会话"
            data-test="summary-blocking-only"
            @change="onBlockingOnlyChange"
          />
          <el-switch
            v-if="sessionView === 'summary'"
            v-model="parameterizeSql"
            size="small"
            active-text="参数化SQL"
            data-test="summary-parameterize-sql"
            @change="onParameterizeSqlChange"
          />
          <el-button
            v-if="sessionView === 'summary'"
            data-test="summary-filter-toggle"
            @click="summaryFilterVisible = !summaryFilterVisible"
          >
            筛选
          </el-button>
        </div>

        <div v-if="sessionView === 'summary' && summaryFilterVisible" data-test="summary-filter-panel">
          <SessionFilterPanel
            :model-value="summaryFilters"
            :wait-event-options="waitEventOptions"
            :loading="sessionSummaryLoading"
            :sql-keyword-hint="parameterizeSql ? '匹配 SQL 模板' : '匹配 SQL 文本'"
            @apply="applySummaryFilters"
            @reset="resetSummaryFilters"
          />
        </div>

        <SessionSummaryTable
          v-if="sessionView === 'summary'"
          :items="sessionSummary?.items ?? []"
          :loading="sessionSummaryLoading"
          :unsupported-fields="sessionSummary?.unsupported_fields ?? []"
          :total="sessionSummary?.total ?? 0"
          :page="sessionSummaryPage"
          :page-size="sessionSummaryPageSize"
          @sort-change="onSessionSummarySortChange"
          @page-change="onSessionSummaryPageChange"
          @page-size-change="onSessionSummarySizeChange"
          @view-sql="openSqlPreview"
          @drill="onSummaryDrill"
        />

        <SessionRawTable
          v-else
          :items="sessionRaw?.items ?? []"
          :loading="sessionRawLoading"
          :blocking-only="blockingOnly"
          :unsupported-fields="sessionRaw?.unsupported_fields ?? []"
          :total="sessionRaw?.total ?? 0"
          :page="sessionRawPage"
          :page-size="sessionRawPageSize"
          @update:blocking-only="onBlockingOnlyChange"
          @sort-change="onSessionRawSortChange"
          @page-change="onSessionRawPageChange"
          @page-size-change="onSessionRawSizeChange"
          @view-session="openRawSession"
        >
          <template #toolbar-extra>
            <el-button size="small" data-test="raw-filter-toggle" @click="rawFilterVisible = !rawFilterVisible">
              筛选
            </el-button>
          </template>
          <template #toolbar-panel>
            <div v-if="rawFilterVisible" data-test="raw-filter-panel">
              <SessionFilterPanel
                :model-value="rawFilters"
                :wait-event-options="waitEventOptions"
                :loading="sessionRawLoading"
                sql-keyword-hint="匹配 SQL 原文"
                @apply="applyRawFilters"
                @reset="resetRawFilters"
              />
            </div>
          </template>
        </SessionRawTable>
      </section>
    </div>

    <div v-else-if="activeTab === 'waits'" v-loading="waitsLoading">
      <section class="panel" style="margin-bottom: 16px">
        <div class="filter-bar">
          <el-date-picker
            v-model="filters.timeWindow"
            type="datetimerange"
            range-separator="至"
            start-placeholder="开始时间"
            end-placeholder="结束时间"
            value-format="YYYY-MM-DDTHH:mm:ssZ"
            style="width: 360px"
            data-test="time-window"
          />
          <el-select
            v-model="filters.wait_event"
            placeholder="等待事件（可搜索）"
            filterable
            clearable
            style="width: 220px"
            data-test="wait-event"
          >
            <el-option
              v-for="item in waitEventOptions"
              :key="item.event_name"
              :label="item.event_name"
              :value="item.event_name"
            />
          </el-select>
          <el-button type="primary" @click="queryWaits()">查询</el-button>
          <el-button @click="resetFilters">重置</el-button>
        </div>
      </section>
      <div class="grid-2">
        <section class="panel">
          <div class="panel-title">
            <span>Top 等待事件</span>
            <el-tag size="small" type="info">
              {{ waits?.source === 'summary' ? '汇总数据' : '明细数据' }}
            </el-tag>
          </div>
          <WaitTopList :items="waits?.top ?? []" :limit="10" />
        </section>
        <section class="panel">
          <div class="panel-title">按类别汇总</div>
          <el-table :data="waits?.by_class ?? []" size="small">
            <el-table-column prop="wait_class" label="等待类别" />
            <el-table-column label="累计等待" width="120">
              <template #default="{ row }">{{ formatNumber(row.total_ms / 1000, 1) }}s</template>
            </el-table-column>
            <el-table-column prop="samples" label="采样数" width="90" />
          </el-table>
          <div v-if="(waits?.by_class ?? []).length === 0" class="empty-tip">暂无数据</div>
        </section>
      </div>
      <section class="panel" style="margin-top: 16px">
        <div class="panel-title">等待时长趋势（按类别）</div>
        <TrendChart :series="waitsTrendSeries" :height="'280px'" />
      </section>
      <section class="panel" style="margin-top: 16px" data-test="wait-sessions">
        <div class="panel-title">
          <span>会话明细</span>
          <span class="text-muted" style="font-size: 12px">
            共 {{ waitSessions?.total ?? 0 }} 条
          </span>
        </div>
        <el-table
          v-loading="waitSessionsLoading"
          :data="waitSessions?.items ?? []"
          size="small"
          row-key="session_id"
          @sort-change="onWaitSessionsSortChange"
        >
          <el-table-column type="expand">
            <template #default="{ row }">
              <div class="wait-sql-detail">
                <div v-if="isWaitSqlLimited(row.sql_text)" class="sql-limit-hint">
                  源库仅保留前 {{ waitSessions?.sql_source_limit }} 字符
                </div>
                <pre class="sql-full">{{ row.sql_text || '（无 SQL 文本）' }}</pre>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="采集时间" prop="ts" width="170" sortable="custom">
            <template #default="{ row }">{{ formatDateTime(row.ts) }}</template>
          </el-table-column>
          <el-table-column prop="session_id" label="会话 ID" width="110" />
          <el-table-column prop="db_user" label="数据库用户" width="120" show-overflow-tooltip />
          <el-table-column prop="client_addr" label="来源 IP" width="150" show-overflow-tooltip />
          <el-table-column prop="wait_event" label="等待事件" min-width="180" show-overflow-tooltip />
          <el-table-column label="等待时长" prop="wait_ms" width="110" sortable="custom">
            <template #default="{ row }">{{ formatDuration(row.wait_ms) }}</template>
          </el-table-column>
          <el-table-column label="SQL" min-width="240">
            <template #default="{ row }">
              <span class="sql-text">{{ shortSql(row.sql_text, 160) }}</span>
            </template>
          </el-table-column>
        </el-table>
        <el-pagination
          v-model:current-page="waitSessionsPage"
          v-model:page-size="waitSessionsPageSize"
          :page-sizes="[20, 50, 100, 200]"
          :total="waitSessions?.total ?? 0"
          layout="total, sizes, prev, pager, next"
          size="small"
          background
          class="wait-sessions-pager"
          @current-change="onWaitSessionsPageChange"
          @size-change="onWaitSessionsSizeChange"
        />
      </section>
    </div>

    <div v-else-if="activeTab === 'logs'">
      <LogPanel :instance-id="instanceId" />
    </div>

    <el-dialog v-model="sqlDialogVisible" title="SQL 全文" width="720px" data-test="sql-dialog">
      <div
        v-if="sqlPreviewLimit && sqlPreviewText.length >= sqlPreviewLimit"
        class="sql-limit-hint"
        data-test="sql-limit-hint"
      >
        源库仅保留前 {{ sqlPreviewLimit }} 字符
      </div>
      <pre class="sql-preview">{{ sqlPreviewText }}</pre>
    </el-dialog>

    <SessionDrawer
      v-model="drawerVisible"
      :session="selectedSession"
      :sql-source-limit="drawerSqlSourceLimit"
    />
  </div>
</template>

<style scoped>
.detail-tabs {
  margin-bottom: 4px;
}

/* v2.8：仅概览页时间栏吸顶，右对齐并与卡片形成层级 */
.detail-time-bar--sticky {
  position: sticky;
  top: 56px;
  z-index: 9;
  display: flex;
  justify-content: flex-end;
  margin: 12px 0 16px;
  padding: 8px 0;
  background: var(--el-bg-color);
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.kpi-skeleton {
  padding: 16px;
  min-height: 96px;
}

.filter-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

.session-subtabs {
  margin-bottom: 8px;
}

.snapshot-banner {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 12px;
  padding: 8px 12px;
  border-radius: 6px;
  background: var(--el-fill-color-light);
  font-size: 13px;
  color: var(--el-text-color-regular);
}

.sql-preview {
  margin: 0;
  padding: 12px;
  max-height: 420px;
  overflow: auto;
  border-radius: 6px;
  background: var(--el-fill-color-light);
  font-family: 'JetBrains Mono', Consolas, monospace;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-all;
}

.wait-sql-detail {
  padding: 8px 16px;
  background: var(--el-fill-color-lighter);
}

.sql-full {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-all;
  font-family: 'JetBrains Mono', Consolas, monospace;
  font-size: 12px;
}

.sql-text {
  font-family: 'JetBrains Mono', Consolas, monospace;
  font-size: 12px;
}

.sql-limit-hint {
  margin-bottom: 6px;
  font-size: 12px;
  color: var(--el-color-warning);
}

.wait-sessions-pager {
  margin-top: 10px;
  justify-content: flex-end;
}
</style>
