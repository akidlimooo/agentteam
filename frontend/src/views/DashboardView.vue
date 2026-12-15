<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { dashboardApi, type InstanceHealthItem, type TopWaitItem } from '@/api/dashboard'
import { apiErrorMessage } from '@/api/client'
import { usePageTimeRange } from '@/composables/usePageTimeRange'
import { pickDrillInstance, type DrillKind } from '@/utils/navigation'
import { formatNumber } from '@/utils/format'
import { formatDateTime } from '@/utils/time'
import KpiCard from '@/components/KpiCard.vue'
import TimeRangeBar from '@/components/TimeRangeBar.vue'
import TrendChart from '@/components/TrendChart.vue'
import WaitTopList from '@/components/WaitTopList.vue'

const router = useRouter()
const { range, params, label, setValue } = usePageTimeRange('today')

const healthItems = ref<InstanceHealthItem[]>([])
const topWaits = ref<TopWaitItem[]>([])
const trendSeries = ref<{ name: string; points: { ts: string; value: number }[] }[]>([])
const loading = ref(false)
const lastUpdated = ref<Date | null>(null)

const DB_TYPE_LABELS: Record<string, string> = {
  postgresql: 'PostgreSQL',
  mysql: 'MySQL',
  oracle: 'Oracle',
  sqlserver: 'SQL Server',
}

// KPI 直接由实例健康列表聚合，避免与 /instance-health 重复触发同一份重查询
const kpi = computed(() => {
  const enabled = healthItems.value.filter((item) => item.enabled)
  return {
    instances_total: healthItems.value.length,
    instances_normal: enabled.filter((item) => !item.abnormal).length,
    sessions_active: Math.round(enabled.reduce((sum, item) => sum + item.sessions_active, 0)),
    blocking_total: Math.round(enabled.reduce((sum, item) => sum + item.blocking_sessions, 0)),
    abnormal_instances: healthItems.value.filter((item) => item.abnormal).length,
  }
})

const abnormalCount = computed(() => kpi.value.abnormal_instances)
const blockingTotal = computed(() => kpi.value.blocking_total)

async function load() {
  loading.value = true
  try {
    const [trendRes, waitRes, healthRes] = await Promise.all([
      dashboardApi.sessionTrend(params.value, true),
      dashboardApi.topWaits(params.value, 10),
      dashboardApi.instanceHealth(),
    ])
    topWaits.value = waitRes.data.items
    healthItems.value = healthRes.data.items

    const buckets = new Map<string, Map<string, number>>()
    for (const point of trendRes.data.series ?? []) {
      if (!buckets.has(point.db_type)) buckets.set(point.db_type, new Map())
      buckets.get(point.db_type)!.set(point.ts, point.value)
    }
    trendSeries.value = Array.from(buckets.entries()).map(([dbType, values]) => ({
      name: DB_TYPE_LABELS[dbType] || dbType,
      points: Array.from(values.entries())
        .map(([ts, value]) => ({ ts, value }))
        .sort((a, b) => a.ts.localeCompare(b.ts)),
    }))
    lastUpdated.value = new Date()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    loading.value = false
  }
}

function drill(path: string, extra: Record<string, string> = {}) {
  // 时间范围固定在本页，不再通过 URL 带给其他模块
  router.push({ path, query: { ...extra } })
}

const DRILL_TABS: Record<DrillKind, string> = {
  sessions: 'sessions',
  blocking: 'blocking',
  abnormal: 'overview',
}

/** KPI / 趋势图下钻：选中对应实例的详情 Tab；无实例或无该状态时退回实例列表。 */
function drillKpi(kind: 'total' | DrillKind) {
  if (kind === 'total') {
    drill('/instances')
    return
  }
  const instanceId = pickDrillInstance(kind, healthItems.value)
  if (instanceId === null) {
    drill('/instances')
    return
  }
  drill(`/instances/${instanceId}`, { tab: DRILL_TABS[kind] })
}

function drillInstance(item: InstanceHealthItem) {
  drill(`/instances/${item.id}`, { tab: 'overview' })
}

onMounted(load)
watch(() => [range.key, range.start, range.end], load)
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h2 class="page-title">总览仪表盘</h2>
      <span class="page-subtitle">
        {{ label }} 时间范围
        <template v-if="lastUpdated"> · 更新于 {{ formatDateTime(lastUpdated) }}</template>
      </span>
      <div class="page-actions">
        <TimeRangeBar :model-value="range" @update:model-value="setValue" />
        <el-button @click="load">刷新</el-button>
      </div>
    </div>

    <div class="kpi-grid">
      <KpiCard
        title="实例总数"
        :value="kpi.instances_total"
        :hint="`正常 ${kpi.instances_normal} 个`"
        clickable
        @select="drillKpi('total')"
      />
      <KpiCard
        title="活跃会话"
        :value="kpi.sessions_active"
        hint="全实例当前活跃会话"
        clickable
        @select="drillKpi('sessions')"
      />
      <KpiCard
        title="阻塞会话"
        :value="blockingTotal"
        tone="danger"
        :hint="blockingTotal > 0 ? '存在阻塞，请下钻排查' : '当前无阻塞'"
        clickable
        @select="drillKpi('blocking')"
      />
      <KpiCard
        title="异常实例"
        :value="abnormalCount"
        :tone="abnormalCount > 0 ? 'warning' : 'success'"
        :hint="abnormalCount > 0 ? '连续采集失败或无快照' : '全部实例采集正常'"
        clickable
        @select="drillKpi('abnormal')"
      />
    </div>

    <div class="grid-2">
      <section class="panel" v-loading="loading">
        <div class="panel-title">
          活跃会话趋势（按数据库类型）
          <span class="text-muted" style="font-size: 12px">点击下钻最繁忙实例</span>
        </div>
        <div class="drill-chart" @click="drillKpi('sessions')">
          <TrendChart :series="trendSeries" :height="'300px'" :area="true" />
        </div>
      </section>
      <section class="panel" v-loading="loading">
        <div class="panel-title">
          <span>Top 等待事件</span>
          <span class="text-muted" style="font-size: 12px">{{ label }}</span>
        </div>
        <WaitTopList :items="topWaits" :limit="10" />
      </section>
    </div>

    <section class="panel" style="margin-top: 16px" v-loading="loading">
      <div class="panel-title">
        <span>实例状态</span>
        <span class="text-muted" style="font-size: 12px">按健康度排序</span>
      </div>
      <el-table :data="healthItems" size="small" @row-click="drillInstance">
        <el-table-column prop="name" label="实例" min-width="160">
          <template #default="{ row }">
            <span class="instance-name">{{ row.name }}</span>
            <span class="instance-addr">{{ row.host }}:{{ row.port }}</span>
          </template>
        </el-table-column>
        <el-table-column label="类型" width="110">
          <template #default="{ row }">
            <span class="db-type-text" data-test="dashboard-db-type">{{
              DB_TYPE_LABELS[row.db_type] || row.db_type
            }}</span>
          </template>
        </el-table-column>
        <el-table-column prop="environment" label="环境" width="110" />
        <el-table-column prop="sessions_active" label="活跃会话" width="100">
          <template #default="{ row }">{{ formatNumber(row.sessions_active, 0) }}</template>
        </el-table-column>
        <el-table-column prop="blocking_sessions" label="阻塞会话" width="100">
          <template #default="{ row }">
            <span :class="{ 'text-danger': row.blocking_sessions > 0 }">
              {{ formatNumber(row.blocking_sessions, 0) }}
            </span>
          </template>
        </el-table-column>
        <el-table-column label="最近采集" width="170">
          <template #default="{ row }">{{ formatDateTime(row.last_collect_at) }}</template>
        </el-table-column>
        <el-table-column label="健康度" width="100">
          <template #default="{ row }">
            <el-tag :type="row.abnormal ? 'danger' : 'success'" size="small">
              {{ row.abnormal ? '异常' : '正常' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="最近错误" min-width="180" show-overflow-tooltip>
          <template #default="{ row }">
            <span :class="{ 'text-danger': row.last_error }">{{ row.last_error || '-' }}</span>
          </template>
        </el-table-column>
      </el-table>
      <div v-if="healthItems.length === 0" class="empty-tip">暂无实例，请先在实例管理中接入数据库</div>
    </section>
  </div>
</template>

<style scoped>
.drill-chart {
  cursor: pointer;
}

.instance-name {
  font-weight: 600;
  margin-right: 8px;
}

.instance-addr {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

:deep(.el-table__row) {
  cursor: pointer;
}
</style>
