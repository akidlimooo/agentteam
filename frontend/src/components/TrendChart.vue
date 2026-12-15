<script setup lang="ts">
import * as echarts from 'echarts'
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useThemeStore } from '@/stores/theme'

export interface TrendSeries {
  name: string
  points: { ts: string; value: number }[]
}

const props = withDefaults(
  defineProps<{
    series: TrendSeries[]
    height?: string
    yName?: string
    area?: boolean
    /** v2.1：允许点击数据点（事件趋势图用于跳转会话明细） */
    clickable?: boolean
  }>(),
  { height: '280px', yName: '', area: false, clickable: false },
)

const emit = defineEmits<{
  (event: 'point-click', payload: { ts: string; values: Record<string, number> }): void
}>()

const container = ref<HTMLDivElement | null>(null)
const themeStore = useThemeStore()
let chart: echarts.ECharts | null = null
/** v2.5：同一批数据不重复全量重绘（主题切换等强制刷新除外） */
let lastSignature = ''

const isDark = computed(() => themeStore.resolvedMode === 'dark')

function formatPointTime(ms: number): string {
  return new Date(ms).toLocaleString('zh-CN', { hour12: false })
}

/** 悬停提示：展示时间点与各系列在该时刻的数值（与跳转数据同源） */
function tooltipFormatter(params: unknown): string {
  const list = Array.isArray(params) ? params : []
  if (!list.length) return ''
  const first = list[0] as { axisValue?: number | string; value?: unknown }
  const data = Array.isArray(first.value) ? first.value : []
  const rawTime = Number(data[0] ?? first.axisValue)
  const title = Number.isFinite(rawTime) ? formatPointTime(rawTime) : String(first.axisValue ?? '')
  const lines = list.map((item) => {
    const point = item as { marker?: string; seriesName?: string; value?: unknown }
    const values = Array.isArray(point.value) ? point.value : []
    const value = Number(values[1] ?? point.value)
    return `${point.marker ?? ''}${point.seriesName ?? ''}：${
      Number.isFinite(value) ? value : '-'
    }`
  })
  return [title, ...lines].join('<br/>')
}

/** 点击图表任意位置：按横轴位置定位最近的时间点（折线较细，点在附近也生效） */
function onChartClick(event: { offsetX: number; offsetY: number }): void {
  if (!props.clickable || !chart) return
  const pixel: [number, number] = [event.offsetX, event.offsetY]
  if (!chart.containPixel({ gridIndex: 0 }, pixel)) return
  const clickedMs = Number(chart.convertFromPixel({ xAxisIndex: 0 }, pixel[0]))
  if (!Number.isFinite(clickedMs)) return
  let nearestMs: number | null = null
  for (const item of props.series) {
    for (const point of item.points) {
      const ms = new Date(point.ts).getTime()
      if (!Number.isFinite(ms)) continue
      if (nearestMs === null || Math.abs(ms - clickedMs) < Math.abs(nearestMs - clickedMs)) {
        nearestMs = ms
      }
    }
  }
  if (nearestMs === null) return
  const values: Record<string, number> = {}
  for (const item of props.series) {
    const point = item.points.find((candidate) => new Date(candidate.ts).getTime() === nearestMs)
    if (point) values[item.name] = point.value
  }
  emit('point-click', { ts: new Date(nearestMs).toISOString(), values })
}

function buildOption(): echarts.EChartsOption {
  const axisColor = isDark.value ? '#5c5f66' : '#dcdfe6'
  const textColor = isDark.value ? '#a3a6ad' : '#606266'
  return {
    backgroundColor: 'transparent',
    // v2.5：概览首屏优先可见，关闭入场动画
    animation: false,
    color: ['#409eff', '#67c23a', '#e6a23c', '#f56c6c', '#9254de', '#36cfc9'],
    grid: { left: 48, right: 20, top: 36, bottom: 32 },
    tooltip: {
      trigger: 'axis',
      formatter: tooltipFormatter,
      valueFormatter: (value) => (typeof value === 'number' ? value.toFixed(2) : String(value ?? '')),
    },
    legend: {
      show: props.series.length > 1,
      top: 0,
      textStyle: { color: textColor },
    },
    xAxis: {
      type: 'time',
      axisLine: { lineStyle: { color: axisColor } },
      axisLabel: { color: textColor },
      splitLine: { show: false },
    },
    yAxis: {
      type: 'value',
      name: props.yName,
      nameTextStyle: { color: textColor },
      axisLabel: { color: textColor },
      splitLine: { lineStyle: { color: axisColor, type: 'dashed' } },
    },
    series: props.series.map((item) => ({
      name: item.name,
      type: 'line' as const,
      smooth: true,
      showSymbol: false,
      areaStyle: props.area ? { opacity: 0.12 } : undefined,
      data: item.points.map((point) => [new Date(point.ts).getTime(), point.value]),
    })),
  }
}

function render(force = false) {
  if (!container.value) return
  if (!chart) {
    chart = echarts.init(container.value)
    // 通过 ZRender 捕获整块绘图区点击，避免必须精确点中隐藏的数据点
    chart.getZr().on('click', onChartClick)
  }
  const signature = JSON.stringify(props.series)
  if (!force && signature === lastSignature) return
  lastSignature = signature
  chart.setOption(buildOption(), true)
}

function resize() {
  chart?.resize()
}

onMounted(() => {
  render()
  window.addEventListener('resize', resize)
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', resize)
  chart?.dispose()
  chart = null
})

watch(() => props.series, () => render(), { deep: true })
watch(isDark, () => render(true))
</script>

<template>
  <div class="trend-chart">
    <div ref="container" class="trend-chart-canvas" :style="{ height: props.height }"></div>
    <div v-if="props.series.every((item) => item.points.length === 0)" class="trend-chart-empty">
      暂无趋势数据
    </div>
  </div>
</template>

<style scoped>
.trend-chart {
  position: relative;
  width: 100%;
}

.trend-chart-canvas {
  width: 100%;
}

.trend-chart-empty {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 13px;
  color: var(--el-text-color-secondary);
  pointer-events: none;
}
</style>
