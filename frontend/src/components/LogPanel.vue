<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { logsApi, type LogCollect, type LogDetail } from '@/api/logs'
import { apiErrorMessage } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/time'

const props = defineProps<{ instanceId: number }>()

const router = useRouter()
const auth = useAuthStore()
const records = ref<LogCollect[]>([])
const loading = ref(false)
const collecting = ref(false)
const analyzingId = ref<number | null>(null)
const maxLines = ref(500)
const detailVisible = ref(false)
const detail = ref<LogDetail | null>(null)
const keyword = ref('')

const LINE_OPTIONS = [200, 500, 1000, 2000]

const detailLines = computed(() => {
  const content = detail.value?.content || ''
  if (!content) return []
  const kw = keyword.value.trim().toLowerCase()
  return content
    .split('\n')
    .map((text, index) => ({ no: index + 1, text }))
    .filter((item) => (kw ? item.text.toLowerCase().includes(kw) : true))
})

async function load() {
  loading.value = true
  try {
    const { data } = await logsApi.list(props.instanceId)
    records.value = data
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    loading.value = false
  }
}

async function collect() {
  collecting.value = true
  try {
    const { data } = await logsApi.collect(props.instanceId, maxLines.value)
    records.value = [data, ...records.value]
    if (data.status === 'done') {
      ElMessage.success(`日志采集完成，共 ${data.lines} 行`)
    } else {
      ElMessage.error(`日志采集失败：${data.error_message || data.error_kind || '未知原因'}`)
    }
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

onMounted(load)
</script>

<template>
  <section class="panel" v-loading="loading">
    <div class="panel-title">
      <span>错误 / 告警日志</span>
      <div class="log-actions">
        <el-select v-model="maxLines" size="small" style="width: 120px">
          <el-option v-for="item in LINE_OPTIONS" :key="item" :label="`最近 ${item} 行`" :value="item" />
        </el-select>
        <el-button v-if="auth.isAdmin" size="small" type="primary" :loading="collecting" @click="collect">
          采集日志
        </el-button>
        <el-button size="small" @click="load">刷新</el-button>
      </div>
    </div>

    <el-table :data="records" size="small" row-key="id">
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
      <el-table-column label="操作" width="190">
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
        </template>
      </el-table-column>
    </el-table>

    <div v-if="records.length === 0 && !loading" class="empty-tip">
      暂无日志采集记录{{ auth.isAdmin ? '，点击「采集日志」按需拉取' : '' }}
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
</style>
