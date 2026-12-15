<script setup lang="ts">
import { reactive, watch } from 'vue'
import type { WaitEventOption } from '@/api/instanceDetail'

export interface SessionFilterValues {
  db_user: string
  client_addr: string
  database_name: string
  active_only: boolean
  wait_event: string
  wait_class: string
  sql_keyword: string
}

const props = withDefaults(
  defineProps<{
    modelValue: SessionFilterValues
    waitEventOptions?: WaitEventOption[]
    loading?: boolean
    sqlKeywordHint?: string
  }>(),
  {
    waitEventOptions: () => [],
    loading: false,
    sqlKeywordHint: '匹配 SQL 文本',
  },
)

const emit = defineEmits<{
  (event: 'apply', value: SessionFilterValues): void
  (event: 'reset'): void
}>()

const WAIT_CLASSES = ['LOCK', 'IO', 'NETWORK', 'CPU', 'MEMORY', 'OTHER']

const draft = reactive<SessionFilterValues>({ ...props.modelValue })

watch(
  () => props.modelValue,
  (value) => Object.assign(draft, value),
  { deep: true },
)

function apply() {
  emit('apply', { ...draft })
}

function reset() {
  draft.db_user = ''
  draft.client_addr = ''
  draft.database_name = ''
  draft.active_only = false
  draft.wait_event = ''
  draft.wait_class = ''
  draft.sql_keyword = ''
  emit('reset')
}
</script>

<template>
  <div class="session-filter-panel" data-test="session-filter-panel" v-loading="props.loading">
    <div class="filter-grid">
      <el-input
        v-model="draft.db_user"
        placeholder="数据库用户"
        clearable
        data-test="filter-db-user"
      />
      <el-input
        v-model="draft.client_addr"
        placeholder="来源 IP"
        clearable
        data-test="filter-client-addr"
      />
      <el-input
        v-model="draft.database_name"
        placeholder="数据库/服务名"
        clearable
        data-test="filter-database-name"
      />
      <div class="active-only-filter">
        <span class="active-only-label">会话状态</span>
        <el-switch
          v-model="draft.active_only"
          active-text="仅看活跃会话"
          data-test="filter-active-only"
        />
      </div>
      <el-select
        v-model="draft.wait_event"
        placeholder="等待事件"
        filterable
        clearable
        data-test="filter-wait-event"
      >
        <el-option
          v-for="item in props.waitEventOptions"
          :key="item.event_name"
          :label="item.event_name"
          :value="item.event_name"
        />
      </el-select>
      <el-select
        v-model="draft.wait_class"
        placeholder="等待类别"
        clearable
        data-test="filter-wait-class"
      >
        <el-option v-for="item in WAIT_CLASSES" :key="item" :label="item" :value="item" />
      </el-select>
      <el-input
        v-model="draft.sql_keyword"
        :placeholder="`SQL 关键字（${props.sqlKeywordHint}）`"
        clearable
        data-test="filter-sql-keyword"
      />
      <div class="filter-actions">
        <el-button type="primary" data-test="session-filter-apply" @click="apply">筛选</el-button>
        <el-button data-test="session-filter-reset" @click="reset">重置</el-button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.session-filter-panel {
  margin: 4px 0 12px;
  padding: 12px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  background: var(--el-fill-color-lighter);
}

.filter-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
}

.filter-actions {
  display: flex;
  align-items: center;
}

.active-only-filter {
  display: flex;
  align-items: center;
  gap: 8px;
}

.active-only-label {
  color: var(--el-text-color-regular);
  font-size: 13px;
  white-space: nowrap;
}

@media (max-width: 1200px) {
  .filter-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
