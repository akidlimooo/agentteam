<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox, type FormInstance, type FormRules } from 'element-plus'
import {
  DB_TYPES,
  defaultPortFor,
  instancesApi,
  type ConnectionTestResult,
  type DbType,
  type Instance,
  type InstancePayload,
} from '@/api/instances'
import { apiErrorMessage } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { useInstanceStore } from '@/stores/instance'
import { invalidateRequestCache } from '@/utils/requestCache'
import { formatDateTime } from '@/utils/time'

// 子页面固定数据库类型（由类型子路由以 props 传入，缺省 Oracle）
const props = withDefaults(defineProps<{ dbType?: DbType }>(), { dbType: 'oracle' })

const router = useRouter()
const store = useInstanceStore()
const auth = useAuthStore()

const dialogVisible = ref(false)
const editingId = ref<number | null>(null)
const saving = ref(false)
const testing = ref(false)
const testingId = ref<number | null>(null)
const testResult = ref<ConnectionTestResult | null>(null)
// 编辑存量非生产/测试环境实例时，记录原值用于提示
const legacyEnv = ref('')
const formRef = ref<FormInstance>()

const form = reactive<InstancePayload>({
  name: '',
  // v1.2：默认 Oracle，且锁定为当前类型子页
  db_type: props.dbType,
  host: '127.0.0.1',
  port: defaultPortFor(props.dbType) ?? 1521,
  database_name: '',
  username: '',
  password: '',
  business_system: '',
  remark: '',
  environment: 'production',
  enabled: true,
  sample_interval_s: null,
})

const dialogTitle = computed(() => (editingId.value ? '编辑实例' : '新增实例'))

const DB_TYPE_LABELS: Record<string, string> = {
  postgresql: 'PostgreSQL',
  mysql: 'MySQL',
  oracle: 'Oracle',
  sqlserver: 'SQL Server',
}

const ENV_LABELS: Record<string, string> = {
  production: '生产环境',
  test: '测试环境',
}

// V3：环境枚举收敛为生产/测试两项
const ENV_OPTIONS = [
  { label: '生产环境', value: 'production' },
  { label: '测试环境', value: 'test' },
]

function envLabel(value: string): string {
  return ENV_LABELS[value] || value
}

// 实例搜索：实例名 / IP / 数据库名 / 业务系统 四维度模糊匹配（不区分大小写），叠加类型与环境筛选
const keyword = ref('')
const filterEnv = ref('')

/** 当前子页类型（子路由固定） */
const currentType = computed<DbType>(() => props.dbType)
const currentTypeLabel = computed(() => DB_TYPE_LABELS[currentType.value] || currentType.value)

const filteredInstances = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  return store.instances.filter((row) => {
    if (row.db_type !== currentType.value) return false
    if (filterEnv.value && row.environment !== filterEnv.value) return false
    if (!kw) return true
    return (
      row.name.toLowerCase().includes(kw) ||
      String(row.host).toLowerCase().includes(kw) ||
      (row.database_name ?? '').toLowerCase().includes(kw) ||
      (row.business_system ?? '').toLowerCase().includes(kw)
    )
  })
})

const hasFilter = computed(() => Boolean(keyword.value.trim() || filterEnv.value))

/** v1.2 实时校验：数据库名必填；新增时密码必填；编辑时密码留空表示不修改 */
const formRules = computed<FormRules>(() => ({
  name: [{ required: true, message: '请填写实例名称', trigger: 'blur' }],
  host: [{ required: true, message: '请填写主机地址', trigger: 'blur' }],
  username: [{ required: true, message: '请填写用户名', trigger: 'blur' }],
  database_name: [{ required: true, message: '请填写数据库名', trigger: ['blur', 'change'] }],
  password: editingId.value
    ? []
    : [{ required: true, message: '请填写数据库密码', trigger: ['blur', 'change'] }],
}))

function clearFilters() {
  keyword.value = ''
  filterEnv.value = ''
}

function resetForm() {
  form.name = ''
  form.db_type = currentType.value
  form.host = '127.0.0.1'
  form.port = defaultPortFor(currentType.value) ?? 1521
  form.database_name = ''
  form.username = ''
  form.password = ''
  form.business_system = ''
  form.remark = ''
  form.environment = 'production'
  form.enabled = true
  form.sample_interval_s = null
  testResult.value = null
  legacyEnv.value = ''
  formRef.value?.clearValidate()
}

function openCreate() {
  editingId.value = null
  resetForm()
  dialogVisible.value = true
}

function openEdit(row: Instance) {
  editingId.value = row.id
  form.name = row.name
  form.db_type = row.db_type
  form.host = row.host
  form.port = row.port
  form.database_name = row.database_name ?? ''
  form.username = row.username
  form.password = ''
  form.business_system = row.business_system ?? ''
  form.remark = row.remark ?? ''
  // 存量环境值（如预发/开发）已不再支持：默认选生产，保存即完成手工调整
  const supported = ENV_OPTIONS.some((item) => item.value === row.environment)
  legacyEnv.value = supported ? '' : row.environment
  form.environment = supported ? row.environment : 'production'
  form.enabled = row.enabled
  form.sample_interval_s = row.sample_interval_s ?? null
  testResult.value = null
  dialogVisible.value = true
}

async function validateForm(): Promise<boolean> {
  if (!form.port || form.port < 1 || form.port > 65535) {
    ElMessage.warning('端口需在 1~65535 之间')
    return false
  }
  if (!(form.database_name || '').trim()) {
    ElMessage.warning('请填写数据库名')
    return false
  }
  if (!editingId.value && !form.password) {
    ElMessage.warning('请输入数据库密码')
    return false
  }
  try {
    await formRef.value?.validate()
  } catch {
    ElMessage.warning('请先补全标红的必填项')
    return false
  }
  return true
}

async function save() {
  if (!(await validateForm())) return
  saving.value = true
  try {
    const payload: InstancePayload = { ...form, password: form.password || '' }
    if (editingId.value) {
      const { data } = await instancesApi.update(editingId.value, payload)
      store.upsert(data)
      ElMessage.success('实例已更新')
    } else {
      const { data } = await instancesApi.create(payload)
      store.upsert(data)
      ElMessage.success('实例已创建')
    }
    dialogVisible.value = false
    await store.fetchAll()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    saving.value = false
  }
}

async function testConnection() {
  testing.value = true
  testResult.value = null
  try {
    const { data } = editingId.value && !form.password
      ? await instancesApi.testSaved(editingId.value)
      : await instancesApi.testConnection({
          db_type: form.db_type,
          host: form.host,
          port: form.port,
          database_name: form.database_name || null,
          username: form.username,
          password: form.password,
        })
    testResult.value = data
    if (data.ok) {
      ElMessage.success(`${data.message}${data.version ? `（${data.version}）` : ''}`)
    } else {
      ElMessage.error(data.message)
    }
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    testing.value = false
  }
}

async function testSaved(row: Instance) {
  testingId.value = row.id
  try {
    const { data } = await instancesApi.testSaved(row.id)
    if (data.ok) {
      ElMessage.success(`${row.name}：${data.message}${data.version ? `（${data.version}）` : ''}`)
    } else {
      ElMessage.error(`${row.name}：${data.message}`)
    }
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    testingId.value = null
  }
}

async function collectNow(row: Instance) {
  testingId.value = row.id
  try {
    const { data } = await instancesApi.collect(row.id)
    ElMessage.success(
      `采集完成：会话 ${data.sessions} 条，等待 ${data.waits} 条，指标 ${data.metrics} 条`,
    )
    await store.fetchAll()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    testingId.value = null
  }
}

async function toggleEnabled(row: Instance, value: unknown) {
  const enabled = Boolean(value)
  try {
    const { data } = await instancesApi.setEnabled(row.id, enabled)
    store.upsert(data)
    ElMessage.success(`${row.name} 已${enabled ? '启用' : '停用'}采集`)
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

async function remove(row: Instance) {
  try {
    await ElMessageBox.confirm(`确认删除实例 ${row.name}？删除后历史数据仍会保留。`, '删除实例', {
      type: 'warning',
      confirmButtonText: '删除',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  try {
    await instancesApi.remove(row.id)
    ElMessage.success('实例已删除')
    await store.fetchAll()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

function openDetail(row: Instance, tab = 'overview') {
  // 时间范围由实例详情页独立维护，列表跳转只带 Tab
  router.push({ path: `/instances/${row.id}`, query: { tab } })
}

async function loadInstances() {
  // 手动刷新与增删改后强制重取，避免命中短期缓存
  invalidateRequestCache('instances:')
  await store.fetchAll()
}

onMounted(() => {
  loadInstances().catch((error) => ElMessage.error(apiErrorMessage(error)))
})
</script>

<template>
  <div class="page">
    <div class="page-header">
      <h2 class="page-title">{{ currentTypeLabel }} 实例</h2>
      <span class="page-subtitle">仅展示与管理本类型数据库实例（只读接入）</span>
      <div class="page-actions">
        <el-button :loading="store.loading" @click="loadInstances">刷新</el-button>
        <el-button v-if="auth.isAdmin" type="primary" @click="openCreate">新增实例</el-button>
      </div>
    </div>

    <section class="panel">
      <div class="filter-bar">
        <el-input
          v-model="keyword"
          class="filter-search"
          placeholder="搜索实例名 / IP / 数据库名 / 业务系统（支持部分匹配）"
          clearable
        />
        <el-select
          v-model="filterEnv"
          class="filter-select"
          placeholder="全部环境"
          clearable
          size="default"
        >
          <el-option label="全部环境" value="" />
          <el-option
            v-for="item in ENV_OPTIONS"
            :key="item.value"
            :label="item.label"
            :value="item.value"
          />
        </el-select>
        <el-button v-if="hasFilter" size="small" text @click="clearFilters">清空筛选</el-button>
      </div>

      <el-table
        v-loading="store.loading"
        :data="filteredInstances"
        size="small"
        row-key="id"
      >
        <el-table-column prop="name" label="实例名称" min-width="150">
          <template #default="{ row }">
            <el-link type="primary" :underline="false" @click="openDetail(row)">
              {{ row.name }}
            </el-link>
          </template>
        </el-table-column>
        <el-table-column label="类型" width="110">
          <template #default="{ row }">
            <span class="db-type-text" data-test="instance-db-type">{{
              DB_TYPE_LABELS[row.db_type] || row.db_type
            }}</span>
          </template>
        </el-table-column>
        <el-table-column label="地址" min-width="170">
          <template #default="{ row }">{{ row.host }}:{{ row.port }}</template>
        </el-table-column>
        <el-table-column prop="database_name" label="数据库" width="120">
          <template #default="{ row }">{{ row.database_name || '-' }}</template>
        </el-table-column>
        <el-table-column label="业务系统" width="130">
          <template #default="{ row }">{{ row.business_system || '-' }}</template>
        </el-table-column>
        <el-table-column prop="environment" label="环境" width="130">
          <template #default="{ row }">
            <span>{{ envLabel(row.environment) }}</span>
            <el-tag
              v-if="row.environment_deprecated"
              type="warning"
              size="small"
              class="env-deprecated-tag"
            >
              需调整
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="采集间隔" width="100">
          <template #default="{ row }">{{ row.current_interval_s || 5 }}s</template>
        </el-table-column>
        <el-table-column label="最近采集" width="170">
          <template #default="{ row }">{{ formatDateTime(row.last_collect_at) }}</template>
        </el-table-column>
        <el-table-column label="最近耗时" width="110">
          <template #default="{ row }">
            <el-tooltip v-if="row.last_collect_ms != null" placement="top">
              <template #content>
                <div>
                  排队 {{ row.last_queue_ms ?? 0 }}ms / 建连 {{ row.last_connect_ms ?? 0 }}ms /
                  采集 {{ row.last_collect_ms }}ms
                </div>
                <div v-if="row.last_stage_timings">
                  <span
                    v-for="(seconds, name) in row.last_stage_timings"
                    :key="name"
                    style="margin-right: 8px"
                  >
                    {{ name }} {{ Math.round(seconds * 1000) }}ms
                  </span>
                </div>
                <div>丢 tick {{ row.skipped_ticks ?? 0 }} 次</div>
              </template>
              <span
                :class="{
                  'text-danger':
                    row.last_collect_ms > (row.current_interval_s || 5) * 1000,
                }"
              >
                {{ row.last_collect_ms }}ms
              </span>
            </el-tooltip>
            <span v-else>-</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="100">
          <template #default="{ row }">
            <el-tag v-if="row.abnormal" type="danger" size="small">异常</el-tag>
            <el-tag v-else type="success" size="small">正常</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="采集开关" width="90">
          <template #default="{ row }">
            <el-switch
              v-if="auth.isAdmin"
              :model-value="row.enabled"
              size="small"
              @update:model-value="toggleEnabled(row, $event)"
            />
            <el-tag v-else :type="row.enabled ? 'success' : 'info'" size="small">
              {{ row.enabled ? '已启用' : '已停用' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="最近错误" min-width="180" show-overflow-tooltip>
          <template #default="{ row }">
            <span :class="{ 'text-danger': row.last_error }">{{ row.last_error || '-' }}</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="340" fixed="right">
          <template #default="{ row }">
            <div class="op-col">
              <el-button size="small" text type="primary" @click="openDetail(row)">详情</el-button>
              <el-button
                size="small"
                text
                :loading="testingId === row.id"
                @click="testSaved(row)"
              >
                测试连接
              </el-button>
              <el-button
                v-if="auth.isAdmin"
                size="small"
                text
                :loading="testingId === row.id"
                @click="collectNow(row)"
              >
                立即采集
              </el-button>
              <el-button v-if="auth.isAdmin" size="small" text @click="openEdit(row)">编辑</el-button>
              <el-button v-if="auth.isAdmin" size="small" text type="danger" @click="remove(row)">
                删除
              </el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
      <div v-if="!store.loading && store.instances.length === 0" class="empty-tip">
        暂无实例，点击右上角“新增实例”接入数据库
      </div>
      <div v-else-if="!store.loading && filteredInstances.length === 0" class="empty-tip">
        没有匹配的实例，请调整搜索或筛选条件
      </div>
    </section>

    <el-dialog v-model="dialogVisible" :title="dialogTitle" width="620px" destroy-on-close>
      <el-form ref="formRef" :model="form" :rules="formRules" label-width="100px" size="default">
        <el-row :gutter="16">
          <el-col :span="12">
            <el-form-item label="实例名称" prop="name">
              <el-input v-model="form.name" placeholder="如 prod-pg" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="数据库类型" required>
              <el-select v-model="form.db_type" style="width: 100%" disabled>
                <el-option
                  v-for="item in DB_TYPES"
                  :key="item.value"
                  :label="item.label"
                  :value="item.value"
                />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="主机" prop="host">
              <el-input v-model="form.host" placeholder="10.0.0.10" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="端口" required>
              <el-input-number v-model="form.port" :min="1" :max="65535" style="width: 100%" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="数据库名" prop="database_name">
              <el-input v-model="form.database_name" placeholder="必填，如 ORCL" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="环境">
              <el-select v-model="form.environment" style="width: 100%">
                <el-option
                  v-for="item in ENV_OPTIONS"
                  :key="item.value"
                  :label="item.label"
                  :value="item.value"
                />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="用户名" prop="username">
              <el-input v-model="form.username" placeholder="只读监控账号" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="密码" prop="password">
              <el-input
                v-model="form.password"
                type="password"
                show-password
                :placeholder="editingId ? '留空表示不修改' : '必填，数据库密码'"
              />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="业务系统">
              <el-input v-model="form.business_system" placeholder="可选，如 订单中心" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="启用采集">
              <el-switch v-model="form.enabled" />
            </el-form-item>

            <el-form-item label="采样间隔（秒）">
              <el-input-number
                v-model="form.sample_interval_s"
                :min="5"
                :max="300"
                :value-on-clear="null"
                placeholder="跟随全局"
                style="width: 100%"
              />
              <span style="margin-left: 8px; color: var(--el-text-color-secondary); font-size: 12px">
                留空沿用系统全局间隔，配置后仅影响该实例
              </span>
            </el-form-item>
          </el-col>
          <el-col :span="24">
            <el-form-item label="备注">
              <el-input
                v-model="form.remark"
                type="textarea"
                :rows="2"
                maxlength="512"
                show-word-limit
                placeholder="可选，补充说明"
              />
            </el-form-item>
          </el-col>
        </el-row>
      </el-form>

      <el-alert
        v-if="legacyEnv"
        type="warning"
        :title="`原环境值「${legacyEnv}」已不再支持，已默认选为生产环境`"
        description="保存后即完成调整；如不需要修改可取消。"
        :closable="false"
        show-icon
        style="margin-bottom: 10px"
      />

      <el-alert
        v-if="testResult"
        :type="testResult.ok ? 'success' : 'error'"
        :title="testResult.message"
        :description="testResult.version || testResult.error_kind || ''"
        :closable="false"
        show-icon
        style="margin-bottom: 10px"
      />

      <template #footer>
        <el-button :loading="testing" @click="testConnection">测试连接</el-button>
        <el-button @click="dialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.filter-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  margin-bottom: 12px;
}

.filter-search {
  width: 260px;
}

.filter-select {
  width: 150px;
}

.env-deprecated-tag {
  margin-left: 6px;
}

/* 操作列通栏：按钮一行排开不换行，窄屏随表格横向滚动可达（PRD1.4 2.3） */
.op-col {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-wrap: nowrap;
  white-space: nowrap;
}
</style>
