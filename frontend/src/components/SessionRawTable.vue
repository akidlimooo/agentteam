<script setup lang="ts">
import { computed } from 'vue'
import type { SessionRawItem, UnsupportedField } from '@/api/instanceDetail'
import { formatNumber, shortSql } from '@/utils/format'
import { formatDateTime } from '@/utils/time'

const props = withDefaults(
  defineProps<{
    items: SessionRawItem[]
    loading?: boolean
    blockingOnly?: boolean
    unsupportedFields?: UnsupportedField[]
    total?: number
    page?: number
    pageSize?: number
  }>(),
  {
    loading: false,
    blockingOnly: false,
    unsupportedFields: () => [],
    total: 0,
    page: 1,
    pageSize: 100,
  },
)

const emit = defineEmits<{
  (event: 'update:blockingOnly', value: boolean): void
  (event: 'sort-change', payload: { prop: string | null; order: string | null }): void
  (event: 'page-change', page: number): void
  (event: 'page-size-change', size: number): void
  (event: 'view-session', item: SessionRawItem): void
}>()

const unsupportedHint = computed(() =>
  Array.from(new Set(props.unsupportedFields.map((item) => item.reason))).join('；'),
)

function formatMetric(value?: number | null): string {
  return formatNumber(value, 2)
}

function rowClassName({ row }: { row: SessionRawItem }): string {
  if (row.blocker_session_id) return 'row-blocked'
  if (props.items.some((item) => item.blocker_session_id === row.session_id)) {
    return 'row-blocker'
  }
  return ''
}

function onSortChange(payload: { prop: string | null; order: string | null }) {
  emit('sort-change', payload)
}
</script>

<template>
  <div class="session-raw" data-test="session-raw">
    <div class="raw-toolbar">
      <el-radio-group
        data-test="blocking-toggle"
        :model-value="props.blockingOnly"
        size="small"
        @update:model-value="emit('update:blockingOnly', Boolean($event))"
      >
        <el-radio-button :value="false">全部会话</el-radio-button>
        <el-radio-button :value="true">仅显示阻塞会话</el-radio-button>
      </el-radio-group>
      <slot name="toolbar-extra" />
    </div>
    <slot name="toolbar-panel" />
    <el-alert
      v-if="unsupportedHint"
      data-test="session-unsupported"
      type="info"
      :closable="false"
      show-icon
      :title="unsupportedHint"
      style="margin-bottom: 12px"
    />
    <el-table
      :data="props.items"
      v-loading="props.loading"
      size="small"
      border
      :row-class-name="rowClassName"
      @sort-change="onSortChange"
      @row-click="emit('view-session', $event)"
    >
      <el-table-column prop="session_id" label="会话标识" width="120" />
      <el-table-column label="当前 SQL" min-width="240">
        <template #default="{ row }">
          <el-button link type="primary" @click.stop="emit('view-session', row)">
            {{ shortSql(row.sql_text, 100) }}
          </el-button>
        </template>
      </el-table-column>
      <el-table-column prop="ts" label="采集时间" width="170" sortable="custom">
        <template #default="{ row }">{{ formatDateTime(row.ts) }}</template>
      </el-table-column>
      <el-table-column prop="database_name" label="数据库" width="120">
        <template #default="{ row }">{{ row.database_name || '-' }}</template>
      </el-table-column>
      <el-table-column prop="status" label="状态" width="110">
        <template #default="{ row }">{{ row.status || '-' }}</template>
      </el-table-column>
      <el-table-column prop="wait_ms" label="等待时长（毫秒）" width="130" sortable="custom">
        <template #default="{ row }">{{ formatMetric(row.wait_ms) }}</template>
      </el-table-column>
      <el-table-column prop="wait_event" label="等待事件" min-width="160">
        <template #default="{ row }">{{ row.wait_event || '-' }}</template>
      </el-table-column>
      <el-table-column prop="wait_resource" label="等待资源" min-width="140">
        <template #default="{ row }">{{ row.wait_resource || '-' }}</template>
      </el-table-column>
      <el-table-column prop="cpu_delta_ms" label="CPU 时间（毫秒）" width="130">
        <template #default="{ row }">{{ formatMetric(row.cpu_delta_ms) }}</template>
      </el-table-column>
      <el-table-column prop="logical_reads_delta" label="逻辑读次数" width="110">
        <template #default="{ row }">{{ formatMetric(row.logical_reads_delta) }}</template>
      </el-table-column>
      <template v-if="props.blockingOnly">
        <el-table-column label="阻塞于谁" min-width="200">
          <template #default="{ row }">
            <span v-if="row.blocker_session_id">
              {{ row.blocker_session_id }} · {{ shortSql(row.blocker_sql, 60) }}
            </span>
            <span v-else>-</span>
          </template>
        </el-table-column>
        <el-table-column label="阻塞谁" min-width="200">
          <template #default="{ row }">{{ row.blocked_sessions || '-' }}</template>
        </el-table-column>
      </template>
      <template #empty>
        <div class="raw-empty" data-test="raw-empty">当前时间窗口内没有会话数据</div>
      </template>
    </el-table>
    <el-pagination
      data-test="raw-pagination"
      class="raw-pagination"
      :current-page="props.page"
      :page-size="props.pageSize"
      :page-sizes="[20, 50, 100, 200]"
      :total="props.total"
      layout="total, sizes, prev, pager, next"
      @current-change="emit('page-change', $event)"
      @size-change="emit('page-size-change', $event)"
    />
  </div>
</template>

<style scoped>
.raw-toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

.raw-pagination {
  margin-top: 12px;
  justify-content: flex-end;
}

.raw-empty {
  padding: 24px 0;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}

:deep(.row-blocked) {
  background: var(--el-color-danger-light-9);
}

:deep(.row-blocker) {
  background: var(--el-color-warning-light-9);
}
</style>
