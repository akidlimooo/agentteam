<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox, type UploadFile } from 'element-plus'
import { settingsApi, type BackupItem, type PlatformSettings, type StorageUsage } from '@/api/settings'
import { authApi, usersApi, type PlatformUser } from '@/api/auth'
import { aiApi } from '@/api/ai'
import { apiErrorMessage } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import { formatDateTime } from '@/utils/time'
import { formatBytes, formatNumber } from '@/utils/format'

const auth = useAuthStore()
const activeTab = ref('collect')
const loading = ref(false)
const storageLoading = ref(false)
const backupLoading = ref(false)
const saving = ref(false)
const testingProvider = ref(false)
const creatingBackup = ref(false)
const restoring = ref(false)
const purging = ref(false)
/** 1.2：正在删除的备份 ID，用于按钮 loading 与防重复提交 */
const deletingBackupId = ref<number | null>(null)

const settings = ref<PlatformSettings>({})
const storage = ref<StorageUsage | null>(null)
const backups = ref<BackupItem[]>([])
const restoreFile = ref<File | null>(null)
const overwrite = ref(false)

const users = ref<PlatformUser[]>([])
const userDialogVisible = ref(false)
const userSaving = ref(false)
const userForm = reactive({
  username: '',
  password: '',
  role: 'viewer' as 'admin' | 'viewer',
})

const passwordForm = reactive({ old_password: '', new_password: '', confirm: '' })

const EDITABLE_KEYS: (keyof PlatformSettings)[] = [
  'sample_interval_s',
  'detail_retention_days',
  'summary_retention_days',
  'log_retention_days',
  'aggregate_bucket_minutes',
  'ai_provider',
  'ai_base_url',
  'ai_api_key',
  'ai_model',
  'ai_local_url',
  'ai_local_model',
  'ai_mask_sql',
  'ai_max_sql_chars',
  'ai_max_input_chars',
  'ai_include_logs',
  'backup_auto_enabled',
  'backup_keep',
  'backup_include_detail',
]

const rowCounts = computed(() => {
  const counts = storage.value?.row_counts ?? {}
  return Object.entries(counts).map(([table, count]) => ({ table, count }))
})

const tableSizes = computed(() => storage.value?.tables ?? [])

// 1.1：磁盘占用分项（数据库表 / 备份目录 / 服务器磁盘）与状态文案
const storageError = ref<string | null>(null)
const backupUsage = computed(() => storage.value?.backup ?? null)
const diskUsage = computed(() => storage.value?.disk ?? null)

type StatusTagType = 'success' | 'warning' | 'danger' | 'info'
const STATUS_TEXT: Record<string, string> = {
  ok: '正常',
  missing: '未配置',
  error: '失败',
  degraded: '估算值',
  unknown: '未获取',
}
const STATUS_TAG: Record<string, StatusTagType> = {
  ok: 'success',
  missing: 'warning',
  error: 'danger',
  degraded: 'warning',
  unknown: 'info',
}

const backupStatus = computed(() => backupUsage.value?.status ?? 'unknown')
const diskStatus = computed(() => diskUsage.value?.status ?? 'unknown')

function statusText(status: string): string {
  return STATUS_TEXT[status] ?? status
}

function statusTag(status: string): StatusTagType {
  return STATUS_TAG[status] ?? 'info'
}

function statusDetail(info: { status: string; error?: string | null } | null): string {
  if (!info) return statusText('unknown')
  return info.error ? `${statusText(info.status)}：${info.error}` : statusText(info.status)
}

const diskSummary = computed(() => {
  const info = diskUsage.value
  if (!info) return '-'
  return `${formatBytes(info.total_bytes)}（已用 ${formatBytes(info.used_bytes)} / 剩余 ${formatBytes(info.free_bytes)}）`
})

// 1.2：会话快照分区占用与按日增估算的可保留天数
const partitionUsage = computed(() => storage.value?.partitions ?? null)

const partitionSummary = computed(() => {
  const info = partitionUsage.value
  if (!info) return '-'
  if (info.status && info.status !== 'ok') return info.error || '获取失败'
  if (!info.partitioned) return '未分区（待迁移）'
  return `${info.items?.length ?? 0} 个分区 / ${formatBytes(info.total_bytes)}`
})

const retainDaysText = computed(() => {
  const days = storage.value?.retain_days_estimate
  if (days === null || days === undefined) return '-'
  return `约 ${days} 天`
})

async function loadSettings() {
  loading.value = true
  try {
    // 只阻塞「配置」主数据，存储占用/备份列表改为后台加载，避免首屏长时间全屏转圈
    const [settingsRes] = await Promise.all([
      settingsApi.all(),
      auth.isAdmin ? loadUsers() : Promise.resolve(),
    ])
    settings.value = settingsRes.data
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    loading.value = false
  }
  void loadStorage()
  void loadBackups()
}

async function loadStorage() {
  storageLoading.value = true
  storageError.value = null
  try {
    const { data } = await settingsApi.storage()
    storage.value = data
  } catch (error) {
    // 1.1：失败态要可区分「没有数据」，页面显示原因并提供重试
    storageError.value = apiErrorMessage(error)
    ElMessage.error(apiErrorMessage(error))
  } finally {
    storageLoading.value = false
  }
}

async function loadBackups() {
  backupLoading.value = true
  try {
    const { data } = await settingsApi.listBackups()
    backups.value = data.items
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    backupLoading.value = false
  }
}

/** 1.2：删除备份（永久删除记录与磁盘文件，二次确认） */
async function deleteBackup(row: BackupItem) {
  try {
    await ElMessageBox.confirm(
      `删除后备份文件与记录将永久移除、不可恢复。确定删除「${row.filename}」？`,
      '删除备份',
      { type: 'warning', confirmButtonText: '永久删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  deletingBackupId.value = row.id
  try {
    const { data } = await settingsApi.deleteBackup(row.id)
    backups.value = backups.value.filter((item) => item.id !== row.id)
    if (data.file_missing) {
      ElMessage.warning('备份记录已删除，磁盘上的备份文件原本就不存在')
    } else {
      ElMessage.success('备份已永久删除')
    }
    await loadBackups()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    deletingBackupId.value = null
  }
}

async function loadUsers() {  try {
    const { data } = await usersApi.list()
    users.value = data
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

function openCreateUser() {
  userForm.username = ''
  userForm.password = ''
  userForm.role = 'viewer'
  userDialogVisible.value = true
}

async function createUser() {
  if (!userForm.username.trim()) {
    ElMessage.warning('请填写用户名')
    return
  }
  if (userForm.password.length < 6) {
    ElMessage.warning('密码至少 6 位')
    return
  }
  userSaving.value = true
  try {
    const { data } = await usersApi.create({
      username: userForm.username.trim(),
      password: userForm.password,
      role: userForm.role,
    })
    users.value = [...users.value, data]
    userDialogVisible.value = false
    ElMessage.success(`已创建账号 ${data.username}`)
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    userSaving.value = false
  }
}

async function toggleUser(row: PlatformUser) {
  try {
    const { data } = await usersApi.update(row.id, { enabled: !row.enabled })
    users.value = users.value.map((item) => (item.id === data.id ? data : item))
    ElMessage.success(`${data.username} 已${data.enabled ? '启用' : '停用'}`)
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

async function resetUserPassword(row: PlatformUser) {
  let value: string
  try {
    const result = await ElMessageBox.prompt(
      `为 ${row.username} 设置新密码（至少 6 位）`,
      '重置密码',
      { inputType: 'password', confirmButtonText: '保存', cancelButtonText: '取消' },
    )
    value = result.value
  } catch {
    return
  }
  if (!value || value.length < 6) {
    ElMessage.warning('密码至少 6 位')
    return
  }
  try {
    await usersApi.update(row.id, { password: value })
    ElMessage.success(`${row.username} 密码已重置`)
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

async function saveSettings() {
  saving.value = true
  try {
    const payload: Partial<PlatformSettings> = {}
    for (const key of EDITABLE_KEYS) {
      if (settings.value[key] !== undefined) {
        payload[key] = settings.value[key]
      }
    }
    const { data } = await settingsApi.update(payload)
    settings.value = data
    ElMessage.success('配置已保存并即时生效')
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    saving.value = false
  }
}

async function testProvider() {
  testingProvider.value = true
  try {
    const { data } = await aiApi.testProvider()
    if (data.ok) {
      ElMessage.success(`${data.message}${data.provider ? `（${data.provider}）` : ''}`)
    } else {
      ElMessage.error(data.message)
    }
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    testingProvider.value = false
  }
}

async function createBackup() {
  creatingBackup.value = true
  try {
    const { data } = await settingsApi.createBackup()
    ElMessage.success(`备份已生成：${data.filename}（${formatBytes(data.size_bytes)}）`)
    await loadBackups()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    creatingBackup.value = false
  }
}

async function downloadBackup(item: BackupItem) {
  try {
    const { data } = await settingsApi.downloadBackup(item.id)
    const url = URL.createObjectURL(data)
    const link = document.createElement('a')
    link.href = url
    link.download = item.filename
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
    URL.revokeObjectURL(url)
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

function onFileChange(file: UploadFile) {
  restoreFile.value = file.raw ?? null
}

async function restore() {
  if (!restoreFile.value) {
    ElMessage.warning('请选择 .tar.gz 备份包')
    return
  }
  try {
    await ElMessageBox.confirm(
      overwrite.value
        ? '覆盖式恢复会清空现有明细数据后导入，确认继续？'
        : '合并式恢复会追加导入数据，确认继续？',
      '恢复备份',
      { type: 'warning', confirmButtonText: '开始恢复', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  restoring.value = true
  try {
    const { data } = await settingsApi.restoreBackup(restoreFile.value, overwrite.value)
    const inserted = Object.entries(data.inserted)
      .map(([table, count]) => `${table}: ${count}`)
      .join('，')
    ElMessage.success(`恢复完成（${inserted || '无新增'}），连通性校验 ${data.verified_ok}/${data.verified.length} 通过`)
    if (data.verified_failed > 0) {
      const failed = data.verified.filter((item) => !item.ok).map((item) => item.name)
      ElMessage.warning(`以下实例连通性校验失败：${failed.join('、')}`)
    }
    await loadSettings()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    restoring.value = false
  }
}

async function purge() {
  try {
    await ElMessageBox.confirm('将按当前明细保留期立即清理过期数据，确认继续？', '清理数据', {
      type: 'warning',
      confirmButtonText: '立即清理',
      cancelButtonText: '取消',
    })
  } catch {
    return
  }
  purging.value = true
  try {
    const { data } = await settingsApi.purge()
    const summary = Object.entries(data)
      .map(([table, count]) => `${table}: ${count}`)
      .join('，')
    ElMessage.success(`清理完成（${summary || '无过期数据'}）`)
    const { data: usage } = await settingsApi.storage()
    storage.value = usage
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    purging.value = false
  }
}

async function changePassword() {
  if (!passwordForm.old_password || !passwordForm.new_password) {
    ElMessage.warning('请填写原密码与新密码')
    return
  }
  if (passwordForm.new_password.length < 6) {
    ElMessage.warning('新密码至少 6 位')
    return
  }
  if (passwordForm.new_password !== passwordForm.confirm) {
    ElMessage.warning('两次输入的新密码不一致')
    return
  }
  try {
    await authApi.changePassword({
      old_password: passwordForm.old_password,
      new_password: passwordForm.new_password,
    })
    ElMessage.success('密码已修改')
    passwordForm.old_password = ''
    passwordForm.new_password = ''
    passwordForm.confirm = ''
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

onMounted(loadSettings)
</script>

<template>
  <div class="page" v-loading="loading">
    <div class="page-header">
      <h2 class="page-title">系统设置</h2>
      <span class="page-subtitle">配置保存后即时生效（采集间隔热更新）</span>
      <div class="page-actions">
        <el-button @click="loadSettings">刷新</el-button>
      </div>
    </div>

    <el-tabs v-model="activeTab">
      <el-tab-pane label="采集与保留" name="collect">
        <section class="panel form-panel">
          <el-form label-width="180px" size="default">
            <el-form-item label="采集间隔（秒）">
              <el-input-number v-model="settings.sample_interval_s" :min="5" :max="300" />
              <span class="form-tip">5~300 秒，保存后调度器立即按新间隔采集</span>
            </el-form-item>
            <el-form-item label="明细保留（天）">
              <el-input-number v-model="settings.detail_retention_days" :min="1" :max="7" />
              <span class="form-tip">会话/等待/指标明细最多保留 7 天</span>
            </el-form-item>
            <el-form-item label="汇总保留（天）">
              <el-input-number v-model="settings.summary_retention_days" :min="1" :max="7" />
              <span class="form-tip">周期汇总数据最多保留 7 天</span>
            </el-form-item>
            <el-form-item label="日志保留（天）">
              <el-input-number v-model="settings.log_retention_days" :min="1" :max="30" />
              <span class="form-tip">日志明细默认 7 天，可配 1~30 天；过期日分区整段删除</span>
            </el-form-item>
            <el-form-item label="汇总粒度（分钟）">
              <el-input-number v-model="settings.aggregate_bucket_minutes" :min="5" :max="60" />
            </el-form-item>
            <el-form-item>
              <el-button v-if="auth.isAdmin" type="primary" :loading="saving" @click="saveSettings">
                保存配置
              </el-button>
              <span v-else class="form-tip">只读用户可查看配置，不能修改</span>
            </el-form-item>
          </el-form>
        </section>
      </el-tab-pane>

      <el-tab-pane label="AI 配置" name="ai">
        <section class="panel form-panel">
          <el-form label-width="180px" size="default">
            <el-form-item label="模型提供方">
              <el-select v-model="settings.ai_provider" style="width: 220px">
                <el-option label="关闭" value="none" />
                <el-option label="云端（OpenAI 兼容）" value="cloud" />
                <el-option label="本地（Ollama）" value="local" />
              </el-select>
            </el-form-item>
            <template v-if="settings.ai_provider === 'cloud'">
              <el-form-item label="Base URL">
                <el-input v-model="settings.ai_base_url" placeholder="https://api.openai.com/v1" style="width: 380px" />
              </el-form-item>
              <el-form-item label="API Key">
                <el-input
                  v-model="settings.ai_api_key"
                  type="password"
                  show-password
                  placeholder="sk-..."
                  style="width: 380px"
                />
                <span class="form-tip">保存后脱敏显示为 ******</span>
              </el-form-item>
              <el-form-item label="模型名称">
                <el-input v-model="settings.ai_model" placeholder="gpt-4o-mini" style="width: 380px" />
              </el-form-item>
            </template>
            <template v-if="settings.ai_provider === 'local'">
              <el-form-item label="Ollama 地址">
                <el-input v-model="settings.ai_local_url" placeholder="http://127.0.0.1:11434" style="width: 380px" />
              </el-form-item>
              <el-form-item label="本地模型">
                <el-input v-model="settings.ai_local_model" placeholder="qwen2.5:7b" style="width: 380px" />
              </el-form-item>
            </template>
            <el-form-item label="SQL 脱敏">
              <el-switch v-model="settings.ai_mask_sql" />
              <span class="form-tip">出站前把字面量替换为占位符</span>
            </el-form-item>
            <el-form-item label="单条 SQL 最大字符">
              <el-input-number v-model="settings.ai_max_sql_chars" :min="100" :max="20000" />
            </el-form-item>
            <el-form-item label="诊断输入最大字符">
              <el-input-number v-model="settings.ai_max_input_chars" :min="1000" :max="400000" />
            </el-form-item>
            <el-form-item label="诊断关联日志">
              <el-switch v-model="settings.ai_include_logs" data-test="ai-include-logs" />
              <span class="form-tip">
                开启后，诊断弹窗可勾选「本次关联日志」；日志实时拉取、脱敏抽样（最多 500 行），不落库
              </span>
            </el-form-item>
            <el-form-item>
              <el-button v-if="auth.isAdmin" type="primary" :loading="saving" @click="saveSettings">
                保存配置
              </el-button>
              <el-button v-if="auth.isAdmin" :loading="testingProvider" @click="testProvider">
                测试模型连通性
              </el-button>
            </el-form-item>
          </el-form>
        </section>
      </el-tab-pane>

      <el-tab-pane label="备份与存储" name="backup">
        <section class="panel form-panel">
          <div class="panel-title">备份配置</div>
          <el-form label-width="180px" size="default">
            <el-form-item label="自动备份">
              <el-switch v-model="settings.backup_auto_enabled" />
            </el-form-item>
            <el-form-item label="保留备份份数">
              <el-input-number v-model="settings.backup_keep" :min="1" :max="60" />
            </el-form-item>
            <el-form-item label="包含会话明细">
              <el-switch v-model="settings.backup_include_detail" />
              <span class="form-tip">勾选后备份包更大，包含会话/等待明细</span>
            </el-form-item>
            <el-form-item>
              <el-button v-if="auth.isAdmin" type="primary" :loading="saving" @click="saveSettings">
                保存配置
              </el-button>
              <el-button v-if="auth.isAdmin" type="success" :loading="creatingBackup" @click="createBackup">
                立即备份
              </el-button>
            </el-form-item>
          </el-form>
        </section>

        <section v-if="auth.isAdmin" class="panel form-panel" style="margin-top: 16px">
          <div class="panel-title">恢复备份</div>
          <div class="restore-row">
            <el-upload :auto-upload="false" :limit="1" accept=".tar.gz" :on-change="onFileChange">
              <el-button>选择 .tar.gz 备份包</el-button>
            </el-upload>
            <el-checkbox v-model="overwrite">覆盖式恢复（清空现有明细）</el-checkbox>
            <el-button type="warning" :loading="restoring" @click="restore">开始恢复</el-button>
          </div>
        </section>

        <section class="panel" style="margin-top: 16px" v-loading="backupLoading">
          <div class="panel-title">备份列表</div>
          <el-table :data="backups" size="small">
            <el-table-column prop="id" label="#" width="70" />
            <el-table-column prop="filename" label="文件名" min-width="240" show-overflow-tooltip />
            <el-table-column label="大小" width="110">
              <template #default="{ row }">{{ formatBytes(row.size_bytes) }}</template>
            </el-table-column>
            <el-table-column label="包含明细" width="100">
              <template #default="{ row }">{{ row.includes_detail ? '是' : '否' }}</template>
            </el-table-column>
            <el-table-column prop="kind" label="类型" width="90" />
            <el-table-column label="创建时间" width="180">
              <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="操作" width="160">
              <template #default="{ row }">
                <el-button size="small" text type="primary" @click="downloadBackup(row)">下载</el-button>
                <el-button
                  v-if="auth.isAdmin"
                  size="small"
                  text
                  type="danger"
                  data-test="backup-delete"
                  :loading="deletingBackupId === row.id"
                  @click="deleteBackup(row)"
                >
                  删除
                </el-button>
              </template>
            </el-table-column>
          </el-table>
          <div v-if="backups.length === 0" class="empty-tip">暂无备份</div>
        </section>

        <div class="grid-2" style="margin-top: 16px">
          <section class="panel" v-loading="storageLoading">
            <div class="panel-title">
              <span>磁盘占用</span>
              <span class="panel-actions">
                <el-tag v-if="storageError" type="danger" size="small">加载失败</el-tag>
                <el-button v-if="storageError" size="small" @click="loadStorage">重试</el-button>
                <el-button v-if="auth.isAdmin" size="small" :loading="purging" @click="purge">
                  立即清理过期明细
                </el-button>
              </span>
            </div>
            <div v-if="storageError" class="empty-tip">磁盘占用加载失败：{{ storageError }}</div>
            <template v-else>
              <div class="storage-summary">
                <div class="storage-item">
                  <span class="storage-label">数据库表占用</span>
                  <span class="storage-value">{{ formatBytes(storage?.database_size_bytes) }}</span>
                </div>
                <div class="storage-item">
                  <span class="storage-label">备份目录占用</span>
                  <span class="storage-value">{{ formatBytes(storage?.backup?.size_bytes) }}</span>
                  <el-tag size="small" :type="statusTag(backupStatus)">
                    {{ statusDetail(backupUsage) }}
                  </el-tag>
                </div>
                <div class="storage-item">
                  <span class="storage-label">服务器磁盘</span>
                  <span class="storage-value">{{ diskSummary }}</span>
                  <el-tag size="small" :type="statusTag(diskStatus)">
                    {{ statusDetail(diskUsage) }}
                  </el-tag>
                </div>
                <div class="storage-item">
                  <span class="storage-label">快照分区占用</span>
                  <span class="storage-value">{{ partitionSummary }}</span>
                </div>
                <div class="storage-item">
                  <span class="storage-label">按日增可保留</span>
                  <span class="storage-value">{{ retainDaysText }}</span>
                </div>
              </div>
              <el-table :data="tableSizes" size="small" empty-text="暂无表数据">
                <el-table-column prop="table" label="表" />
                <el-table-column label="占用" width="120">
                  <template #default="{ row }">{{ formatBytes(row.size_bytes) }}</template>
                </el-table-column>
              </el-table>
            </template>
          </section>
          <section class="panel" v-loading="storageLoading">
            <div class="panel-title">数据行数</div>
            <el-table :data="rowCounts" size="small" empty-text="暂无行数数据">
              <el-table-column prop="table" label="表" />
              <el-table-column label="行数" width="140">
                <template #default="{ row }">{{ formatNumber(row.count, 0) }}</template>
              </el-table-column>
            </el-table>
          </section>
        </div>
      </el-tab-pane>

      <el-tab-pane v-if="auth.isAdmin" label="账户管理" name="users">
        <section class="panel">
          <div class="panel-title">
            <span>平台账号（管理员 + 只读用户）</span>
            <el-button type="primary" size="small" @click="openCreateUser">新建账号</el-button>
          </div>
          <el-table :data="users" size="small">
            <el-table-column prop="id" label="#" width="70" />
            <el-table-column prop="username" label="用户名" min-width="160" />
            <el-table-column label="角色" width="120">
              <template #default="{ row }">
                <el-tag :type="row.role === 'admin' ? 'warning' : 'info'" size="small">
                  {{ row.role === 'admin' ? '管理员' : '只读' }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="100">
              <template #default="{ row }">
                <el-tag :type="row.enabled ? 'success' : 'danger'" size="small">
                  {{ row.enabled ? '启用' : '停用' }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="创建时间" width="180">
              <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="操作" width="200">
              <template #default="{ row }">
                <el-button size="small" text type="primary" @click="resetUserPassword(row)">
                  重置密码
                </el-button>
                <el-button size="small" text type="danger" @click="toggleUser(row)">
                  {{ row.enabled ? '停用' : '启用' }}
                </el-button>
              </template>
            </el-table-column>
          </el-table>
          <div v-if="users.length === 0" class="empty-tip">暂无账号数据</div>
        </section>

        <el-dialog v-model="userDialogVisible" title="新建账号" width="420px">
          <el-form label-width="90px">
            <el-form-item label="用户名">
              <el-input v-model="userForm.username" maxlength="64" />
            </el-form-item>
            <el-form-item label="初始密码">
              <el-input v-model="userForm.password" type="password" show-password />
            </el-form-item>
            <el-form-item label="角色">
              <el-select v-model="userForm.role" style="width: 100%">
                <el-option label="只读用户（可查看全部监控，不能修改）" value="viewer" />
                <el-option label="管理员（可管理实例与设置）" value="admin" />
              </el-select>
            </el-form-item>
          </el-form>
          <template #footer>
            <el-button @click="userDialogVisible = false">取消</el-button>
            <el-button type="primary" :loading="userSaving" @click="createUser">创建</el-button>
          </template>
        </el-dialog>
      </el-tab-pane>

      <el-tab-pane label="账户安全" name="account">
        <section class="panel form-panel">
          <el-form label-width="140px" size="default">
            <el-form-item label="原密码">
              <el-input v-model="passwordForm.old_password" type="password" show-password style="width: 280px" />
            </el-form-item>
            <el-form-item label="新密码">
              <el-input v-model="passwordForm.new_password" type="password" show-password style="width: 280px" />
            </el-form-item>
            <el-form-item label="确认新密码">
              <el-input v-model="passwordForm.confirm" type="password" show-password style="width: 280px" />
            </el-form-item>
            <el-form-item>
              <el-button type="primary" @click="changePassword">修改密码</el-button>
            </el-form-item>
          </el-form>
        </section>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<style scoped>
.form-panel {
  max-width: 900px;
}

.form-tip {
  margin-left: 10px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.restore-row {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
}

.panel-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.storage-summary {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 12px;
}

.storage-item {
  display: flex;
  align-items: center;
  gap: 8px;
}

.storage-label {
  width: 110px;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}

.storage-value {
  font-weight: 600;
}
</style>
