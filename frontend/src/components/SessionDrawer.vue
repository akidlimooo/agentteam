<script setup lang="ts">
import type { SessionDrawerData } from '@/api/instanceDetail'
import { formatNumber } from '@/utils/format'
import { formatDuration, formatSeconds } from '@/utils/time'

const props = defineProps<{
  modelValue: boolean
  session: SessionDrawerData | null
  /** 源库对 SQL 文本的保留上限（字节/字符），达到时提示源库截断 */
  sqlSourceLimit?: number | null
}>()

const emit = defineEmits<{ (event: 'update:modelValue', value: boolean): void }>()

function close() {
  emit('update:modelValue', false)
}
</script>

<template>
  <el-drawer
    :model-value="props.modelValue"
    title="会话详情"
    size="520px"
    append-to-body
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div v-if="props.session" class="session-detail" data-testid="session-detail">
      <el-descriptions :column="1" border size="small">
        <el-descriptions-item label="会话 ID">{{ props.session.session_id }}</el-descriptions-item>
        <el-descriptions-item label="数据库用户">{{ props.session.db_user || '-' }}</el-descriptions-item>
        <el-descriptions-item label="来源地址">{{ props.session.client_addr || '-' }}</el-descriptions-item>
        <el-descriptions-item label="数据库">{{ props.session.database_name || '-' }}</el-descriptions-item>
        <el-descriptions-item label="状态">{{ props.session.status || '-' }}</el-descriptions-item>
        <el-descriptions-item label="运行时长">{{ formatSeconds(props.session.run_time_s) }}</el-descriptions-item>
        <el-descriptions-item label="等待事件">{{ props.session.wait_event || '-' }}</el-descriptions-item>
        <el-descriptions-item label="等待类别">{{ props.session.wait_class || '-' }}</el-descriptions-item>
        <el-descriptions-item label="等待时长">{{ formatDuration(props.session.wait_ms) }}</el-descriptions-item>
        <el-descriptions-item label="CPU 时间（毫秒）">
          {{ formatNumber(props.session.cpu_delta_ms, 2) }}
        </el-descriptions-item>
        <el-descriptions-item label="逻辑读次数">
          {{ formatNumber(props.session.logical_reads_delta, 0) }}
        </el-descriptions-item>
        <el-descriptions-item label="阻塞于谁">
          {{ props.session.blocker_session_id || props.session.blocking_session_id || '-' }}
        </el-descriptions-item>
        <el-descriptions-item label="阻塞谁">{{ props.session.blocked_sessions || '-' }}</el-descriptions-item>
      </el-descriptions>
      <div class="sql-block">
        <div class="sql-block-title">SQL 语句</div>
        <div
          v-if="props.sqlSourceLimit && (props.session.sql_text?.length ?? 0) >= props.sqlSourceLimit"
          class="sql-limit-hint"
          data-test="sql-limit-hint"
        >
          源库仅保留前 {{ props.sqlSourceLimit }} 字符
        </div>
        <pre class="sql-content">{{ props.session.sql_text || '（无 SQL 文本）' }}</pre>
      </div>
    </div>
    <div v-else class="session-empty">未选择会话</div>
    <template #footer>
      <el-button @click="close">关闭</el-button>
    </template>
  </el-drawer>
</template>

<style scoped>
.sql-block {
  margin-top: 16px;
}

.sql-block-title {
  margin-bottom: 8px;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.sql-limit-hint {
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--el-color-warning);
}

.sql-content {
  margin: 0;
  padding: 12px;
  max-height: 320px;
  overflow: auto;
  border-radius: 6px;
  background: var(--el-fill-color-light);
  font-family: 'JetBrains Mono', Consolas, monospace;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-all;
  color: var(--el-text-color-primary);
}

.session-empty {
  padding: 40px 0;
  text-align: center;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}
</style>
