<script setup lang="ts">
import { computed } from 'vue'
import type { SessionSummaryItem, UnsupportedField } from '@/api/instanceDetail'
import { formatNumber, shortSql } from '@/utils/format'

const props = withDefaults(
  defineProps<{
    items: SessionSummaryItem[]
    loading?: boolean
    unsupportedFields?: UnsupportedField[]
    total?: number
    page?: number
    pageSize?: number
  }>(),
  {
    loading: false,
    unsupportedFields: () => [],
    total: 0,
    page: 1,
    pageSize: 100,
  },
)

const emit = defineEmits<{
  (event: 'sort-change', payload: { prop: string | null; order: string | null }): void
  (event: 'page-change', page: number): void
  (event: 'page-size-change', size: number): void
  (event: 'view-sql', item: SessionSummaryItem): void
  (event: 'drill', item: SessionSummaryItem): void
}>()

const unsupportedHint = computed(() =>
  Array.from(new Set(props.unsupportedFields.map((item) => item.reason))).join('；'),
)

function formatMetric(value?: number | null): string {
  return formatNumber(value, 2)
}

function onSortChange(payload: { prop: string | null; order: string | null }) {
  emit('sort-change', payload)
}
</script>

<template>
  <div class="session-summary" data-test="session-summary">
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
      @sort-change="onSortChange"
    >
      <el-table-column label="SQL 文本" min-width="280">
        <template #default="{ row }">
          <el-button link type="primary" @click="emit('view-sql', row)">
            {{ shortSql(row.sql_text, 120) }}
          </el-button>
        </template>
      </el-table-column>
      <el-table-column prop="database_name" label="数据库" min-width="120">
        <template #default="{ row }">{{ row.database_name || '-' }}</template>
      </el-table-column>
      <el-table-column
        prop="wait_event"
        label="等待事件"
        min-width="200"
        show-overflow-tooltip
      >
        <template #default="{ row }">{{ row.wait_event || '-' }}</template>
      </el-table-column>
      <el-table-column prop="wait_count" label="等待次数" width="100" sortable="custom" />
      <el-table-column label="等待时长（毫秒）">
        <el-table-column prop="avg_wait_ms" label="平均" width="100" sortable="custom">
          <template #default="{ row }">{{ formatMetric(row.avg_wait_ms) }}</template>
        </el-table-column>
        <el-table-column prop="max_wait_ms" label="最大" width="100" sortable="custom">
          <template #default="{ row }">{{ formatMetric(row.max_wait_ms) }}</template>
        </el-table-column>
        <el-table-column prop="min_wait_ms" label="最小" width="100" sortable="custom">
          <template #default="{ row }">{{ formatMetric(row.min_wait_ms) }}</template>
        </el-table-column>
      </el-table-column>
      <el-table-column label="CPU 时间（毫秒）">
        <el-table-column prop="avg_cpu_ms" label="平均" width="100" sortable="custom">
          <template #default="{ row }">{{ formatMetric(row.avg_cpu_ms) }}</template>
        </el-table-column>
        <el-table-column prop="max_cpu_ms" label="最大" width="100">
          <template #default="{ row }">{{ formatMetric(row.max_cpu_ms) }}</template>
        </el-table-column>
        <el-table-column prop="min_cpu_ms" label="最小" width="100">
          <template #default="{ row }">{{ formatMetric(row.min_cpu_ms) }}</template>
        </el-table-column>
      </el-table-column>
      <el-table-column label="逻辑读次数">
        <el-table-column prop="avg_logical_reads" label="平均" width="100" sortable="custom">
          <template #default="{ row }">{{ formatMetric(row.avg_logical_reads) }}</template>
        </el-table-column>
        <el-table-column prop="max_logical_reads" label="最大" width="100">
          <template #default="{ row }">{{ formatMetric(row.max_logical_reads) }}</template>
        </el-table-column>
        <el-table-column prop="min_logical_reads" label="最小" width="100">
          <template #default="{ row }">{{ formatMetric(row.min_logical_reads) }}</template>
        </el-table-column>
      </el-table-column>
      <el-table-column label="物理读次数">
        <el-table-column prop="avg_physical_reads" label="平均" width="100" sortable="custom">
          <template #default="{ row }">{{ formatMetric(row.avg_physical_reads) }}</template>
        </el-table-column>
        <el-table-column prop="max_physical_reads" label="最大" width="100">
          <template #default="{ row }">{{ formatMetric(row.max_physical_reads) }}</template>
        </el-table-column>
        <el-table-column prop="min_physical_reads" label="最小" width="100">
          <template #default="{ row }">{{ formatMetric(row.min_physical_reads) }}</template>
        </el-table-column>
      </el-table-column>
      <el-table-column label="物理写次数">
        <el-table-column prop="avg_physical_writes" label="平均" width="100" sortable="custom">
          <template #default="{ row }">{{ formatMetric(row.avg_physical_writes) }}</template>
        </el-table-column>
        <el-table-column prop="max_physical_writes" label="最大" width="100">
          <template #default="{ row }">{{ formatMetric(row.max_physical_writes) }}</template>
        </el-table-column>
        <el-table-column prop="min_physical_writes" label="最小" width="100">
          <template #default="{ row }">{{ formatMetric(row.min_physical_writes) }}</template>
        </el-table-column>
      </el-table-column>
      <el-table-column label="操作" width="110">
        <template #default="{ row }">
          <el-button
            link
            type="primary"
            size="small"
            data-test="summary-drill"
            @click="emit('drill', row)"
          >
            查看明细
          </el-button>
        </template>
      </el-table-column>
      <template #empty>
        <div class="summary-empty" data-test="summary-empty">当前时间窗口内没有等待会话</div>
      </template>
    </el-table>
    <el-pagination
      data-test="summary-pagination"
      class="summary-pagination"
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
.summary-pagination {
  margin-top: 12px;
  justify-content: flex-end;
}

.summary-empty {
  padding: 24px 0;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}
</style>
