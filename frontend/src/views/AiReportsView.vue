<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { aiApi, type AiReport, type ReportKind, type ReportStatus } from '@/api/ai'
import { instancesApi, type Instance } from '@/api/instances'
import { settingsApi } from '@/api/settings'
import { apiErrorMessage } from '@/api/client'
import { usePageTimeRange } from '@/composables/usePageTimeRange'
import { formatDateTime } from '@/utils/time'
import TimeRangeBar from '@/components/TimeRangeBar.vue'

const router = useRouter()
// 本页独立的诊断时间范围（默认今天），与其他模块互不影响
const {
  range: reportRange,
  params: reportParams,
  setValue: setReportRange,
} = usePageTimeRange('today')

const reports = ref<AiReport[]>([])
const instances = ref<Instance[]>([])
const loading = ref(false)
const dialogVisible = ref(false)
const submitting = ref(false)
const instanceId = ref<number | null>(null)
const kindFilter = ref<ReportKind | ''>('')
// 1.3：诊断关联日志（全局开关 + 本次勾选取「与」）
const aiLogsGlobal = ref(false)
const includeLogs = ref(false)

const KIND_LABELS: Record<ReportKind, string> = {
  diagnosis: '性能诊断',
  log_analysis: '日志分析',
}

let pollTimer: ReturnType<typeof setInterval> | null = null

const STATUS_META: Record<ReportStatus, { label: string; type: 'success' | 'warning' | 'danger' | 'info' }> = {
  pending: { label: '排队中', type: 'info' },
  running: { label: '生成中', type: 'warning' },
  done: { label: '已完成', type: 'success' },
  failed: { label: '失败', type: 'danger' },
}

const hasRunning = computed(() =>
  reports.value.some((item) => item.status === 'pending' || item.status === 'running'),
)

function statusMeta(status: string) {
  return STATUS_META[status as ReportStatus] ?? { label: status, type: 'info' as const }
}

async function load() {
  loading.value = true
  try {
    const { data } = await aiApi.list(100, 0, kindFilter.value || undefined)
    reports.value = data
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    loading.value = false
  }
}

function changeKind() {
  load()
}

function kindLabel(kind: string) {
  return KIND_LABELS[kind as ReportKind] ?? kind
}

/** v2.9：优先展示后端生成的报告名称，缺失时回退为「类型 #id」 */
function reportName(report: AiReport) {
  if (report.display_name) return report.display_name
  return `${kindLabel(report.kind)} #${report.id}`
}

async function loadInstances() {
  try {
    const { data } = await instancesApi.list()
    instances.value = data
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

async function loadAiLogSetting() {
  try {
    const { data } = await settingsApi.all()
    aiLogsGlobal.value = Boolean(data.ai_include_logs)
  } catch {
    aiLogsGlobal.value = false
  }
}

async function openCreate() {
  dialogVisible.value = true
  // 实例下拉改为打开弹窗时按需加载，避免进入报告列表就多打一次实例接口
  if (instances.value.length === 0) await loadInstances()
  instanceId.value = instances.value.length === 1 ? instances.value[0].id : null
  await loadAiLogSetting()
}

async function submit() {
  if (!instanceId.value) {
    ElMessage.warning('请选择实例')
    return
  }
  const { start, end } = reportParams.value
  if (new Date(start).getTime() >= new Date(end).getTime()) {
    ElMessage.warning('开始时间必须早于结束时间')
    return
  }
  submitting.value = true
  try {
    const { data } = await aiApi.create({
      instance_id: instanceId.value,
      start,
      end,
      include_logs: aiLogsGlobal.value && includeLogs.value,
    })
    ElMessage.success('已发起诊断，正在生成报告')
    dialogVisible.value = false
    router.push(`/ai-reports/${data.id}`)
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    submitting.value = false
  }
}

async function remove(report: AiReport) {
  try {
    await ElMessageBox.confirm(`确认删除报告「${reportName(report)}」？`, '删除报告', {
      type: 'warning',
      confirmButtonText: '删除',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  try {
    await aiApi.remove(report.id)
    ElMessage.success('报告已删除')
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

function watchProgress() {
  if (pollTimer) clearInterval(pollTimer)
  pollTimer = setInterval(async () => {
    if (!hasRunning.value) return
    try {
      const { data } = await aiApi.list(100, 0, kindFilter.value || undefined)
      reports.value = data
    } catch {
      // 轮询失败静默，等待下次
    }
  }, 3000)
}

onMounted(async () => {
  await load()
  watchProgress()
})

onBeforeUnmount(() => {
  if (pollTimer) clearInterval(pollTimer)
})
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h2 class="page-title">AI 诊断报告</h2>
      <span class="page-subtitle">针对实例与时间段的智能诊断与日志分析，结论附带可回放证据</span>
      <div class="page-actions">
        <el-radio-group v-model="kindFilter" size="small" @change="changeKind">
          <el-radio-button value="">全部</el-radio-button>
          <el-radio-button value="diagnosis">性能诊断</el-radio-button>
          <el-radio-button value="log_analysis">日志分析</el-radio-button>
        </el-radio-group>
        <el-button :loading="loading" @click="load">刷新</el-button>
        <el-button type="primary" @click="openCreate">发起诊断</el-button>
      </div>
    </div>

    <section class="panel">
      <el-table v-loading="loading" :data="reports" size="small">
        <el-table-column label="报告名称" min-width="220">
          <template #default="{ row }">{{ reportName(row) }}</template>
        </el-table-column>
        <el-table-column label="生成时间" width="170">
          <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="类型" width="110">
          <template #default="{ row }">
            <el-tag :type="row.kind === 'log_analysis' ? 'warning' : 'info'" size="small">
              {{ kindLabel(row.kind) }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="instance_name" label="实例" min-width="140">
          <template #default="{ row }">{{ row.instance_name || `#${row.instance_id}` }}</template>
        </el-table-column>
        <el-table-column label="诊断区间" min-width="220">
          <template #default="{ row }">
            {{ formatDateTime(row.start_ts) }} ~ {{ formatDateTime(row.end_ts) }}
          </template>
        </el-table-column>
        <el-table-column label="状态" width="110">
          <template #default="{ row }">
            <el-tag :type="statusMeta(row.status).type" size="small">
              {{ statusMeta(row.status).label }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="进度" width="120">
          <template #default="{ row }">
            <el-progress :percentage="row.progress" :stroke-width="8" :show-text="false" />
          </template>
        </el-table-column>
        <el-table-column label="模型" min-width="140">
          <template #default="{ row }">
            {{ row.provider || '-' }}<span class="text-muted"> / {{ row.model || '-' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="150" fixed="right">
          <template #default="{ row }">
            <el-button size="small" text type="primary" @click="router.push(`/ai-reports/${row.id}`)">
              查看
            </el-button>
            <el-button size="small" text type="danger" @click="remove(row)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>
      <div v-if="!loading && reports.length === 0" class="empty-tip">
        暂无诊断报告，点击右上角“发起诊断”生成
      </div>
    </section>

    <el-dialog v-model="dialogVisible" title="发起 AI 诊断" width="520px">
      <el-form label-width="90px">
        <el-form-item label="实例" required>
          <el-select v-model="instanceId" placeholder="选择实例" style="width: 100%">
            <el-option
              v-for="item in instances"
              :key="item.id"
              :label="`${item.name}（${item.host}:${item.port}）`"
              :value="item.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="诊断区间" required>
          <TimeRangeBar :model-value="reportRange" @update:model-value="setReportRange" />
        </el-form-item>
        <el-form-item label="关联日志">
          <el-checkbox
            v-model="includeLogs"
            :disabled="!aiLogsGlobal"
            data-test="ai-include-logs"
          >本次关联日志</el-checkbox>
          <span class="form-tip">
            {{
              aiLogsGlobal
                ? '实时拉取所选区间日志并脱敏抽样（最多 500 行），不落库'
                : '需先在设置页开启「诊断关联日志」'
            }}
          </span>
        </el-form-item>
      </el-form>
      <div class="dialog-tip">
        诊断将基于所选区间的指标、Top 等待与异常会话生成报告；若未配置模型，会提示先到系统设置配置。
      </div>
      <template #footer>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="submitting" @click="submit">开始诊断</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.dialog-tip {
  padding: 10px 12px;
  border-radius: 6px;
  background: var(--el-fill-color-light);
  font-size: 12px;
  line-height: 1.6;
  color: var(--el-text-color-secondary);
}
</style>
