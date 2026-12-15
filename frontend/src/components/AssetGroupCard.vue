<script setup lang="ts">
import { computed } from 'vue'
import {
  FORM_TAGS,
  TYPE_LABELS,
  formLabel as typeFormLabel,
  roleLabel as typeRoleLabel,
  type AssetCustomInstance,
  type AssetForm,
  type AssetGroup,
  type AssetMember,
  type DBType,
} from '@/api/assets'

const props = defineProps<{
  group: AssetGroup
  isAdmin: boolean
  /** 受控折叠：默认展开 */
  expanded?: boolean
}>()
const emit = defineEmits<{
  (event: 'update:expanded', value: boolean): void
  (event: 'edit'): void
  (event: 'remove'): void
  (event: 'add-member'): void
  (event: 'add-standby'): void
  (event: 'edit-member-role', member: AssetMember): void
  (event: 'edit-host', member: AssetMember): void
  (event: 'remove-member', member: AssetMember): void
  (event: 'edit-instance', member: AssetMember): void
  (event: 'edit-custom', custom: AssetCustomInstance): void
  (event: 'remove-custom', custom: AssetCustomInstance): void
}>()

/** 折叠状态由父组件控制：默认展开，多行可同时展开 */
const expanded = computed({
  get: () => props.expanded ?? true,
  set: (value: boolean) => emit('update:expanded', value),
})

const typeLabel = computed(
  () => TYPE_LABELS[(props.group.db_type || 'oracle') as DBType] || props.group.db_type,
)
const formLabel = computed(() => typeFormLabel(props.group.db_type, props.group.form))
const formTag = computed(() => FORM_TAGS[props.group.form as AssetForm] || 'info')
/** 「添加从库」：Oracle RAC / MySQL MGR / PostgreSQL MGR 三类集群提供（PRD1.4 2.1） */
const isStandbyCapable = computed(
  () =>
    ['oracle', 'mysql', 'postgresql'].includes(props.group.db_type) &&
    props.group.form === 'cluster',
)

function roleLabel(role: string): string {
  return typeRoleLabel(props.group.db_type, role)
}

/** 自定义录入实例的类型显示（纯文本记录） */
function customTypeLabel(dbType: string): string {
  return TYPE_LABELS[dbType as DBType] || dbType
}

function toggle() {
  expanded.value = !expanded.value
}
</script>

<template>
  <div class="asset-group-row" data-test="asset-group-card">
    <div class="row-main">
      <button
        type="button"
        class="fold-toggle"
        :class="{ expanded }"
        data-test="fold-toggle"
        :aria-expanded="expanded"
        :aria-label="expanded ? '收起详情' : '展开详情'"
        @click="toggle"
      >
        <span class="caret" />
      </button>
      <el-tag size="small" effect="plain" class="db-type-text" data-test="group-db-type-tag">
        {{ typeLabel }}
      </el-tag>
      <el-tag :type="formTag" size="small" effect="dark">{{ formLabel }}</el-tag>
      <span class="group-name" @click="toggle">{{ group.name }}</span>
      <span class="row-meta">{{ group.member_count }} 台主机</span>
      <span class="row-meta">CPU {{ group.cpu_cores_total }} 核</span>
      <span class="row-meta">内存 {{ group.memory_gb_total }} GB</span>
      <span class="row-meta" data-test="group-license">License {{ group.license_total }}</span>
      <div v-if="isAdmin" class="row-actions">
        <el-button link type="primary" size="small" @click="emit('edit')">编辑</el-button>
        <el-button link type="danger" size="small" @click="emit('remove')">删除</el-button>
      </div>
    </div>

    <el-collapse-transition>
      <div v-show="expanded" class="row-detail" data-test="group-detail">
        <div v-if="group.remark" class="group-remark" data-test="group-remark">
          组备注：{{ group.remark }}
        </div>
        <div v-if="group.members.length" class="member-table-wrap">
          <table class="member-table" data-test="member-table">
            <thead>
              <tr>
                <th>主机名</th>
                <th>IP</th>
                <th>角色</th>
                <th>CPU（核）</th>
                <th>内存（GB）</th>
                <th>License</th>
                <th>实例</th>
                <th>业务系统</th>
                <th v-if="isAdmin">操作</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="member in group.members"
                :key="member.member_id"
                data-test="member-host"
              >
                <td class="host-name">{{ member.host_name }}</td>
                <td>{{ member.host_ip }}</td>
                <td>
                  <el-tag size="small" effect="plain" data-test="member-role">
                    {{ roleLabel(member.role) }}
                  </el-tag>
                </td>
                <td>{{ member.cpu_cores }}</td>
                <td>{{ member.memory_gb }}</td>
                <td>{{ member.license_count }}</td>
                <td>
                  <div v-if="member.instances.length" class="instance-stack">
                    <div
                      v-for="instance in member.instances"
                      :key="instance.instance_id"
                      class="stack-row"
                    >
                      <router-link
                        :to="`/instances/${instance.instance_id}`"
                        class="instance-link"
                        data-test="member-instance"
                      >
                        {{ instance.instance_name }}
                      </router-link>
                    </div>
                  </div>
                  <span v-else class="cell-empty" data-test="instance-empty">—</span>
                </td>
                <td data-test="member-business-system">
                  <div v-if="member.instances.length" class="instance-stack">
                    <div
                      v-for="instance in member.instances"
                      :key="instance.instance_id"
                      class="stack-row"
                    >
                      <span v-if="instance.business_system">{{ instance.business_system }}</span>
                      <span v-else class="cell-empty">—</span>
                    </div>
                  </div>
                  <span v-else class="cell-empty">—</span>
                </td>
                <td v-if="isAdmin" class="op-cell">
                  <div class="member-actions">
                    <el-button
                      link
                      type="primary"
                      size="small"
                      @click="emit('edit-member-role', member)"
                    >
                      改角色
                    </el-button>
                    <el-button
                      link
                      type="primary"
                      size="small"
                      @click="emit('edit-host', member)"
                    >
                      编辑主机
                    </el-button>
                    <el-button
                      link
                      type="primary"
                      size="small"
                      data-test="edit-instance"
                      @click="emit('edit-instance', member)"
                    >
                      编辑实例
                    </el-button>
                    <el-button
                      link
                      type="danger"
                      size="small"
                      @click="emit('remove-member', member)"
                    >
                      移除成员
                    </el-button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-else class="members-empty">该资产组还没有主机成员</div>

        <div
          v-if="group.custom_instances?.length"
          class="custom-block"
          data-test="custom-instance-block"
        >
          <div class="custom-title">自定义录入实例（仅文本记录，不纳管）</div>
          <div
            v-for="item in group.custom_instances"
            :key="item.id"
            class="custom-row"
            data-test="custom-instance-row"
          >
            <el-tag size="small" type="info" effect="plain" class="db-type-text">自定义</el-tag>
            <span class="custom-name">{{ item.name }}</span>
            <el-tag size="small" effect="plain" class="db-type-text">
              {{ customTypeLabel(item.db_type) }}
            </el-tag>
            <span class="row-meta">{{ item.host }}:{{ item.port }}</span>
            <span class="row-meta">{{ item.database_name || '—' }}</span>
            <div v-if="isAdmin" class="row-actions">
              <el-button
                link
                type="primary"
                size="small"
                data-test="edit-custom"
                @click="emit('edit-custom', item)"
              >
                编辑
              </el-button>
              <el-button
                link
                type="danger"
                size="small"
                data-test="remove-custom"
                @click="emit('remove-custom', item)"
              >
                移除
              </el-button>
            </div>
          </div>
        </div>

        <div v-if="isAdmin" class="detail-foot">
          <el-button size="small" type="primary" plain @click="emit('add-member')">
            添加主机成员
          </el-button>
          <el-button
            v-if="isStandbyCapable"
            size="small"
            type="warning"
            plain
            data-test="add-standby"
            @click="emit('add-standby')"
          >
            添加从库
          </el-button>
        </div>
      </div>
    </el-collapse-transition>
  </div>
</template>

<style scoped>
.asset-group-row {
  border: 1px solid var(--el-border-color-light);
  border-radius: 10px;
  background: var(--el-bg-color-overlay);
  overflow: hidden;
}

.row-main {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  flex-wrap: wrap;
}

.fold-toggle {
  width: 22px;
  height: 22px;
  flex-shrink: 0;
  padding: 0;
  border: none;
  background: transparent;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.caret {
  display: block;
  width: 0;
  height: 0;
  border-top: 5px solid transparent;
  border-bottom: 5px solid transparent;
  border-left: 7px solid var(--el-text-color-secondary);
  transition: transform 0.2s ease;
}

.fold-toggle.expanded .caret {
  transform: rotate(90deg);
}

.group-name {
  font-size: 15px;
  font-weight: 600;
  cursor: pointer;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.row-meta {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  white-space: nowrap;
}

.row-actions {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 2px;
}

.row-detail {
  padding: 4px 14px 12px 46px;
  border-top: 1px dashed var(--el-border-color-lighter);
}

.group-remark {
  margin: 8px 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.member-table-wrap {
  margin-top: 8px;
  width: 100%;
  overflow-x: auto;
}

.member-table {
  width: 100%;
  min-width: 880px;
  border-collapse: collapse;
  font-size: 12px;
}

.member-table th,
.member-table td {
  padding: 8px 10px;
  text-align: left;
  border-bottom: 1px solid var(--el-border-color-lighter);
  vertical-align: middle;
  white-space: nowrap;
}

.member-table th {
  font-weight: 600;
  color: var(--el-text-color-secondary);
  background: var(--el-fill-color-lighter);
}

.member-table .host-name {
  font-weight: 600;
  font-size: 13px;
}

.instance-stack {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
}

.stack-row {
  display: flex;
  align-items: center;
  gap: 4px;
}

/* 操作列通栏：按钮一行排开不换行，窄屏随表格横向滚动可达（PRD1.4 2.3） */
.op-cell {
  min-width: 220px;
  white-space: nowrap;
}

.instance-link {
  color: var(--el-color-primary);
  text-decoration: none;
}

.cell-empty {
  color: var(--el-text-color-placeholder);
}

.member-actions {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-wrap: nowrap;
  white-space: nowrap;
}

.members-empty {
  margin-top: 10px;
  font-size: 12px;
  color: var(--el-text-color-placeholder);
}

.detail-foot {
  margin-top: 10px;
  display: flex;
  align-items: center;
  gap: 8px;
}

.custom-block {
  margin-top: 12px;
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--el-fill-color-lighter);
}

.custom-title {
  margin-bottom: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-secondary);
}

.custom-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 4px 0;
  flex-wrap: wrap;
}

.custom-name {
  font-size: 13px;
  font-weight: 600;
}
</style>
