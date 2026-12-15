<script setup lang="ts">
import { computed } from 'vue'
import { formatNumber } from '@/utils/format'
import { formatDuration } from '@/utils/time'
import type { TopWaitItem } from '@/api/dashboard'

const props = withDefaults(
  defineProps<{
    items: TopWaitItem[]
    limit?: number
    showSessions?: boolean
  }>(),
  { limit: 10, showSessions: true },
)

const visibleItems = computed(() => props.items.slice(0, props.limit))
const maxTotal = computed(() =>
  Math.max(1, ...visibleItems.value.map((item) => Number(item.total_ms) || 0)),
)

function barWidth(totalMs: number): string {
  const ratio = Math.min(1, Math.max(0, (Number(totalMs) || 0) / maxTotal.value))
  return `${(ratio * 100).toFixed(1)}%`
}

const classTone: Record<string, string> = {
  LOCK: 'lock',
  IO: 'io',
  NETWORK: 'network',
  CPU: 'cpu',
  MEMORY: 'memory',
  OTHER: 'other',
}
</script>

<template>
  <div class="wait-top-list" data-testid="wait-top-list">
    <div v-if="visibleItems.length === 0" class="wait-empty">暂无等待事件数据</div>
    <div
      v-for="(item, index) in visibleItems"
      :key="`${item.event_name}-${item.wait_class}-${index}`"
      class="wait-row"
      :data-testid="`wait-row-${index}`"
    >
      <span class="wait-rank">{{ index + 1 }}</span>
      <div class="wait-main">
        <div class="wait-line">
          <span class="wait-event" :title="item.event_name">{{ item.event_name }}</span>
          <span class="wait-class" :class="classTone[item.wait_class] || 'other'">
            {{ item.wait_class }}
          </span>
        </div>
        <div class="wait-bar">
          <div class="wait-bar-inner" :style="{ width: barWidth(item.total_ms) }"></div>
        </div>
      </div>
      <div class="wait-meta">
        <span class="wait-total">{{ formatDuration(item.total_ms) }}</span>
        <span class="wait-samples">
          {{ formatNumber(item.samples, 0) }} 次
          <template v-if="props.showSessions && item.sessions !== null && item.sessions !== undefined">
            / {{ formatNumber(item.sessions, 0) }} 会话
          </template>
        </span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.wait-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 0;
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.wait-row:last-child {
  border-bottom: none;
}

.wait-rank {
  width: 20px;
  text-align: center;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.wait-main {
  flex: 1;
  min-width: 0;
}

.wait-line {
  display: flex;
  align-items: center;
  gap: 8px;
}

.wait-event {
  font-size: 13px;
  color: var(--el-text-color-primary);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.wait-class {
  flex-shrink: 0;
  padding: 0 6px;
  border-radius: 4px;
  font-size: 11px;
  line-height: 18px;
  background: var(--el-fill-color);
  color: var(--el-text-color-regular);
}

.wait-class.lock {
  background: rgba(245, 108, 108, 0.14);
  color: var(--el-color-danger);
}

.wait-class.io {
  background: rgba(64, 158, 255, 0.14);
  color: var(--el-color-primary);
}

.wait-class.network {
  background: rgba(54, 207, 201, 0.16);
  color: #13a8a8;
}

.wait-class.cpu {
  background: rgba(230, 162, 60, 0.16);
  color: var(--el-color-warning);
}

.wait-bar {
  margin-top: 6px;
  height: 5px;
  border-radius: 3px;
  background: var(--el-fill-color-light);
  overflow: hidden;
}

.wait-bar-inner {
  height: 100%;
  border-radius: 3px;
  background: linear-gradient(90deg, var(--el-color-primary), var(--el-color-primary-light-5));
}

.wait-meta {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 2px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
}

.wait-total {
  color: var(--el-text-color-primary);
  font-weight: 600;
}

.wait-empty {
  padding: 24px 0;
  text-align: center;
  font-size: 13px;
  color: var(--el-text-color-secondary);
}
</style>
