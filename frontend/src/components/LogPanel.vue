<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  logsApi,
  type LogCollect,
  type LogCollectSettings,
  type LogDetail,
  type LogEntry,
} from '@/api/logs'
import { apiErrorMessage } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/time'

const props = defineProps<{ instanceId: number }>()

const router = useRouter()
const auth = useAuthStore()
const records = ref<LogCollect[]>([])
const loading = ref(false)
const loadError = ref('')
const collecting = ref(false)
const analyzingId = ref<number | null>(null)
const deletingId = ref<number | null>(null)
const detailVisible = ref(false)
const detail = ref<LogDetail | null>(null)
const keyword = ref('')

// 结构化检索
const entries = ref<LogEntry[]>([])
const searchLoading = ref(false)
const searchError = ref('')
const searchKeyword = ref('')
const level = ref('')
const rangeHours = ref(24)
const nextCursor = ref<string | null>(null)
const totalEstimate = ref(0)
const cursors = ref<(string | null)[]>([null])
const pageIndex = ref(0)

// 采集配置
const settings = ref<LogCollectSettings | null>(null)
const settingsLoading = ref(false)
const filterSaving = ref(false)

// 采集设置（1.4）：只剩「每次采集最近 N 行」，可选 500/1000/5000
const LINE_OPTIONS = [500, 1000, 5000]
const filterForm = reactive({
  lines: 500 as number,
})
const effectiveLines = computed(() => Number(filterForm.lines))

// 1.4：行数变更即保存（300ms 去抖），保证「选什么就采什么」，不必再点「保存筛选」
let suppressAutoSave = true
let saveTimer: ReturnType<typeof setTimeout> | null = null

const LEVEL_OPTIONS = [
  { label: '全部级别', value: '' },
  { label: 'ERROR', value: 'ERROR' },
  { label: 'WARN', value: 'WARN' },
  { label: 'INFO', value: 'INFO' },
  { label: 'FATAL', value: 'FATAL' },
]
const RANGE_OPTIONS = [
  { label: '最近 1 小时', value: 1 },
  { label: '最近 24 小时', value: 24 },
  { label: '最近 7 天', value: 168 },
]

const detailLines = computed(() => {
  const content = detail.value?.content || ''
  if (!content) return []
  const kw = keyword.value.trim().toLowerCase()
  return content
    .split('\n')
    .map((text, index) => ({ no: index + 1, text }))
    .filter((item) => (kw ? item.text.toLowerCase().includes(kw) : true))
})

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

function highlight(text: string): string {
  const safe = escapeHtml(text || '')
  const kw = searchKeyword.value.trim()
  if (!kw) return safe
  const pattern = new RegExp(kw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'gi')
  return safe.replace(pattern, (matched) => `<mark>${matched}</mark>`)
}

function levelTagType(value: string): 'danger' | 'warning' | 'info' | 'success' | 'primary' {
  if (value === 'ERROR' || value === 'FATAL') return 'danger'
  if (value === 'WARN') return 'warning'
  if (value === 'INFO') return 'info'
  return 'primary'
}

function syncFilterForm(data: LogCollectSettings) {
  const lines = Number(data.filter_lines || 500)
  filterForm.lines = LINE_OPTIONS.includes(lines) ? lines : 500
  // 回填服务端配置时不要触发「变更即保存」
  suppressAutoSave = true
  void nextTick(() => {
    suppressAutoSave = false
  })
}

// 1.4：行数变更即保存（去抖 300ms），保存失败只提示，不阻断本次采集
async function persistLines(lines: number) {
  try {
    const { data } = await logsApi.updateSettings(props.instanceId, { filter_lines: lines })
    settings.value = { ...(settings.value as LogCollectSettings), ...data }
  } catch (error) {
    ElMessage.error(`保存采集行数失败：${apiErrorMessage(error)}`)
  }
}

watch(effectiveLines, (lines) => {
  if (suppressAutoSave || !auth.isAdmin) return
  const value = Number(lines)
  if (!LINE_OPTIONS.includes(value)) return
  if (saveTimer) clearTimeout(saveTimer)
  saveTimer = setTimeout(() => {
    saveTimer = null
    void persistLines(value)
  }, 300)
})

async function searchEntries(cursor: string | null) {
  searchLoading.value = true
  searchError.value = ''
  try {
    const end = new Date()
    const start = new Date(end.getTime() - rangeHours.value * 3600 * 1000)
    const { data } = await logsApi.search({
      instance_id: props.instanceId,
      start: start.toISOString(),
      end: end.toISOString(),
      level: level.value || undefined,
      q: searchKeyword.value.trim() || undefined,
      cursor: cursor || undefined,
      limit: 50,
    })
    entries.value = data.items
    nextCursor.value = data.next_cursor
    totalEstimate.value = data.total_estimate
  } catch (error) {
    searchError.value = apiErrorMessage(error)
    entries.value = []
    nextCursor.value = null
    totalEstimate.value = 0
  } finally {
    searchLoading.value = false
  }
}

async function searchFirstPage() {
  cursors.value = [null]
  pageIndex.value = 0
  await searchEntries(null)
}

async function nextPage() {
  if (!nextCursor.value) return
  cursors.value = [...cursors.value, nextCursor.value]
  pageIndex.value += 1
  await searchEntries(nextCursor.value)
}

async function prevPage() {
  if (pageIndex.value === 0) return
  pageIndex.value -= 1
  const cursor = cursors.value[pageIndex.value]
  cursors.value = cursors.value.slice(0, pageIndex.value + 1)
  await searchEntries(cursor)
}

async function loadSettings() {
  settingsLoading.value = true
  try {
    const { data } = await logsApi.getSettings(props.instanceId)
    settings.value = data
    syncFilterForm(data)
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    settingsLoading.value = false
  }
}

async function toggleCollect(enabled: boolean) {
  const previous = !enabled
  try {
    const { data } = await logsApi.updateSettings(props.instanceId, { enabled })
    settings.value = data
    ElMessage.success(enabled ? '已开启自动采集' : '已关闭自动采集')
  } catch (error) {
    if (settings.value) settings.value.enabled = previous
    ElMessage.error(apiErrorMessage(error))
  }
}

async function saveFilter() {
  if (!auth.isAdmin) return
  const lines = Number(effectiveLines.value)
  if (!LINE_OPTIONS.includes(lines)) {
    ElMessage.error('采集行数只支持 500 / 1000 / 5000 行')
    return
  }
  filterSaving.value = true
  try {
    const { data } = await logsApi.updateSettings(props.instanceId, { filter_lines: lines })
    settings.value = { ...(settings.value as LogCollectSettings), ...data }
    syncFilterForm(data)
    ElMessage.success('已保存采集行数，下次采集生效')
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    filterSaving.value = false
  }
}

async function resetFilter() {
  if (!auth.isAdmin) return
  try {
    await ElMessageBox.confirm(
      '恢复默认后会改为「每次采集最近 500 行」，是否继续？',
      '恢复默认设置',
      { type: 'warning', confirmButtonText: '恢复默认', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  filterSaving.value = true
  try {
    const { data } = await logsApi.resetSettings(props.instanceId)
    settings.value = { ...(settings.value as LogCollectSettings), ...data }
    syncFilterForm(data)
    ElMessage.success('已恢复默认筛选设置')
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    filterSaving.value = false
  }
}

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    const { data } = await logsApi.list(props.instanceId)
    records.value = data
  } catch (error) {
    // 1.4：列表加载失败必须可见（显示原因 + 重试），不能用空态掩盖
    loadError.value = apiErrorMessage(error)
    records.value = []
  } finally {
    loading.value = false
  }
}

async function collect() {
  collecting.value = true
  try {
    // 1.4：显式提交当前所选行数，避免后端继续沿用旧配置
    const { data } = await logsApi.collect(props.instanceId, Number(effectiveLines.value))
    records.value = [data, ...records.value]
    if (data.status === 'done') {
      ElMessage.success(`日志采集完成，共 ${data.lines} 行`)
      await searchFirstPage()
    } else {
      ElMessage.error(`日志采集失败：${data.error_message || data.error_kind || '未知原因'}`)
    }
    // 以服务端为准刷新采集历史（本地拼接只作为即时反馈）
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    collecting.value = false
  }
}

async function openDetail(row: LogCollect) {
  try {
    const { data } = await logsApi.detail(row.id)
    detail.value = data
    keyword.value = ''
    detailVisible.value = true
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

async function analyze(row: LogCollect) {
  analyzingId.value = row.id
  try {
    const { data } = await logsApi.analyze(row.id)
    ElMessage.success('已发起 AI 日志分析，正在生成报告')
    router.push(`/ai-reports/${data.id}`)
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    analyzingId.value = null
  }
}

async function removeRecord(row: LogCollect) {
  if (!auth.isAdmin) return
  try {
    await ElMessageBox.confirm(
      '确认删除该条采集记录？其对应的结构化日志也会一并删除，且不可恢复。',
      '删除采集记录',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  deletingId.value = row.id
  try {
    const { data } = await logsApi.remove(props.instanceId, row.id)
    records.value = records.value.filter((item) => item.id !== row.id)
    ElMessage.success(
      data.had_entries
        ? `已删除采集记录，同时删除 ${data.deleted_entries} 条结构化日志`
        : '已删除记录（该记录无关联的结构化日志）',
    )
    await load()
    await searchFirstPage()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    deletingId.value = null
  }
}

onMounted(() => {
  load()
  loadSettings()
  searchFirstPage()
})

onUnmounted(() => {
  if (saveTimer) clearTimeout(saveTimer)
  saveTimer = null
})

defineExpose({ filterForm, saveFilter, resetFilter, loadSettings, settings, filterSaving })
</script>

<template>
  <section class="panel" v-loading="loading">
    <div class="panel-title">
      <span>错误 / 告警日志</span>
      <div class="log-actions">
        <el-button v-if="auth.isAdmin" size="small" type="primary" :loading="collecting" @click="collect">
          采集日志
        </el-button>
        <el-button size="small" @click="load">刷新</el-button>
      </div>
    </div>

    <div class="filter-settings" :class="{ 'is-readonly': !auth.isAdmin }">
      <div class="filter-header">
        <span class="panel-subtitle">采集设置</span>
        <span class="text-muted">
          每次采集最近 N 行日志（默认 500）；不影响「AI 诊断关联日志」的取数
        </span>
      </div>
      <div class="filter-row">
        <el-select
          v-model="filterForm.lines"
          size="small"
          style="width: 140px"
          :disabled="!auth.isAdmin"
          data-test="filter-lines"
        >
          <el-option v-for="item in LINE_OPTIONS" :key="item" :label="`最近 ${item} 行`" :value="item" />
        </el-select>
        <template v-if="auth.isAdmin">
          <el-button size="small" type="primary" :loading="filterSaving" @click="saveFilter">
            保存设置
          </el-button>
          <el-button size="small" :loading="filterSaving" @click="resetFilter">恢复默认</el-button>
        </template>
      </div>
      <div class="filter-note">
        每次采集最近 N 行日志，可选 500 / 1000 / 5000 行（默认 500），切换后自动保存。
      </div>
      <div v-if="!auth.isAdmin" class="filter-note">只读用户仅可查看采集设置，修改请联系管理员。</div>
    </div>

    <div class="log-search-bar">
      <el-select v-model="level" size="small" style="width: 130px">
        <el-option v-for="item in LEVEL_OPTIONS" :key="item.value" :label="item.label" :value="item.value" />
      </el-select>
      <el-select v-model="rangeHours" size="small" style="width: 140px">
        <el-option v-for="item in RANGE_OPTIONS" :key="item.value" :label="item.label" :value="item.value" />
      </el-select>
      <el-input
        v-model="searchKeyword"
        size="small"
        placeholder="关键词，如 ORA-00600"
        clearable
        style="width: 240px"
        @keyup.enter="searchFirstPage"
      />
      <el-button size="small" type="primary" @click="searchFirstPage">查询</el-button>
      <el-switch
        v-if="auth.isAdmin && settings"
        v-model="settings.enabled"
        size="small"
        active-text="自动采集"
        :disabled="settingsLoading"
        @change="(value: boolean) => toggleCollect(value)"
      />
    </div>

    <div v-if="searchError" class="log-error-block">
      <span class="log-error">加载失败：{{ searchError }}</span>
      <el-button size="small" @click="searchFirstPage">重试</el-button>
    </div>
    <template v-else>
      <el-table :data="entries" size="small" row-key="id" v-loading="searchLoading">
        <el-table-column label="时间" width="180">
          <template #default="{ row }">{{ formatDateTime(row.ts) }}</template>
        </el-table-column>
        <el-table-column label="级别" width="90">
          <template #default="{ row }">
            <el-tag :type="levelTagType(row.level)" size="small">{{ row.level }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="错误码" width="130">
          <template #default="{ row }">{{ row.error_code || '-' }}</template>
        </el-table-column>
        <el-table-column label="内容" min-width="320">
          <template #default="{ row }">
            <span class="log-text" v-html="highlight(row.message)"></span>
          </template>
        </el-table-column>
      </el-table>
      <div v-if="!searchLoading && entries.length === 0" class="empty-tip">暂无日志</div>
      <div class="log-pager">
        <span class="text-muted">共约 {{ totalEstimate }} 条</span>
        <el-button size="small" :disabled="pageIndex === 0" @click="prevPage">上一页</el-button>
        <el-button size="small" :disabled="!nextCursor" @click="nextPage">下一页</el-button>
      </div>
    </template>

    <div class="panel-subtitle">采集历史</div>
    <div v-if="loadError" class="log-error-block" data-test="records-error">
      <span class="log-error">加载采集记录失败：{{ loadError }}</span>
      <el-button size="small" @click="load">重试</el-button>
    </div>
    <el-table v-else :data="records" size="small" row-key="id">
      <el-table-column label="采集时间" width="180">
        <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
      </el-table-column>
      <el-table-column label="状态" width="100">
        <template #default="{ row }">
          <el-tag :type="row.status === 'done' ? 'success' : 'danger'" size="small">
            {{ row.status === 'done' ? '成功' : '失败' }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column prop="lines" label="行数" width="90" />
      <el-table-column label="失败原因" min-width="240">
        <template #default="{ row }">
          <span v-if="row.error_message" class="log-error">{{ row.error_message }}</span>
          <span v-else class="text-muted">-</span>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="250">
        <template #default="{ row }">
          <el-button size="small" text type="primary" @click="openDetail(row)">查看</el-button>
          <el-button
            v-if="row.status === 'done'"
            size="small"
            text
            type="success"
            :loading="analyzingId === row.id"
            @click="analyze(row)"
          >
            AI 分析
          </el-button>
          <el-button
            v-if="auth.isAdmin"
            size="small"
            text
            type="danger"
            :loading="deletingId === row.id"
            @click="removeRecord(row)"
          >
            删除
          </el-button>
        </template>
      </el-table-column>
    </el-table>

    <div v-if="!loadError && records.length === 0 && !loading" class="empty-tip">
      暂无采集记录{{ auth.isAdmin ? '，点击「采集日志」按需拉取' : '' }}
    </div>

    <el-dialog v-model="detailVisible" title="日志内容" width="80%">
      <div class="log-toolbar">
        <el-input v-model="keyword" placeholder="在日志中查找" clearable style="width: 260px" />
        <span class="text-muted">
          {{ detail?.lines || 0 }} 行 · {{ formatDateTime(detail?.created_at) }}
        </span>
      </div>
      <div class="log-viewer">
        <div v-for="line in detailLines" :key="line.no" class="log-line">
          <span class="log-no">{{ line.no }}</span>
          <span class="log-text">{{ line.text }}</span>
        </div>
        <div v-if="detailLines.length === 0" class="empty-tip">没有匹配的日志行</div>
      </div>
    </el-dialog>
  </section>
</template>

<style scoped>
.log-actions {
  display: flex;
  gap: 8px;
  align-items: center;
}

.log-search-bar {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
  margin-bottom: 10px;
}

.filter-settings {
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 4px;
  padding: 10px 12px;
  margin-bottom: 12px;
}

.filter-settings.is-readonly {
  background: var(--el-fill-color-lighter);
}

.filter-header {
  display: flex;
  gap: 10px;
  align-items: baseline;
  flex-wrap: wrap;
}

.filter-row {
  display: flex;
  gap: 10px;
  align-items: center;
  flex-wrap: wrap;
  margin: 8px 0 6px;
}

.filter-note {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 1.6;
}

.log-pager {
  display: flex;
  gap: 8px;
  align-items: center;
  justify-content: flex-end;
  margin: 8px 0 16px;
}

.log-error-block {
  display: flex;
  gap: 12px;
  align-items: center;
  padding: 10px 0;
}

.panel-subtitle {
  font-weight: 600;
  margin: 8px 0;
}

.log-error {
  color: var(--el-color-danger);
}

.log-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 10px;
}

.log-viewer {
  max-height: 55vh;
  overflow: auto;
  background: var(--el-fill-color-light);
  border-radius: 4px;
  padding: 8px 0;
}

.log-line {
  display: flex;
  gap: 12px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  line-height: 1.6;
  padding: 0 12px;
  white-space: pre-wrap;
  word-break: break-all;
}

.log-no {
  color: var(--el-text-color-placeholder);
  min-width: 48px;
  text-align: right;
  user-select: none;
}

.log-text {
  flex: 1;
}

:deep(mark) {
  background: var(--el-color-warning-light-5);
  color: inherit;
}
</style>
