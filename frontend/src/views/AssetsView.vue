<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import {
  TYPE_FORMS,
  TYPE_LABELS,
  assetsApi,
  formLabel,
  formRoles,
  roleLabel as typeRoleLabel,
  type AssetCustomInstance,
  type AssetForm,
  type AssetGroup,
  type AssetMember,
  type AssetMemberInstance,
  type AssetRole,
  type DBType,
  type Host,
  type UnmanagedInstance,
} from '@/api/assets'
import { apiErrorMessage } from '@/api/client'
import { useAuthStore } from '@/stores/auth'
import AssetGroupCard from '@/components/AssetGroupCard.vue'
import draggable from 'vuedraggable'

const auth = useAuthStore()
const isAdmin = computed(() => auth.isAdmin)

// 子页面固定数据库类型（由类型子路由以 props 传入，缺省 Oracle）
const props = withDefaults(defineProps<{ dbType?: DBType }>(), { dbType: 'oracle' })

const loading = ref(false)
/** 资产组展开状态：未记录的默认展开；浏览器刷新后自然重置 */
const expandedMap = reactive<Record<number, boolean>>({})
/** 最近一次全局操作的状态；新出现的资产组按此状态展示 */
const globalExpanded = ref(true)
const groups = ref<AssetGroup[]>([])
const hosts = ref<Host[]>([])
const unmanaged = ref<UnmanagedInstance[]>([])

/** 当前子页的数据库类型 */
const pageType = computed<DBType>(() => props.dbType)
const pageTypeLabel = computed(() => TYPE_LABELS[pageType.value] || pageType.value)
/** 本子页的资产组（其它类型不渲染） */
const pageGroups = computed(() => groups.value.filter((item) => item.db_type === pageType.value))
/** 本子页类型的未纳管实例 */
const pageUnmanaged = computed(() =>
  unmanaged.value.filter((item) => item.db_type === pageType.value),
)

function isExpanded(id: number): boolean {
  return expandedMap[id] ?? globalExpanded.value
}
function setExpanded(id: number, value: boolean): void {
  expandedMap[id] = value
}
function expandAll(): void {
  globalExpanded.value = true
  for (const group of pageGroups.value) expandedMap[group.id] = true
}
function collapseAll(): void {
  globalExpanded.value = false
  for (const group of pageGroups.value) expandedMap[group.id] = false
}
/** 按数据库架构分区块展示：每个形态一个区块，标题含套数 */
const formSections = computed(() =>
  (TYPE_FORMS[pageType.value] || []).map((form) => ({
    form,
    label: formLabel(pageType.value, form),
    groups: pageGroups.value.filter((item) => item.form === form),
  })),
)

/** v2.1：仅管理员且数据加载完成后允许拖拽排序（各类型子页、各形态分区独立） */
const canDragGroups = computed(() => isAdmin.value && !loading.value)

/** 拖拽开始时记录的分区 id 顺序，结束时按 oldIndex/newIndex 计算最终顺序 */
let dragStartIds: number[] = []

interface DragEndEvent {
  oldIndex?: number
  newIndex?: number
}

function onGroupDragStart(section: { groups: AssetGroup[] }) {
  dragStartIds = section.groups.map((group) => group.id)
}

async function onGroupDragEnd(
  section: { form: AssetForm; groups: AssetGroup[] },
  event: DragEndEvent,
) {
  const ids = [...dragStartIds]
  dragStartIds = []
  const oldIndex = event.oldIndex ?? -1
  const newIndex = event.newIndex ?? -1
  if (!canDragGroups.value || oldIndex < 0 || newIndex < 0 || oldIndex === newIndex) return
  if (oldIndex >= ids.length) return

  const [moved] = ids.splice(oldIndex, 1)
  ids.splice(Math.min(newIndex, ids.length), 0, moved)
  try {
    await assetsApi.reorderGroups(pageType.value, section.form, ids)
    // 以服务端持久化结果为准刷新页面顺序
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
    // 保存失败：回滚为调整前的顺序（重新拉取服务端数据）
    await load()
  }
}

/**
 * 本类型置顶汇总（PRD1.3 2.4）：主机数/CPU/内存/License 按本类型涉及主机去重，
 * 同类型多组共用主机只计一次；纯前端基于已加载数据计算，不走 summary 接口。
 */
const pageSummary = computed(() => {
  const hostIds = new Set<number>()
  let cpu = 0
  let memory = 0
  let license = 0
  for (const group of pageGroups.value) {
    for (const member of group.members) {
      if (hostIds.has(member.host_id)) continue
      hostIds.add(member.host_id)
      cpu += member.cpu_cores
      memory += member.memory_gb
      license += member.license_count
    }
  }
  return {
    groups: pageGroups.value.length,
    hosts: hostIds.size,
    cpu,
    memory,
    license,
    unmanaged: pageUnmanaged.value.length,
  }
})

const groupDialog = reactive({
  visible: false,
  editingId: null as number | null,
  name: '',
  dbType: 'oracle' as DBType,
  form: 'cluster' as AssetForm,
  remark: '',
})

const memberDialog = reactive({
  visible: false,
  group: null as AssetGroup | null,
  mode: 'existing' as 'existing' | 'new',
  hostId: null as number | null,
  role: 'rac_node' as AssetRole,
  name: '',
  ip: '',
  cpuCores: 0,
  memoryGb: 0,
  licenseCount: 0,
})

const roleDialog = reactive({
  visible: false,
  group: null as AssetGroup | null,
  member: null as AssetMember | null,
  role: 'rac_node' as AssetRole,
})

const instanceDialog = reactive({
  visible: false,
  groupId: null as number | null,
  hostId: null as number | null,
  instanceId: null as number | null,
  // v2.1：添加实例支持「从未纳管实例选择」与「手动录入」两种方式
  mode: 'existing' as 'existing' | 'manual',
  customName: '',
  customHost: '',
  customPort: 1521,
  customDatabase: '',
})

/** 自定义录入实例的编辑弹窗（v2.1） */
const customDialog = reactive({
  visible: false,
  groupId: null as number | null,
  customId: null as number | null,
  name: '',
  host: '',
  port: 1521,
  databaseName: '',
})

const customGroup = computed(
  () => groups.value.find((item) => item.id === customDialog.groupId) ?? null,
)

/** 各数据库类型的默认端口（手动录入时的初始值） */
const DEFAULT_PORTS: Record<DBType, number> = {
  oracle: 1521,
  mysql: 3306,
  postgresql: 5432,
  sqlserver: 1433,
}

/** 编辑实例面板按 id 重新解析组与成员，数据刷新后仍能保持弹窗内容 */
const editGroup = computed(
  () => groups.value.find((item) => item.id === instanceDialog.groupId) ?? null,
)
const editMember = computed(
  () => editGroup.value?.members.find((item) => item.host_id === instanceDialog.hostId) ?? null,
)

const hostDialog = reactive({
  visible: false,
  hostId: null as number | null,
  name: '',
  ip: '',
  cpuCores: 0,
  memoryGb: 0,
  licenseCount: 0,
  remark: '',
})

/** 添加成员时可选的主机：排除已在该组中的主机（主机全局登记，可被多个组共用） */
const availableHosts = computed(() => {
  const used = new Set(memberDialog.group?.members.map((item) => item.host_id) ?? [])
  return hosts.value.filter((item) => !used.has(item.id))
})

const selectedHost = computed(
  () => hosts.value.find((item) => item.id === memberDialog.hostId) ?? null,
)

const memberRoleOptions = computed<AssetRole[]>(() =>
  formRoles(memberDialog.group?.db_type, memberDialog.group?.form || 'cluster'),
)

/** 新增成员时的默认角色：随组类型与形态给出该组合首个合法角色 */
function defaultRole(dbType: string | undefined, form: AssetForm): AssetRole {
  return formRoles(dbType, form)[0] ?? 'standalone'
}

const roleEditOptions = computed<AssetRole[]>(() =>
  formRoles(roleDialog.group?.db_type, roleDialog.group?.form || 'cluster'),
)

const unmanagedSummary = computed(() => {
  const names = pageUnmanaged.value.slice(0, 5).map((item) => item.name).join('、')
  return pageUnmanaged.value.length > 5
    ? `${names} 等 ${pageUnmanaged.value.length} 个`
    : names
})

const groupFormTitle = computed(() => (groupDialog.editingId ? '编辑资产组' : '新建资产组'))

/** 架构选项随数据库类型过滤（SQL Server 只有 Always On / 单机） */
const groupFormOptions = computed<AssetForm[]>(() => TYPE_FORMS[groupDialog.dbType] || [])

/** 编辑态下组内已有挂载实例（后端禁止改类型，用于显示提示文案） */
const groupTypeLockedByInstances = computed(() => {
  if (!groupDialog.editingId) return false
  const current = groups.value.find((item) => item.id === groupDialog.editingId)
  return Boolean(current?.members.some((member) => member.instances.length > 0))
})

/** 挂载候选：只列与资产组同类型的未纳管生产实例 */
const mountCandidates = computed(() => {
  const dbType = editGroup.value?.db_type
  if (!dbType) return unmanaged.value
  return unmanaged.value.filter((item) => item.db_type === dbType)
})

async function load() {
  loading.value = true
  try {
    const [groupRes, hostRes, unmanagedRes] = await Promise.all([
      assetsApi.listGroups(),
      assetsApi.listHosts(),
      assetsApi.listUnmanagedInstances(),
    ])
    groups.value = groupRes.data
    hosts.value = hostRes.data
    unmanaged.value = unmanagedRes.data
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  } finally {
    loading.value = false
  }
}

// ===== 资产组 =====

function openCreateGroup() {
  groupDialog.editingId = null
  groupDialog.name = ''
  groupDialog.dbType = pageType.value
  groupDialog.form = (TYPE_FORMS[pageType.value] || ['cluster'])[0]
  groupDialog.remark = ''
  groupDialog.visible = true
}

function openEditGroup(group: AssetGroup) {
  groupDialog.editingId = group.id
  groupDialog.name = group.name
  groupDialog.dbType = (group.db_type || 'oracle') as DBType
  groupDialog.form = group.form
  groupDialog.remark = group.remark
  groupDialog.visible = true
}

async function submitGroup() {
  if (!groupDialog.name.trim()) {
    ElMessage.warning('请填写资产组名称')
    return
  }
  try {
    const payload = {
      name: groupDialog.name.trim(),
      db_type: groupDialog.dbType,
      form: groupDialog.form,
      remark: groupDialog.remark,
    }
    if (groupDialog.editingId) {
      await assetsApi.updateGroup(groupDialog.editingId, payload)
      ElMessage.success('资产组已更新')
    } else {
      await assetsApi.createGroup(payload)
      ElMessage.success('资产组已创建')
    }
    groupDialog.visible = false
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

async function removeGroup(group: AssetGroup) {
  try {
    await ElMessageBox.confirm(
      `删除资产组「${group.name}」后，主机成员与实例挂载关系解除，主机与数据库实例本身不会被删除。`,
      '删除资产组',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await assetsApi.removeGroup(group.id)
    ElMessage.success('资产组已删除')
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

// ===== 成员（主机） =====

/** 添加成员；presetRole 用于「添加从库」入口预置备库角色 */
function openAddMember(group: AssetGroup, presetRole?: AssetRole) {
  memberDialog.group = group
  memberDialog.mode = availableHosts.value.length ? 'existing' : 'new'
  memberDialog.hostId = availableHosts.value[0]?.id ?? null
  const allowed = formRoles(group.db_type, group.form)
  memberDialog.role =
    presetRole && allowed.includes(presetRole) ? presetRole : defaultRole(group.db_type, group.form)
  memberDialog.name = ''
  memberDialog.ip = ''
  memberDialog.cpuCores = 0
  memberDialog.memoryGb = 0
  memberDialog.licenseCount = 0
  memberDialog.visible = true
}

async function submitMember() {
  const group = memberDialog.group
  if (!group) return
  if (memberDialog.mode === 'existing' && !memberDialog.hostId) {
    ElMessage.warning('请选择要加入的主机')
    return
  }
  if (memberDialog.mode === 'new' && (!memberDialog.name.trim() || !memberDialog.ip.trim())) {
    ElMessage.warning('请填写主机名与 IP')
    return
  }
  try {
    let hostId = memberDialog.hostId
    if (memberDialog.mode === 'new') {
      const created = await assetsApi.createHost({
        name: memberDialog.name.trim(),
        ip: memberDialog.ip.trim(),
        cpu_cores: memberDialog.cpuCores,
        memory_gb: memberDialog.memoryGb,
        license_count: memberDialog.licenseCount,
      })
      hostId = created.data.id
    }
    if (!hostId) return
    await assetsApi.addMember(group.id, hostId, memberDialog.role)
    ElMessage.success('主机成员已添加')
    memberDialog.visible = false
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

function openRoleDialog(group: AssetGroup, member: AssetMember) {
  roleDialog.group = group
  roleDialog.member = member
  roleDialog.role = member.role as AssetRole
  roleDialog.visible = true
}

async function submitRole() {
  if (!roleDialog.group || !roleDialog.member) return
  try {
    await assetsApi.updateMemberRole(
      roleDialog.group.id,
      roleDialog.member.host_id,
      roleDialog.role,
    )
    ElMessage.success('成员角色已更新')
    roleDialog.visible = false
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

async function removeMember(group: AssetGroup, member: AssetMember) {
  const mounted = member.instances.length
  try {
    await ElMessageBox.confirm(
      `从「${group.name}」移除主机「${member.host_name}」？` +
        (mounted ? `该主机下 ${mounted} 个实例将解除挂载（实例保留）。` : ''),
      '移除主机成员',
      { type: 'warning', confirmButtonText: '移除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await assetsApi.removeMember(group.id, member.host_id)
    ElMessage.success('主机成员已移除')
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

// ===== 实例挂载（编辑实例面板：添加 + 移除） =====

/** 打开「编辑实例」面板：同时承载添加与移出，无候选实例时也打开以便移出已有实例 */
function openInstanceDialog(group: AssetGroup, member: AssetMember) {
  instanceDialog.groupId = group.id
  instanceDialog.hostId = member.host_id
  instanceDialog.instanceId = null
  instanceDialog.mode = 'existing'
  instanceDialog.customName = ''
  instanceDialog.customHost = ''
  instanceDialog.customPort = DEFAULT_PORTS[group.db_type] ?? 1521
  instanceDialog.customDatabase = ''
  instanceDialog.visible = true
}

async function submitMountInstance() {
  const group = editGroup.value
  const member = editMember.value
  if (!group || !member || !instanceDialog.instanceId) {
    ElMessage.warning('请选择要挂载的实例')
    return
  }
  try {
    await assetsApi.mountInstance(group.id, member.host_id, instanceDialog.instanceId)
    ElMessage.success('实例已挂载到主机')
    instanceDialog.instanceId = null
    // 保持面板打开，便于继续添加或移出；数据刷新后按 id 重新解析成员
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

async function unmountInDialog(instance: AssetMemberInstance) {
  const group = editGroup.value
  const member = editMember.value
  if (!group || !member) return
  try {
    await ElMessageBox.confirm(
      `将实例「${instance.instance_name}」从主机「${member.host_name}」移出？实例本身不会被删除。`,
      '移出实例',
      { type: 'warning', confirmButtonText: '移出', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await assetsApi.unmountInstance(group.id, member.host_id, instance.instance_id)
    ElMessage.success('实例已移出')
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

// ===== 自定义录入实例（v2.1：纯文本记录） =====

/** 在「编辑实例」面板内手动录入一条自定义实例记录 */
async function submitCustomInstance() {
  const group = editGroup.value
  if (!group) return
  if (!instanceDialog.customName.trim() || !instanceDialog.customHost.trim()) {
    ElMessage.warning('请填写实例名称与主机')
    return
  }
  try {
    await assetsApi.createCustomInstance(group.id, {
      name: instanceDialog.customName.trim(),
      db_type: group.db_type,
      host: instanceDialog.customHost.trim(),
      port: instanceDialog.customPort,
      database_name: instanceDialog.customDatabase.trim() || null,
    })
    ElMessage.success('自定义实例已添加')
    instanceDialog.customName = ''
    instanceDialog.customHost = ''
    instanceDialog.customDatabase = ''
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

function openCustomEditor(group: AssetGroup, custom: AssetCustomInstance) {
  customDialog.groupId = group.id
  customDialog.customId = custom.id
  customDialog.name = custom.name
  customDialog.host = custom.host
  customDialog.port = custom.port
  customDialog.databaseName = custom.database_name || ''
  customDialog.visible = true
}

async function submitCustomEditor() {
  const group = customGroup.value
  if (!group || !customDialog.customId) return
  if (!customDialog.name.trim() || !customDialog.host.trim()) {
    ElMessage.warning('请填写实例名称与主机')
    return
  }
  try {
    await assetsApi.updateCustomInstance(group.id, customDialog.customId, {
      name: customDialog.name.trim(),
      host: customDialog.host.trim(),
      port: customDialog.port,
      database_name: customDialog.databaseName.trim() || null,
    })
    ElMessage.success('自定义实例已更新')
    customDialog.visible = false
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

async function removeCustom(group: AssetGroup, custom: AssetCustomInstance) {
  try {
    await ElMessageBox.confirm(
      `移除自定义实例「${custom.name}」？仅删除该文本记录，不影响实例管理。`,
      '移除自定义实例',
      { type: 'warning', confirmButtonText: '移除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await assetsApi.removeCustomInstance(group.id, custom.id)
    ElMessage.success('自定义实例已移除')
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

// ===== 主机资源 =====

function openHostDialog(member: AssetMember) {
  hostDialog.hostId = member.host_id
  hostDialog.name = member.host_name
  hostDialog.ip = member.host_ip
  hostDialog.cpuCores = member.cpu_cores
  hostDialog.memoryGb = member.memory_gb
  hostDialog.licenseCount = member.license_count
  hostDialog.remark = ''
  hostDialog.visible = true
}

async function submitHost() {
  if (!hostDialog.hostId) return
  if (!hostDialog.name.trim() || !hostDialog.ip.trim()) {
    ElMessage.warning('请填写主机名与 IP')
    return
  }
  try {
    await assetsApi.updateHost(hostDialog.hostId, {
      name: hostDialog.name.trim(),
      ip: hostDialog.ip.trim(),
      cpu_cores: hostDialog.cpuCores,
      memory_gb: hostDialog.memoryGb,
      license_count: hostDialog.licenseCount,
    })
    ElMessage.success('主机资源已更新，所有引用该主机的资产组同步生效')
    hostDialog.visible = false
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

async function removeHost() {
  if (!hostDialog.hostId) return
  try {
    await ElMessageBox.confirm(
      '删除主机后，它在所有资产组中的成员关系与实例挂载都会解除，数据库实例本身不会被删除。',
      '删除主机',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  try {
    await assetsApi.removeHost(hostDialog.hostId)
    ElMessage.success('主机已删除')
    hostDialog.visible = false
    await load()
  } catch (error) {
    ElMessage.error(apiErrorMessage(error))
  }
}

onMounted(load)
</script>

<template>
  <div class="page" v-loading="loading">
    <div class="page-head">
      <div>
        <div class="page-title">{{ pageTypeLabel }} 资产</div>
        <div class="page-sub">
          资产组以主机为成员：CPU / 内存 / license 登记在主机上，数据库实例挂在主机下；组绑定数据库类型与架构，仅生产环境同类型实例纳入
        </div>
      </div>
      <div class="page-actions">
        <el-button data-test="expand-all" @click="expandAll">全部展开</el-button>
        <el-button data-test="collapse-all" @click="collapseAll">全部收起</el-button>
        <el-button v-if="isAdmin" type="primary" @click="openCreateGroup">新建资产组</el-button>
      </div>
    </div>

    <div class="summary-bar" data-test="page-summary">
      <div class="summary-item">
        <span class="summary-value" data-test="summary-groups">{{ pageSummary.groups }}</span>
        <span class="summary-label">资产组</span>
      </div>
      <div class="summary-item">
        <span class="summary-value" data-test="summary-hosts">{{ pageSummary.hosts }}</span>
        <span class="summary-label">主机（台）</span>
      </div>
      <div class="summary-item">
        <span class="summary-value" data-test="summary-cpu">{{ pageSummary.cpu }}</span>
        <span class="summary-label">CPU（核）</span>
      </div>
      <div class="summary-item">
        <span class="summary-value" data-test="summary-memory">{{ pageSummary.memory }}</span>
        <span class="summary-label">内存（GB）</span>
      </div>
      <div class="summary-item">
        <span class="summary-value" data-test="summary-license">{{ pageSummary.license }}</span>
        <span class="summary-label">License</span>
      </div>
      <div class="summary-item">
        <span class="summary-value" data-test="summary-unmanaged">{{ pageSummary.unmanaged }}</span>
        <span class="summary-label">未纳管实例</span>
      </div>
      <div class="summary-forms" data-test="summary-forms">
        <span v-for="section in formSections" :key="section.form" class="summary-form">
          {{ section.label }} {{ section.groups.length }} 套
        </span>
      </div>
    </div>

    <el-alert
      v-if="pageUnmanaged.length"
      type="warning"
      :closable="false"
      show-icon
      data-test="unmanaged-banner"
    >
      <template #title>
        本类型有 {{ pageUnmanaged.length }} 个生产实例尚未纳入资产：{{ unmanagedSummary }}（在主机成员下「编辑实例」即可挂载）
      </template>
    </el-alert>

    <div v-if="pageGroups.length" class="form-sections">
      <section
        v-for="section in formSections"
        :key="section.form"
        class="form-section"
        :data-form="section.form"
        data-test="form-section"
      >
        <div class="section-head">
          <span class="section-title">{{ section.label }}</span>
          <span class="section-count" data-test="section-count">{{ section.groups.length }} 套</span>
          <span v-if="canDragGroups && section.groups.length > 1" class="section-drag-hint">
            长按拖动可调整顺序
          </span>
          <span v-else-if="!isAdmin && section.groups.length > 1" class="section-drag-hint">
            仅管理员可调整顺序
          </span>
        </div>
        <draggable
          v-if="section.groups.length"
          :list="section.groups"
          item-key="id"
          class="section-body"
          data-test="group-draggable"
          :data-form="section.form"
          :animation="150"
          :delay="300"
          :disabled="!canDragGroups"
          :title="canDragGroups ? '长按拖动调整资产组顺序' : '仅管理员可调整顺序'"
          @start="onGroupDragStart(section)"
          @end="onGroupDragEnd(section, $event)"
        >
          <template #item="{ element: group }">
            <AssetGroupCard
              :group="group"
              :is-admin="isAdmin"
              :expanded="isExpanded(group.id)"
              @update:expanded="(value: boolean) => setExpanded(group.id, value)"
              @edit="openEditGroup(group)"
              @remove="removeGroup(group)"
              @add-member="openAddMember(group)"
              @add-standby="openAddMember(group, 'standby')"
              @edit-member-role="(member: AssetMember) => openRoleDialog(group, member)"
              @edit-host="openHostDialog"
              @remove-member="(member: AssetMember) => removeMember(group, member)"
              @edit-instance="(member: AssetMember) => openInstanceDialog(group, member)"
              @edit-custom="(custom: AssetCustomInstance) => openCustomEditor(group, custom)"
              @remove-custom="(custom: AssetCustomInstance) => removeCustom(group, custom)"
            />
          </template>
        </draggable>
        <div v-else class="section-empty">本区块还没有{{ section.label }}资产组</div>
      </section>
    </div>
    <el-empty v-else description="本类型还没有资产组。先创建集群 / 主从 / 单机资产组，再把它管理的主机加为成员。">
      <el-button v-if="isAdmin" type="primary" @click="openCreateGroup">新建资产组</el-button>
    </el-empty>

    <!-- 资产组对话框 -->
    <el-dialog
      v-model="groupDialog.visible"
      :title="groupFormTitle"
      width="460px"
      :destroy-on-close="false"
    >
      <el-form label-width="100px">
        <el-form-item label="组名称" required>
          <el-input v-model="groupDialog.name" placeholder="如：核心交易 RAC 集群" />
        </el-form-item>
        <el-form-item label="数据库类型" required>
          <span class="db-type-text" data-test="group-db-type-fixed">{{
            TYPE_LABELS[groupDialog.dbType]
          }}</span>
        </el-form-item>
        <el-form-item label="架构" required>
          <el-select
            v-model="groupDialog.form"
            :key="`group-form-${groupDialog.dbType}`"
            style="width: 100%"
            data-test="group-form-select"
          >
            <el-option
              v-for="form in groupFormOptions"
              :key="form"
              :label="formLabel(groupDialog.dbType, form)"
              :value="form"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="groupDialog.remark" placeholder="选填" />
        </el-form-item>
      </el-form>
      <div v-if="groupTypeLockedByInstances" class="dialog-hint">
        组内已有挂载实例，数据库类型不可修改；如需更换类型，请先移出实例。
      </div>
      <template #footer>
        <el-button @click="groupDialog.visible = false">取消</el-button>
        <el-button type="primary" @click="submitGroup">保存</el-button>
      </template>
    </el-dialog>

    <!-- 添加主机成员对话框 -->
    <el-dialog v-model="memberDialog.visible" title="添加主机成员" width="520px">
      <el-form label-width="96px">
        <el-form-item label="资产组">
          <span>
            {{ memberDialog.group?.name }}（<span class="db-type-text" data-test="member-db-type">{{
              TYPE_LABELS[(memberDialog.group?.db_type || 'oracle') as DBType]
            }}</span>
            · {{ formLabel(memberDialog.group?.db_type, memberDialog.group?.form || 'cluster') }}）
          </span>
        </el-form-item>
        <el-form-item label="登记方式" required>
          <el-radio-group v-model="memberDialog.mode">
            <el-radio-button value="existing" :disabled="!availableHosts.length">
              选择已有主机
            </el-radio-button>
            <el-radio-button value="new">新登记主机</el-radio-button>
          </el-radio-group>
        </el-form-item>

        <template v-if="memberDialog.mode === 'existing'">
          <el-form-item label="主机" required>
            <el-select v-model="memberDialog.hostId" placeholder="选择已登记的主机" style="width: 100%">
              <el-option
                v-for="host in availableHosts"
                :key="host.id"
                :label="`${host.name}（${host.ip}）`"
                :value="host.id"
              />
            </el-select>
          </el-form-item>
          <el-form-item v-if="selectedHost" label="主机资源">
            <span class="dialog-meta">
              CPU {{ selectedHost.cpu_cores }} 核 · 内存 {{ selectedHost.memory_gb }} GB ·
              License {{ selectedHost.license_count }}
            </span>
          </el-form-item>
        </template>

        <template v-else>
          <el-form-item label="主机名" required>
            <el-input v-model="memberDialog.name" placeholder="如：ora-prod-01" />
          </el-form-item>
          <el-form-item label="主机 IP" required>
            <el-input v-model="memberDialog.ip" placeholder="如：10.0.0.11" />
          </el-form-item>
          <el-form-item label="CPU 核数" required>
            <el-input-number v-model="memberDialog.cpuCores" :min="0" :max="4096" />
          </el-form-item>
          <el-form-item label="内存 (GB)" required>
            <el-input-number v-model="memberDialog.memoryGb" :min="0" :max="1048576" />
          </el-form-item>
          <el-form-item label="License" required>
            <el-input-number v-model="memberDialog.licenseCount" :min="0" :max="100000" />
          </el-form-item>
        </template>

        <el-form-item label="成员角色" required>
          <el-select v-model="memberDialog.role" style="width: 100%">
            <el-option
              v-for="role in memberRoleOptions"
              :key="role"
              :label="typeRoleLabel(memberDialog.group?.db_type, role)"
              :value="role"
            />
          </el-select>
        </el-form-item>
      </el-form>
      <div class="dialog-hint">
        主机全平台只登记一次，可被多个资产组共用；CPU / 内存 / license 登记在主机上，修改后所有引用它的组同步生效。
        集群形态可同时登记节点与备节点；单机形态只允许一台主机。
      </div>
      <template #footer>
        <el-button @click="memberDialog.visible = false">取消</el-button>
        <el-button type="primary" @click="submitMember">添加</el-button>
      </template>
    </el-dialog>

    <!-- 修改成员角色 -->
    <el-dialog v-model="roleDialog.visible" title="修改成员角色" width="420px">
      <el-form label-width="88px">
        <el-form-item label="主机">
          <span>{{ roleDialog.member?.host_name }}（{{ roleDialog.member?.host_ip }}）</span>
        </el-form-item>
        <el-form-item label="角色" required>
          <el-select v-model="roleDialog.role" style="width: 100%">
            <el-option
              v-for="role in roleEditOptions"
              :key="role"
              :label="typeRoleLabel(roleDialog.group?.db_type, role)"
              :value="role"
            />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="roleDialog.visible = false">取消</el-button>
        <el-button type="primary" @click="submitRole">保存</el-button>
      </template>
    </el-dialog>

    <!-- 编辑实例：添加与移出都在此面板完成 -->
    <el-dialog
      v-model="instanceDialog.visible"
      title="编辑实例"
      width="560px"
      data-test="edit-instance-dialog"
    >
      <el-form label-width="88px">
        <el-form-item label="主机">
          <span>
            {{ editMember?.host_name }}（{{ editMember?.host_ip }}）·
            <span class="db-type-text" data-test="edit-instance-db-type">{{
              TYPE_LABELS[(editGroup?.db_type || 'oracle') as DBType]
            }}</span>
          </span>
        </el-form-item>
      </el-form>

      <div class="dialog-subtitle">已挂载实例</div>
      <el-table
        v-if="editMember?.instances.length"
        :data="editMember.instances"
        size="small"
        data-test="mounted-instance-table"
      >
        <el-table-column prop="instance_name" label="实例" />
        <el-table-column label="业务系统">
          <template #default="{ row }">{{ row.business_system || '—' }}</template>
        </el-table-column>
        <el-table-column label="操作" width="90">
          <template #default="{ row }">
            <el-button
              link
              type="danger"
              size="small"
              data-test="unmount-instance"
              @click="unmountInDialog(row)"
            >
              移出
            </el-button>
          </template>
        </el-table-column>
      </el-table>
      <div v-else class="dialog-hint">该主机还没有挂载实例</div>

      <div class="dialog-subtitle" style="margin-top: 14px">添加实例</div>
      <el-radio-group
        v-model="instanceDialog.mode"
        size="small"
        data-test="instance-add-mode"
        style="margin-bottom: 10px"
      >
        <el-radio-button value="existing">从未纳管实例选择</el-radio-button>
        <el-radio-button value="manual">手动录入</el-radio-button>
      </el-radio-group>

      <template v-if="instanceDialog.mode === 'existing'">
        <div class="mount-add-row">
          <el-select
            v-model="instanceDialog.instanceId"
            placeholder="仅列出未纳管的生产实例"
            style="flex: 1"
            data-test="mount-instance-select"
          >
            <el-option
              v-for="item in mountCandidates"
              :key="item.id"
              :label="`${item.name}（${TYPE_LABELS[item.db_type as DBType] || item.db_type}）`"
              :value="item.id"
            />
          </el-select>
          <el-button
            type="primary"
            :disabled="!instanceDialog.instanceId"
            data-test="mount-instance-submit"
            @click="submitMountInstance"
          >
            添加
          </el-button>
        </div>
        <div v-if="!mountCandidates.length" class="dialog-hint">
          没有可挂载的 {{ TYPE_LABELS[(editGroup?.db_type || 'oracle') as DBType] }}
          生产实例（需先在实例管理中登记同类型的生产环境实例）。
        </div>
        <div v-else class="dialog-hint">
          一个实例最多挂载到一个资产组；只列出与资产组同类型的生产实例。
        </div>
      </template>

      <template v-else>
        <el-form label-width="88px" size="small" class="custom-form">
          <el-form-item label="实例名称" required>
            <el-input
              v-model="instanceDialog.customName"
              data-test="custom-name"
              placeholder="如 legacy-ora-01"
            />
          </el-form-item>
          <el-form-item label="数据库类型">
            <span class="db-type-text" data-test="custom-db-type">{{
              TYPE_LABELS[(editGroup?.db_type || 'oracle') as DBType]
            }}</span>
          </el-form-item>
          <el-form-item label="主机" required>
            <el-input
              v-model="instanceDialog.customHost"
              data-test="custom-host"
              placeholder="10.0.0.10"
            />
          </el-form-item>
          <el-form-item label="端口" required>
            <el-input-number
              v-model="instanceDialog.customPort"
              :min="1"
              :max="65535"
              data-test="custom-port"
            />
          </el-form-item>
          <el-form-item label="数据库名">
            <el-input
              v-model="instanceDialog.customDatabase"
              data-test="custom-database"
              placeholder="可选，如 ORCL"
            />
          </el-form-item>
        </el-form>
        <div class="dialog-hint">
          仅保存文本信息，不自动纳管、不采集、不监控，也不计入未纳管实例统计。
        </div>
        <div class="mount-add-row" style="margin-top: 10px">
          <el-button
            type="primary"
            data-test="custom-instance-submit"
            @click="submitCustomInstance"
          >
            添加
          </el-button>
        </div>
      </template>

      <template #footer>
        <el-button @click="instanceDialog.visible = false">关闭</el-button>
      </template>
    </el-dialog>

    <!-- 编辑自定义录入实例（v2.1） -->
    <el-dialog
      v-model="customDialog.visible"
      title="编辑自定义实例"
      width="460px"
      data-test="custom-edit-dialog"
    >
      <el-form label-width="88px">
        <el-form-item label="实例名称" required>
          <el-input v-model="customDialog.name" data-test="custom-edit-name" />
        </el-form-item>
        <el-form-item label="数据库类型">
          <span class="db-type-text" data-test="custom-edit-db-type">{{
            TYPE_LABELS[(customGroup?.db_type || 'oracle') as DBType]
          }}</span>
        </el-form-item>
        <el-form-item label="主机" required>
          <el-input v-model="customDialog.host" data-test="custom-edit-host" />
        </el-form-item>
        <el-form-item label="端口" required>
          <el-input-number
            v-model="customDialog.port"
            :min="1"
            :max="65535"
            data-test="custom-edit-port"
          />
        </el-form-item>
        <el-form-item label="数据库名">
          <el-input v-model="customDialog.databaseName" data-test="custom-edit-database" />
        </el-form-item>
      </el-form>
      <div class="dialog-hint">
        自定义实例仅作纯文本记录，不进入实例管理，不采集、不监控。
      </div>
      <template #footer>
        <el-button @click="customDialog.visible = false">取消</el-button>
        <el-button type="primary" data-test="custom-edit-submit" @click="submitCustomEditor">
          保存
        </el-button>
      </template>
    </el-dialog>

    <!-- 编辑主机资源 -->
    <el-dialog v-model="hostDialog.visible" title="编辑主机资源" width="460px">
      <el-form label-width="88px">
        <el-form-item label="主机名" required>
          <el-input v-model="hostDialog.name" />
        </el-form-item>
        <el-form-item label="主机 IP" required>
          <el-input v-model="hostDialog.ip" />
        </el-form-item>
        <el-form-item label="CPU 核数" required>
          <el-input-number v-model="hostDialog.cpuCores" :min="0" :max="4096" />
        </el-form-item>
        <el-form-item label="内存 (GB)" required>
          <el-input-number v-model="hostDialog.memoryGb" :min="0" :max="1048576" />
        </el-form-item>
        <el-form-item label="License" required>
          <el-input-number v-model="hostDialog.licenseCount" :min="0" :max="100000" />
        </el-form-item>
      </el-form>
      <div class="dialog-hint">
        修改后，所有把这个主机作为成员的资产组汇总都会同步更新。
      </div>
      <template #footer>
        <el-button type="danger" plain @click="removeHost">删除主机</el-button>
        <el-button @click="hostDialog.visible = false">取消</el-button>
        <el-button type="primary" @click="submitHost">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.page {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.page-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.page-title {
  font-size: 18px;
  font-weight: 700;
}

.page-sub {
  margin-top: 4px;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.page-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.summary-bar {
  display: flex;
  align-items: stretch;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--el-fill-color-light);
  flex-wrap: wrap;
}

.summary-item {
  min-width: 86px;
  padding: 6px 10px;
  border-radius: 8px;
  background: var(--el-bg-color-overlay);
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 2px;
}

.summary-value {
  font-size: 18px;
  font-weight: 700;
  color: var(--el-color-primary);
  line-height: 1.2;
}

.summary-label {
  font-size: 11px;
  color: var(--el-text-color-secondary);
}

.summary-forms {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.summary-form {
  font-size: 12px;
  color: var(--el-text-color-regular);
  padding: 4px 8px;
  border-radius: 6px;
  background: var(--el-bg-color-overlay);
  white-space: nowrap;
}

.form-sections {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.form-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.section-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding-left: 2px;
}

.section-title {
  font-size: 14px;
  font-weight: 600;
}

.section-count {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.section-drag-hint {
  font-size: 12px;
  color: var(--el-text-color-placeholder);
}

.section-body {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.section-empty {
  padding: 12px 14px;
  border-radius: 8px;
  background: var(--el-fill-color-lighter);
  font-size: 12px;
  color: var(--el-text-color-placeholder);
}

.dialog-hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  line-height: 1.6;
}

.dialog-subtitle {
  margin-bottom: 8px;
  font-size: 13px;
  font-weight: 600;
}

.mount-add-row {
  display: flex;
  align-items: center;
  gap: 8px;
}

.custom-form :deep(.el-form-item) {
  margin-bottom: 10px;
}

.dialog-meta {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
</style>
