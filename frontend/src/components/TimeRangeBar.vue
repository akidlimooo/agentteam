<script setup lang="ts">
import { computed } from 'vue'
import { ElMessage } from 'element-plus'
import { RANGE_OPTIONS, resolveRange, type RangeKey } from '@/utils/time'
import type { PageTimeRange } from '@/composables/usePageTimeRange'

const props = defineProps<{
  modelValue: PageTimeRange
}>()

const emit = defineEmits<{
  'update:modelValue': [value: PageTimeRange]
}>()

const INVALID_MESSAGE = '开始时间必须早于结束时间'

const selected = computed<RangeKey>({
  get: () => props.modelValue.key,
  set: (value) => applyPreset(value),
})

function emitRange(key: RangeKey, start: Date, end: Date): void {
  if (start.getTime() >= end.getTime()) {
    ElMessage.warning(INVALID_MESSAGE)
    return
  }
  emit('update:modelValue', {
    key,
    start: start.toISOString(),
    end: end.toISOString(),
  })
}

/** 选择快捷项：自定义沿用当前起止，其余按当前时刻重算并固定。 */
function applyPreset(key: RangeKey): void {
  if (key === 'custom') {
    const { start, end } = resolveRange(
      'custom',
      props.modelValue.start,
      props.modelValue.end,
    )
    emitRange('custom', start, end)
    return
  }
  const { start, end } = resolveRange(key)
  emitRange(key, start, end)
}

function onBoundaryChange(which: 'start' | 'end', value: string | Date | null): void {
  if (!value) return
  const next = new Date(value)
  if (Number.isNaN(next.getTime())) return
  const start = which === 'start' ? next : new Date(props.modelValue.start)
  const end = which === 'end' ? next : new Date(props.modelValue.end)
  emitRange('custom', start, end)
}
</script>

<template>
  <div class="time-range-bar">
    <el-select v-model="selected" class="range-select" size="default" style="width: 150px">
      <el-option
        v-for="option in RANGE_OPTIONS"
        :key="option.value"
        :label="option.label"
        :value="option.value"
      />
    </el-select>
    <el-date-picker
      :model-value="modelValue.start"
      type="datetime"
      placeholder="开始时间"
      value-format="YYYY-MM-DDTHH:mm:ssZ"
      size="default"
      class="range-start"
      @update:model-value="onBoundaryChange('start', $event)"
    />
    <el-date-picker
      :model-value="modelValue.end"
      type="datetime"
      placeholder="结束时间"
      value-format="YYYY-MM-DDTHH:mm:ssZ"
      size="default"
      class="range-end"
      @update:model-value="onBoundaryChange('end', $event)"
    />
  </div>
</template>

<style scoped>
.time-range-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
</style>
