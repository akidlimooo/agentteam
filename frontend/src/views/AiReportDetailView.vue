<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { aiApi, type AiReport, type EvidenceItem, type ReportStatus } from '@/api/ai'
import { logsApi, type LogDetail } from '@/api/logs'
import { apiErrorMessage } from '@/api/client'
import { formatDateTime } from '@/utils/time'
import { evidencePath } from '@/utils/navigation'

const props = defineProps<{ id: string }>()

const router = useRouter()
const report = ref<AiReport | null>(null)
const logDetail = ref<LogDetail | null>(null)
const focusNo = ref<number | null>(null)
const loading = ref(false)

let pollTimer: ReturnType<typeof setInterval> | null = null

const STATUS_LABEL: Record<ReportStatus, string> = {
  pending: '排队中',
  running: '生成中',
  done: '已完成',
  failed: '失败',
}

const statusLabel = computed(() =>
  report.value ? STATUS_LABEL[report.value.status] ?? report.value.status : '-',
)

const isLogAnalysis = computed(() => report.value?.kind === 'log_analysis')

/** v2.9：标题优先使用后端生成的报告名称，缺失时回退为「类型 #id」 */
const titleText = computed(() => {
  if (report.value?.display_name) return report.value.display_name
  const kindLabel = isLogAnalysis.value ? '日志分析报告' : '诊断报告'
  return `${kindLabel} #${report.value?.id || props.id}`
})

const logLines = computed(() => {
  const content = logDetail.value?.content || ''
  return content.split('\n').map((text, index) => ({ no: index + 1, text }))
})

const evidenceNos = computed(
  () =>
    new Set(
      (report.value?.result?.evidence || [])
        .map((item) => item.line_no)
        .filter((no): no is number => typeof no === 'number'),
    ),
)

async function loadLogDetail() {
  const collectId = report.value?.log_collect_id
  if (!collectId) return
  try {
    const { data } = await logsApi.detail(collectId)
    logDetail.value = data
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

/** 1.3：关联日志的级别分布与 Top 错误码文本 */
const logLevelText = computed(() => {
  const levels = report.value?.log_meta?.levels || {}
  const parts = Object.entries(levels)
    .sort((a, b) => b[1] - a[1])
    .map(([level, count]) => `${level} ${count}`)
  return parts.join(' / ')
})

const topCodeText = computed(() => {
  const codes = report.value?.log_meta?.top_codes || []
  return codes.map((item) => `${item.code}(${item.count})`).join('、')
})

const severityMeta = computed(() => {
  const severity = (report.value?.result?.severity || '').toLowerCase()
  const mapping: Record<string, { label: string; type: 'danger' | 'warning' | 'info' | 'success' }> = {
    critical: { label: '严重', type: 'danger' },
    high: { label: '高', type: 'danger' },
    medium: { label: '中', type: 'warning' },
    low: { label: '低', type: 'info' },
    none: { label: '正常', type: 'success' },
  }
  return mapping[severity] ?? null
})

async function load(silent = false) {
  if (!silent) loading.value = true
  try {
    const { data } = await aiApi.get(Number(props.id))
    report.value = data
    if (data.kind === 'log_analysis' && data.status === 'done') {
      await loadLogDetail()
    }
    if (data.status !== 'pending' && data.status !== 'running') {
      stopPoll()
    }
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    loading.value = false
  }
}

function startPoll() {
  stopPoll()
  pollTimer = setInterval(() => {
    if (!report.value || report.value.status === 'pending' || report.value.status === 'running') {
      // 轮询静默刷新，避免每 2 秒闪一次全屏 loading
      load(true)
    } else {
      stopPoll()
    }
  }, 2000)
}

function stopPoll() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

function locate(evidence: EvidenceItem) {
  if (isLogAnalysis.value && typeof evidence.line_no === 'number') {
    focusNo.value = evidence.line_no
    nextTick(() => {
      document
        .getElementById(`log-line-${evidence.line_no}`)
        ?.scrollIntoView({ block: 'center', behavior: 'smooth' })
    })
    return
  }
  if (!report.value?.instance_id || !evidence.ts) return
  router.push(evidencePath(report.value.instance_id, evidence.ts))
}

function replayRange() {
  if (!report.value?.instance_id) return
  router.push(evidencePath(report.value.instance_id, report.value.end_ts))
}

onMounted(async () => {
  await load()
  if (report.value && (report.value.status === 'pending' || report.value.status === 'running')) {
    startPoll()
  }
})

onBeforeUnmount(stopPoll)
</script>

<template>
  <div class="page" v-loading="loading">
    <div class="page-header">
      <el-button size="small" @click="router.push('/ai-reports')">返回列表</el-button>
      <h2 class="page-title">{{ titleText }}</h2>
      <el-tag v-if="report" size="small" :type="report.status === 'done' ? 'success' : report.status === 'failed' ? 'danger' : 'warning'">
        {{ statusLabel }}
      </el-tag>
      <el-tag v-if="severityMeta" size="small" :type="severityMeta.type">
        严重度：{{ severityMeta.label }}
      </el-tag>
      <div class="page-actions">
        <el-button size="small" @click="load">刷新</el-button>
        <el-button
          v-if="report?.instance_id && !isLogAnalysis"
          size="small"
          type="primary"
          @click="replayRange"
        >
          回放该区间
        </el-button>
      </div>
    </div>

    <el-alert
      v-if="report?.error"
      type="error"
      :title="`诊断失败：${report.error}`"
      :closable="false"
      show-icon
      style="margin-bottom: 12px"
    />

    <section class="panel meta-panel">
      <el-descriptions :column="4" size="small" border>
        <el-descriptions-item label="实例">
          <el-link
            v-if="report?.instance_id"
            type="primary"
            :underline="false"
            @click="router.push(`/instances/${report?.instance_id}?tab=overview`)"
          >
            {{ report?.instance_name || `#${report?.instance_id}` }}
          </el-link>
          <span v-else>-</span>
        </el-descriptions-item>
        <el-descriptions-item label="诊断区间">
          {{ isLogAnalysis ? formatDateTime(report?.start_ts) : `${formatDateTime(report?.start_ts)} ~ ${formatDateTime(report?.end_ts)}` }}
        </el-descriptions-item>
        <el-descriptions-item label="模型">
          {{ report?.provider || '-' }} / {{ report?.model || '-' }}
        </el-descriptions-item>
        <el-descriptions-item label="创建时间">{{ formatDateTime(report?.created_at) }}</el-descriptions-item>
      </el-descriptions>
      <el-progress
        v-if="report && (report.status === 'pending' || report.status === 'running')"
        :percentage="report.progress"
        :stroke-width="10"
        style="margin-top: 12px"
      />
    </section>

    <section v-if="!isLogAnalysis && report?.log_meta" class="panel meta-panel" style="margin-top: 16px">
      <div class="panel-title">
        <span>关联日志</span>
        <span class="text-muted" style="font-size: 12px">
          日志实时拉取、脱敏抽样后作为参考证据，不落库
        </span>
      </div>
      <el-descriptions :column="4" size="small" border data-test="log-meta">
        <el-descriptions-item label="是否关联">
          <el-tag :type="report.log_meta.error ? 'warning' : 'success'" size="small">
            {{ report.log_meta.error ? '拉取失败' : '已关联' }}
          </el-tag>
        </el-descriptions-item>
        <el-descriptions-item label="时段">
          {{ formatDateTime(report.log_meta.start) }} ~ {{ formatDateTime(report.log_meta.end) }}
        </el-descriptions-item>
        <el-descriptions-item label="命中行数">
          {{ report.log_meta.lines ?? 0 }}
        </el-descriptions-item>
        <el-descriptions-item label="级别分布">
          <span v-if="logLevelText">{{ logLevelText }}</span>
          <span v-else>-</span>
        </el-descriptions-item>
      </el-descriptions>
      <el-alert
        v-if="report.log_meta.error"
        type="warning"
        :title="`日志拉取失败：${report.log_meta.error}（诊断仍基于指标与会话完成）`"
        :closable="false"
        show-icon
        style="margin-top: 10px"
      />
      <div v-if="topCodeText" class="text-muted" style="font-size: 12px; margin-top: 8px">
        Top 错误码：{{ topCodeText }}
      </div>
    </section>

    <template v-if="report?.result">
      <section class="panel" style="margin-top: 16px">
        <div class="panel-title">诊断结论</div>
        <div class="conclusion">{{ report.result.conclusion }}</div>
      </section>

      <section class="panel" style="margin-top: 16px">
        <div class="panel-title">
          <span>证据（{{ report.result.evidence.length }} 条）</span>
          <span class="text-muted" style="font-size: 12px">
            {{ isLogAnalysis ? '点击“定位”高亮对应日志行' : '点击“定位”跳转历史回放对应时刻' }}
          </span>
        </div>
        <el-table :data="report.result.evidence" size="small">
          <el-table-column v-if="isLogAnalysis" prop="line_no" label="行号" width="90" />
          <el-table-column v-else label="时刻" width="180">
            <template #default="{ row }">{{ formatDateTime(row.ts) }}</template>
          </el-table-column>
          <el-table-column v-if="isLogAnalysis" label="级别" width="110">
            <template #default="{ row }">{{ row.log_type || '-' }}</template>
          </el-table-column>
          <el-table-column v-else prop="type" label="类型" width="120" />
          <el-table-column prop="detail" label="说明" min-width="260" show-overflow-tooltip />
          <el-table-column v-if="!isLogAnalysis" prop="session_id" label="会话" width="110">
            <template #default="{ row }">{{ row.session_id || '-' }}</template>
          </el-table-column>
          <el-table-column label="操作" width="90">
            <template #default="{ row }">
              <el-button size="small" text type="primary" @click="locate(row)">定位</el-button>
            </template>
          </el-table-column>
        </el-table>
        <div v-if="report.result.evidence.length === 0" class="empty-tip">该报告没有证据条目</div>
      </section>

      <section v-if="isLogAnalysis" class="panel" style="margin-top: 16px">
        <div class="panel-title">
          <span>日志原文</span>
          <span class="text-muted" style="font-size: 12px">
            共 {{ logLines.length }} 行，证据行已标记
          </span>
        </div>
        <div class="log-viewer">
          <div
            v-for="line in logLines"
            :id="`log-line-${line.no}`"
            :key="line.no"
            class="log-line"
            :class="{ 'is-evidence': evidenceNos.has(line.no), 'is-focus': focusNo === line.no }"
          >
            <span class="log-no">{{ line.no }}</span>
            <span class="log-text">{{ line.text }}</span>
          </div>
          <div v-if="logLines.length === 0" class="empty-tip">日志内容为空</div>
        </div>
      </section>

      <section class="panel" style="margin-top: 16px">
        <div class="panel-title">优化建议</div>
        <ol class="suggestions">
          <li v-for="(item, index) in report.result.suggestions" :key="index">{{ item }}</li>
        </ol>
        <div v-if="report.result.suggestions.length === 0" class="empty-tip">暂无建议</div>
      </section>
    </template>

    <div
      v-else-if="report && (report.status === 'pending' || report.status === 'running')"
      class="panel"
      style="margin-top: 16px"
    >
      <div class="empty-tip">诊断生成中，页面会自动刷新……</div>
    </div>
  </div>
</template>

<style scoped>
.conclusion {
  font-size: 14px;
  line-height: 1.8;
  white-space: pre-wrap;
}

.suggestions {
  margin: 0;
  padding-left: 20px;
  line-height: 2;
}

.meta-panel {
  padding-bottom: 12px;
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

.log-line.is-evidence {
  background: var(--el-color-warning-light-9);
}

.log-line.is-focus {
  background: var(--el-color-primary-light-8);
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
</style>
