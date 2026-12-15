<script setup lang="ts">
interface Props {
  title: string
  value: number | string
  unit?: string
  hint?: string
  tone?: 'default' | 'danger' | 'warning' | 'success'
  clickable?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  unit: '',
  hint: '',
  tone: 'default',
  clickable: false,
})

const emit = defineEmits<{ (event: 'select'): void }>()

function handleClick() {
  if (props.clickable) emit('select')
}
</script>

<template>
  <div
    class="kpi-card"
    :class="[`tone-${props.tone}`, { 'is-clickable': props.clickable }]"
    data-testid="kpi-card"
    @click="handleClick"
  >
    <div class="kpi-title">{{ props.title }}</div>
    <div class="kpi-value">
      {{ props.value }}<span v-if="props.unit" class="kpi-unit">{{ props.unit }}</span>
    </div>
    <div v-if="props.hint" class="kpi-hint">{{ props.hint }}</div>
  </div>
</template>

<style scoped>
.kpi-card {
  position: relative;
  padding: 16px 18px;
  border-radius: 10px;
  background: var(--el-bg-color-overlay);
  border: 1px solid var(--el-border-color-light);
  min-height: 96px;
  transition: box-shadow 0.2s ease, transform 0.2s ease;
}

.kpi-card.is-clickable {
  cursor: pointer;
}

.kpi-card.is-clickable:hover {
  box-shadow: 0 4px 16px rgba(0, 0, 0, 0.12);
  transform: translateY(-1px);
}

.kpi-card::before {
  content: '';
  position: absolute;
  left: 0;
  top: 16px;
  bottom: 16px;
  width: 3px;
  border-radius: 3px;
  background: var(--el-color-primary);
}

.kpi-card.tone-danger::before {
  background: var(--el-color-danger);
}

.kpi-card.tone-warning::before {
  background: var(--el-color-warning);
}

.kpi-card.tone-success::before {
  background: var(--el-color-success);
}

.kpi-title {
  font-size: 13px;
  color: var(--el-text-color-secondary);
}

.kpi-value {
  margin-top: 10px;
  font-size: 26px;
  font-weight: 600;
  line-height: 1.1;
  color: var(--el-text-color-primary);
}

.kpi-unit {
  margin-left: 4px;
  font-size: 13px;
  font-weight: 400;
  color: var(--el-text-color-secondary);
}

.kpi-hint {
  margin-top: 8px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
</style>
