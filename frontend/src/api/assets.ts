import { apiClient } from './client'

export type DBType = 'oracle' | 'mysql' | 'postgresql' | 'sqlserver'
export type AssetForm = 'cluster' | 'master_slave' | 'standalone'
export type AssetRole = 'rac_node' | 'mgr_node' | 'primary' | 'standby' | 'standalone'

export const DB_TYPES: DBType[] = ['oracle', 'mysql', 'postgresql', 'sqlserver']

export const TYPE_LABELS: Record<DBType, string> = {
  oracle: 'Oracle',
  mysql: 'MySQL',
  postgresql: 'PostgreSQL',
  sqlserver: 'SQL Server',
}

/** 类型 -> 可选架构（与后端 TYPE_FORMS 保持一致；SQL Server 无主从） */
export const TYPE_FORMS: Record<DBType, AssetForm[]> = {
  oracle: ['cluster', 'master_slave', 'standalone'],
  mysql: ['cluster', 'master_slave', 'standalone'],
  postgresql: ['cluster', 'master_slave', 'standalone'],
  sqlserver: ['cluster', 'standalone'],
}

const FORM_LABELS_BY_TYPE: Record<DBType, Partial<Record<AssetForm, string>>> = {
  oracle: { cluster: 'RAC 集群', master_slave: 'DG 主从', standalone: '单机' },
  mysql: { cluster: 'MGR 集群', master_slave: '主从', standalone: '单机' },
  postgresql: { cluster: 'MGR 集群', master_slave: '从库（主从）', standalone: '单机' },
  sqlserver: { cluster: 'Always On', standalone: '单机' },
}

export const FORM_LABELS: Record<AssetForm, string> = {
  cluster: '数据库集群',
  master_slave: '数据库主从',
  standalone: '单机数据库',
}

export const FORM_TAGS: Record<AssetForm, string> = {
  cluster: 'danger',
  master_slave: 'warning',
  standalone: 'success',
}

export const ROLE_LABELS: Record<AssetRole, string> = {
  rac_node: 'RAC 节点',
  mgr_node: 'MGR 节点',
  primary: '主库',
  standby: '备库 / DG',
  standalone: '单机',
}

/** 类型 -> 形态 -> 可选成员角色（与后端 TYPE_FORM_ROLES 保持一致，PRD1.4 2.1） */
export const TYPE_FORM_ROLES: Record<DBType, Partial<Record<AssetForm, AssetRole[]>>> = {
  oracle: {
    cluster: ['rac_node', 'standby'],
    master_slave: ['primary', 'standby'],
    standalone: ['standalone'],
  },
  mysql: {
    cluster: ['mgr_node', 'standby'],
    master_slave: ['primary', 'standby'],
    standalone: ['standalone'],
  },
  postgresql: {
    cluster: ['mgr_node', 'standby'],
    master_slave: ['primary', 'standby'],
    standalone: ['standalone'],
  },
  sqlserver: {
    cluster: ['primary', 'standby'],
    standalone: ['standalone'],
  },
}

/** 取某类型 + 架构下允许的成员角色；非法组合返回空数组 */
export function formRoles(dbType: string | undefined, form: string): AssetRole[] {
  return TYPE_FORM_ROLES[(dbType || 'oracle') as DBType]?.[form as AssetForm] ?? []
}

/** 按类型显示架构名称：Oracle RAC 集群 / MySQL MGR 集群 / SQL Server Always On …… */
export function formLabel(dbType: string | undefined, form: string): string {
  const labels = FORM_LABELS_BY_TYPE[(dbType || 'oracle') as DBType]
  return labels?.[form as AssetForm] || FORM_LABELS[form as AssetForm] || form
}

/** 按类型显示角色名称：SQL Server 主副本/副本、MySQL 从库 …… */
export function roleLabel(dbType: string | undefined, role: string): string {
  if (dbType === 'sqlserver') {
    if (role === 'primary') return '主副本'
    if (role === 'standby') return '副本'
  }
  if ((dbType === 'mysql' || dbType === 'postgresql') && role === 'standby') return '从库'
  return ROLE_LABELS[role as AssetRole] || role
}

/** 主机成员下挂载的数据库实例 */
export interface AssetMemberInstance {
  instance_id: number
  instance_name: string
  db_type: string
  environment: string
  environment_deprecated: boolean
  /** v1.3：实例关联的业务系统，存量数据为 null */
  business_system: string | null
}

/** 资产组成员=主机：CPU / 内存 / license 均登记在主机上 */
export interface AssetMember {
  member_id: number
  host_id: number
  host_name: string
  host_ip: string
  cpu_cores: number
  memory_gb: number
  license_count: number
  role: string
  instances: AssetMemberInstance[]
}

export interface Host {
  id: number
  name: string
  ip: string
  cpu_cores: number
  memory_gb: number
  license_count: number
  remark: string
}

export interface AssetGroup {
  id: number
  name: string
  db_type: DBType
  form: AssetForm
  remark: string
  /** v2.1：同「类型 + 形态」分区内的展示顺序 */
  sort_order: number
  member_count: number
  cpu_cores_total: number
  memory_gb_total: number
  license_total: number
  members: AssetMember[]
  /** v2.1：自定义录入实例（纯文本记录，与实例管理隔离） */
  custom_instances: AssetCustomInstance[]
}

/** 资产组自定义录入实例：仅文本记录，不纳管、不采集 */
export interface AssetCustomInstance {
  id: number
  group_id: number
  name: string
  db_type: string
  host: string
  port: number
  database_name: string | null
  created_at?: string | null
  updated_at?: string | null
}

export interface AssetCustomInstancePayload {
  name: string
  db_type?: DBType
  host: string
  port: number
  database_name?: string | null
}

export interface UnmanagedInstance {
  id: number
  name: string
  db_type: string
  environment: string
}

export interface HostPayload {
  name: string
  ip: string
  cpu_cores: number
  memory_gb: number
  license_count: number
  remark?: string
}

export interface GroupPayload {
  name: string
  db_type: DBType
  form: AssetForm
  remark?: string
}

export const assetsApi = {
  listHosts: () => apiClient.get<Host[]>('/assets/hosts'),
  createHost: (payload: HostPayload) => apiClient.post<Host>('/assets/hosts', payload),
  updateHost: (id: number, payload: Partial<HostPayload>) =>
    apiClient.patch<Host>(`/assets/hosts/${id}`, payload),
  removeHost: (id: number) => apiClient.delete(`/assets/hosts/${id}`),

  listGroups: () => apiClient.get<AssetGroup[]>('/assets/groups'),
  createGroup: (payload: GroupPayload) => apiClient.post<AssetGroup>('/assets/groups', payload),
  updateGroup: (id: number, payload: Partial<GroupPayload>) =>
    apiClient.patch<AssetGroup>(`/assets/groups/${id}`, payload),
  removeGroup: (id: number) => apiClient.delete(`/assets/groups/${id}`),
  /** v2.1：在同一「数据库类型 + 形态」分区内持久化拖拽顺序 */
  reorderGroups: (dbType: DBType, form: AssetForm, groupIds: number[]) =>
    apiClient.put<{ updated: number }>('/assets/groups/order', {
      db_type: dbType,
      form,
      group_ids: groupIds,
    }),

  addMember: (groupId: number, hostId: number, role: AssetRole) =>
    apiClient.post<AssetGroup>(`/assets/groups/${groupId}/members`, {
      host_id: hostId,
      role,
    }),
  updateMemberRole: (groupId: number, hostId: number, role: AssetRole) =>
    apiClient.patch<AssetGroup>(`/assets/groups/${groupId}/members/${hostId}`, { role }),
  removeMember: (groupId: number, hostId: number) =>
    apiClient.delete(`/assets/groups/${groupId}/members/${hostId}`),

  mountInstance: (groupId: number, hostId: number, instanceId: number) =>
    apiClient.post<AssetGroup>(
      `/assets/groups/${groupId}/members/${hostId}/instances`,
      { instance_id: instanceId },
    ),
  unmountInstance: (groupId: number, hostId: number, instanceId: number) =>
    apiClient.delete(`/assets/groups/${groupId}/members/${hostId}/instances/${instanceId}`),

  createCustomInstance: (groupId: number, payload: AssetCustomInstancePayload) =>
    apiClient.post<AssetCustomInstance>(
      `/assets/groups/${groupId}/custom-instances`,
      payload,
    ),
  updateCustomInstance: (
    groupId: number,
    customId: number,
    payload: Partial<AssetCustomInstancePayload>,
  ) =>
    apiClient.patch<AssetCustomInstance>(
      `/assets/groups/${groupId}/custom-instances/${customId}`,
      payload,
    ),
  removeCustomInstance: (groupId: number, customId: number) =>
    apiClient.delete(`/assets/groups/${groupId}/custom-instances/${customId}`),

  listUnmanagedInstances: () => apiClient.get<UnmanagedInstance[]>('/assets/unmanaged-instances'),
}
