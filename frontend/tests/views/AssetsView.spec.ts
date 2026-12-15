import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, {
  ElForm,
  ElMessage,
  ElMessageBox,
  ElOption,
  ElRadioGroup,
  ElSelect,
} from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import AssetsView from '@/views/AssetsView.vue'
import { assetsApi } from '@/api/assets'
import { useAuthStore } from '@/stores/auth'

const state = vi.hoisted(() => ({
  groups: [] as Record<string, unknown>[],
  hosts: [] as Record<string, unknown>[],
  unmanaged: [] as Record<string, unknown>[],
}))

vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))

vi.mock('@/api/assets', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/assets')>()
  return {
    ...actual,
    assetsApi: {
      listGroups: vi.fn(async () => ({ data: state.groups })),
      listHosts: vi.fn(async () => ({ data: state.hosts })),
      listUnmanagedInstances: vi.fn(async () => ({ data: state.unmanaged })),
      createGroup: vi.fn(async () => ({ data: {} })),
      updateGroup: vi.fn(async () => ({ data: {} })),
      removeGroup: vi.fn(async () => ({ data: {} })),
      reorderGroups: vi.fn(async () => ({ data: { updated: 0 } })),
      addMember: vi.fn(async () => ({ data: {} })),
      updateMemberRole: vi.fn(async () => ({ data: {} })),
      removeMember: vi.fn(async () => ({ data: {} })),
      createHost: vi.fn(async () => ({ data: { id: 77 } })),
      updateHost: vi.fn(async () => ({ data: {} })),
      removeHost: vi.fn(async () => ({ data: {} })),
      mountInstance: vi.fn(async () => ({ data: {} })),
      unmountInstance: vi.fn(async () => ({ data: {} })),
      createCustomInstance: vi.fn(async () => ({ data: {} })),
      updateCustomInstance: vi.fn(async () => ({ data: {} })),
      removeCustomInstance: vi.fn(async () => ({ data: {} })),
    },
  }
})

const mountedWrappers: ReturnType<typeof mount>[] = []

function mountView(options: { role?: 'admin' | 'viewer'; dbType?: string } = {}) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.token = 'test-token'
  auth.username = 'tester'
  auth.role = options.role ?? 'admin'

  const wrapper = mount(AssetsView, {
    props: { dbType: (options.dbType ?? 'oracle') as never },
    global: {
      plugins: [ElementPlus, pinia],
      stubs: {
        RouterLink: {
          props: ['to'],
          template: '<a :href="to"><slot /></a>',
        },
      },
    },
    attachTo: document.body,
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

function memberFixture(overrides: Record<string, unknown> = {}) {
  return {
    member_id: 1,
    host_id: 1,
    host_name: 'ora-01',
    host_ip: '10.0.0.11',
    cpu_cores: 32,
    memory_gb: 256,
    license_count: 2,
    role: 'rac_node',
    instances: [
      {
        instance_id: 11,
        instance_name: 'rac1',
        db_type: 'oracle',
        environment: 'production',
        environment_deprecated: false,
      },
    ],
    ...overrides,
  }
}

function groupFixture(overrides: Record<string, unknown> = {}) {
  return {
    id: 1,
    name: '核心 RAC 集群',
    db_type: 'oracle',
    form: 'cluster',
    remark: '',
    member_count: 3,
    cpu_cores_total: 80,
    memory_gb_total: 576,
    license_total: 5,
    members: [
      memberFixture(),
      memberFixture({
        member_id: 2,
        host_id: 2,
        host_name: 'ora-02',
        host_ip: '10.0.0.12',
        cpu_cores: 32,
        memory_gb: 256,
        license_count: 2,
        instances: [],
      }),
      memberFixture({
        member_id: 3,
        host_id: 3,
        host_name: 'dg-03',
        host_ip: '10.0.0.13',
        cpu_cores: 16,
        memory_gb: 64,
        license_count: 1,
        role: 'standby',
        instances: [],
      }),
    ],
    custom_instances: [],
    ...overrides,
  }
}

function hostFixture(overrides: Record<string, unknown> = {}) {
  return {
    id: 9,
    name: 'spare-host',
    ip: '10.0.0.9',
    cpu_cores: 8,
    memory_gb: 32,
    license_count: 1,
    remark: '',
    ...overrides,
  }
}

function findButton(wrapper: ReturnType<typeof mount>, text: string, exact = false) {
  return wrapper
    .findAll('button')
    .find((item) => (exact ? item.text().trim() === text : item.text().includes(text)))
}

async function expandFirstGroup(wrapper: ReturnType<typeof mount>) {
  // v1.6 起资产组默认展开：仅在已收起时点击展开
  const detail = wrapper.find('[data-test="group-detail"]')
  if (!detail.exists() || !detail.isVisible()) {
    await wrapper.find('[data-test="fold-toggle"]').trigger('click')
    await nextTick()
  }
}

beforeEach(() => {
  vi.mocked(assetsApi.addMember).mockClear()
  vi.mocked(assetsApi.createHost).mockClear()
  vi.mocked(assetsApi.mountInstance).mockClear()
  vi.mocked(assetsApi.unmountInstance).mockClear()
  vi.mocked(assetsApi.updateMemberRole).mockClear()
  vi.mocked(assetsApi.createGroup).mockClear()
  vi.mocked(assetsApi.reorderGroups).mockClear()
  vi.mocked(assetsApi.listGroups).mockClear()
  vi.mocked(assetsApi.createCustomInstance).mockClear()
  vi.mocked(assetsApi.updateCustomInstance).mockClear()
  vi.mocked(assetsApi.removeCustomInstance).mockClear()
})

afterEach(() => {
  while (mountedWrappers.length > 0) mountedWrappers.pop()?.unmount()
  document.body.innerHTML = ''
  state.groups = []
  state.hosts = []
  state.unmanaged = []
})

describe('AssetsView 类型子页与架构分组（v1.2）', () => {
  it('子页只渲染本类型资产组，标题显示当前类型', async () => {
    state.groups = [
      groupFixture({ id: 1, name: '核心 RAC 集群', db_type: 'oracle' }),
      groupFixture({ id: 2, name: 'MySQL 集群', db_type: 'mysql', form: 'cluster' }),
    ]
    const wrapper = mountView({ dbType: 'oracle' })
    await flushPromises()

    expect(wrapper.find('.page-title').text()).toBe('Oracle 资产')
    expect(wrapper.findAll('[data-test="asset-group-card"]').length).toBe(1)
    expect(wrapper.text()).toContain('核心 RAC 集群')
    expect(wrapper.text()).not.toContain('MySQL 集群')
  })

  it('Oracle 子页按架构分三区块，区块标题含套数（含空区块）', async () => {
    state.groups = [
      groupFixture({ id: 1, form: 'cluster' }),
      groupFixture({ id: 2, name: 'DG 主从组', form: 'master_slave', members: [] }),
    ]
    const wrapper = mountView()
    await flushPromises()

    const sections = wrapper.findAll('[data-test="form-section"]')
    expect(sections.length).toBe(3)
    expect(sections.map((item) => item.find('.section-title').text())).toEqual([
      'RAC 集群',
      'DG 主从',
      '单机',
    ])
    expect(
      sections.map((item) => item.find('[data-test="section-count"]').text()),
    ).toEqual(['1 套', '1 套', '0 套'])
    expect(sections[2].text()).toContain('本区块还没有单机资产组')
  })

  it('SQL Server 子页只有 Always On 与单机两个区块', async () => {
    state.groups = [groupFixture({ id: 3, name: 'AlwaysOn 组', db_type: 'sqlserver' })]
    const wrapper = mountView({ dbType: 'sqlserver' })
    await flushPromises()

    expect(wrapper.find('.page-title').text()).toBe('SQL Server 资产')
    const sections = wrapper.findAll('[data-test="form-section"]')
    expect(sections.map((item) => item.find('.section-title').text())).toEqual([
      'Always On',
      '单机',
    ])
  })

  it('本类型无资产组时展示空态引导', async () => {
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.text()).toContain('本类型还没有资产组')
  })

  it('未纳管提示只统计本类型实例', async () => {
    state.groups = [groupFixture()]
    state.unmanaged = [
      { id: 51, name: 'free-oracle', db_type: 'oracle', environment: 'production' },
      { id: 52, name: 'free-mysql', db_type: 'mysql', environment: 'production' },
    ]
    const wrapper = mountView()
    await flushPromises()

    const banner = wrapper.find('[data-test="unmanaged-banner"]')
    expect(banner.exists()).toBe(true)
    expect(banner.text()).toContain('本类型有 1 个生产实例尚未纳入资产')
    expect(banner.text()).toContain('free-oracle')
    expect(banner.text()).not.toContain('free-mysql')
  })
})

describe('AssetsView 置顶信息汇总（v1.3）', () => {
  it('本类型汇总：组数、主机去重、CPU/内存/License、未纳管数、分架构小计', async () => {
    state.groups = [
      groupFixture({ id: 1, form: 'cluster' }),
      groupFixture({
        id: 2,
        name: 'DG 主从组',
        form: 'master_slave',
        members: [
          // 与 RAC 组共用 host 1，只应计一次
          memberFixture({ member_id: 11, host_id: 1, cpu_cores: 32, memory_gb: 256, license_count: 2 }),
          memberFixture({
            member_id: 12,
            host_id: 4,
            host_name: 'dg-04',
            host_ip: '10.0.0.14',
            cpu_cores: 8,
            memory_gb: 32,
            license_count: 1,
            role: 'standby',
            instances: [],
          }),
        ],
      }),
    ]
    state.unmanaged = [
      { id: 1, name: 'ora-prod-1', db_type: 'oracle', environment: 'production' },
      { id: 2, name: 'ora-prod-2', db_type: 'oracle', environment: 'production' },
      { id: 3, name: 'my-prod-1', db_type: 'mysql', environment: 'production' },
    ]
    const wrapper = mountView({ dbType: 'oracle' })
    await flushPromises()

    const summary = wrapper.find('[data-test="page-summary"]')
    expect(summary.exists()).toBe(true)
    // 组 2 个；主机去重后 4 台（1/2/3 + 4）
    expect(summary.find('[data-test="summary-groups"]').text()).toBe('2')
    expect(summary.find('[data-test="summary-hosts"]').text()).toBe('4')
    // CPU 32+32+16 + 8 = 88；内存 256+256+64 + 32 = 608；License 2+2+1 + 1 = 6
    expect(summary.find('[data-test="summary-cpu"]').text()).toBe('88')
    expect(summary.find('[data-test="summary-memory"]').text()).toBe('608')
    expect(summary.find('[data-test="summary-license"]').text()).toBe('6')
    // 未纳管只统计本类型（Oracle 2 个）
    expect(summary.find('[data-test="summary-unmanaged"]').text()).toBe('2')
    expect(summary.find('[data-test="summary-forms"]').text()).toContain('RAC 集群 1 套')
    expect(summary.find('[data-test="summary-forms"]').text()).toContain('DG 主从 1 套')
    expect(summary.find('[data-test="summary-forms"]').text()).toContain('单机 0 套')
  })

  it('子页汇总只统计本类型数据', async () => {
    state.groups = [groupFixture({ id: 1, db_type: 'oracle' })]
    state.unmanaged = [
      { id: 1, name: 'ora-prod-1', db_type: 'oracle', environment: 'production' },
      { id: 2, name: 'my-prod-1', db_type: 'mysql', environment: 'production' },
    ]
    const wrapper = mountView({ dbType: 'mysql' })
    await flushPromises()

    const summary = wrapper.find('[data-test="page-summary"]')
    expect(summary.find('[data-test="summary-groups"]').text()).toBe('0')
    expect(summary.find('[data-test="summary-hosts"]').text()).toBe('0')
    expect(summary.find('[data-test="summary-cpu"]').text()).toBe('0')
    expect(summary.find('[data-test="summary-unmanaged"]').text()).toBe('1')
  })
})

describe('AssetsView 资产组行操作（v1.2）', () => {
  it('默认展开，展示主机成员明细与实例跳转链接', async () => {
    state.groups = [groupFixture()]
    const wrapper = mountView()
    await flushPromises()

    expect(wrapper.find('[data-test="group-detail"]').isVisible()).toBe(true)

    const detail = wrapper.find('[data-test="group-detail"]')
    expect(detail.isVisible()).toBe(true)
    const rows = wrapper.findAll('[data-test="member-host"]')
    expect(rows.length).toBe(3)
    expect(rows[0].text()).toContain('ora-01')
    expect(rows[0].text()).toContain('10.0.0.11')
    expect(rows[0].text()).toContain('RAC 节点')
    expect(rows[0].text()).toContain('32')
    expect(rows[0].text()).toContain('256')
    expect(rows[2].text()).toContain('备库 / DG')

    const link = wrapper.find('[data-test="member-instance"]')
    expect(link.attributes('href')).toBe('/instances/11')

    await wrapper.find('[data-test="fold-toggle"]').trigger('click')
    await nextTick()
    expect(wrapper.find('[data-test="group-detail"]').isVisible()).toBe(false)
  })

  it('RAC 集群组「添加从库」预置备库角色', async () => {
    state.groups = [groupFixture()]
    state.hosts = [hostFixture()]
    const wrapper = mountView()
    await flushPromises()

    await expandFirstGroup(wrapper)
    await findButton(wrapper, '添加从库')!.trigger('click')
    await flushPromises()

    await findButton(wrapper, '添加', true)!.trigger('click')
    await flushPromises()

    expect(assetsApi.addMember).toHaveBeenCalledWith(1, 9, 'standby')
  })

  it('主从组不提供「添加从库」入口，添加成员用默认角色', async () => {
    state.groups = [
      groupFixture({
        id: 2,
        name: 'DG 主从组',
        form: 'master_slave',
        members: [memberFixture({ role: 'primary', instances: [] })],
      }),
    ]
    const wrapper = mountView()
    await flushPromises()

    await expandFirstGroup(wrapper)
    expect(findButton(wrapper, '添加从库')).toBeUndefined()

    const addMemberButton = findButton(wrapper, '添加主机成员')
    expect(addMemberButton).toBeDefined()
  })

  it('添加主机成员可复用已登记主机并调用 addMember', async () => {
    state.groups = [groupFixture()]
    state.hosts = [hostFixture()]
    const wrapper = mountView()
    await flushPromises()

    await expandFirstGroup(wrapper)
    await findButton(wrapper, '添加主机成员')!.trigger('click')
    await flushPromises()

    const options = wrapper.findAllComponents(ElOption).map((item) => item.props('label'))
    const joined = options.join('|')
    expect(joined).toContain('spare-host（10.0.0.9）')
    // 已在该组中的主机不重复出现
    expect(joined).not.toContain('ora-01（')

    await findButton(wrapper, '添加', true)!.trigger('click')
    await flushPromises()

    expect(assetsApi.createHost).not.toHaveBeenCalled()
    expect(assetsApi.addMember).toHaveBeenCalledWith(1, 9, 'rac_node')
  })

  it('新登记主机时先建主机再入组', async () => {
    state.groups = [groupFixture()]
    const wrapper = mountView()
    await flushPromises()

    await expandFirstGroup(wrapper)
    await findButton(wrapper, '添加主机成员')!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('CPU 核数')
    expect(wrapper.text()).toContain('内存 (GB)')
    expect(wrapper.text()).toContain('License')

    await wrapper.find('input[placeholder="如：ora-prod-01"]').setValue('new-host')
    await wrapper.find('input[placeholder="如：10.0.0.11"]').setValue('10.0.0.99')
    await findButton(wrapper, '添加', true)!.trigger('click')
    await flushPromises()

    expect(assetsApi.createHost).toHaveBeenCalledWith(
      expect.objectContaining({ name: 'new-host', ip: '10.0.0.99' }),
    )
    expect(assetsApi.addMember).toHaveBeenCalledWith(1, 77, 'rac_node')
  })

  it('切换登记方式到「选择已有主机」后使用下拉选择', async () => {
    state.groups = [groupFixture()]
    state.hosts = [hostFixture()]
    const wrapper = mountView()
    await flushPromises()

    await expandFirstGroup(wrapper)
    await findButton(wrapper, '添加主机成员')!.trigger('click')
    await flushPromises()

    const radio = wrapper.findComponent(ElRadioGroup)
    radio.vm.$emit('update:modelValue', 'new')
    await nextTick()
    await flushPromises()
    expect(wrapper.text()).toContain('主机名')

    radio.vm.$emit('update:modelValue', 'existing')
    await nextTick()
    await flushPromises()
    const options = wrapper.findAllComponents(ElOption).map((item) => item.props('label'))
    expect(options.join('|')).toContain('spare-host')
  })

  it('编辑实例面板只列出同类型未纳管实例，提交调用 mountInstance', async () => {
    state.groups = [groupFixture()]
    state.unmanaged = [
      { id: 61, name: 'free-oracle', db_type: 'oracle', environment: 'production' },
      { id: 62, name: 'free-mysql', db_type: 'mysql', environment: 'production' },
    ]
    const wrapper = mountView()
    await flushPromises()

    await expandFirstGroup(wrapper)
    await findButton(wrapper, '编辑实例')!.trigger('click')
    await flushPromises()

    const options = wrapper.findAllComponents(ElOption).map((item) => item.props('label'))
    const joined = options.join('|')
    expect(joined).toContain('free-oracle（Oracle）')
    expect(joined).not.toContain('free-mysql')

    ;(wrapper.vm as unknown as { instanceDialog: { instanceId: number | null } })
      .instanceDialog.instanceId = 61
    await nextTick()
    await findButton(wrapper, '添加', true)!.trigger('click')
    await flushPromises()

    expect(assetsApi.mountInstance).toHaveBeenCalledWith(1, 1, 61)
  })

  it('新建资产组固定为当前子页类型，架构选项随类型过滤', async () => {
    const wrapper = mountView({ dbType: 'mysql' })
    await flushPromises()

    await findButton(wrapper, '新建资产组')!.trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-test="group-db-type-fixed"]').text()).toBe('MySQL')
    // 类型不再以可选项出现，对话框内只剩架构下拉
    expect(wrapper.findAllComponents(ElSelect).length).toBe(1)
    const options = wrapper.findAllComponents(ElOption).map((item) => item.props('label'))
    expect(options).toEqual(['MGR 集群', '主从', '单机'])

    await wrapper.find('input[placeholder="如：核心交易 RAC 集群"]').setValue('MySQL 核心集群')
    await findButton(wrapper, '保存', true)!.trigger('click')
    await flushPromises()

    expect(assetsApi.createGroup).toHaveBeenCalledWith({
      name: 'MySQL 核心集群',
      db_type: 'mysql',
      form: 'cluster',
      remark: '',
    })
  })

  it('编辑资产组时类型固定展示；组内已有实例时给出锁定提示', async () => {
    state.groups = [groupFixture()]
    const wrapper = mountView()
    await flushPromises()

    await findButton(wrapper, '编辑')!.trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-test="group-db-type-fixed"]').text()).toBe('Oracle')
    expect(wrapper.findAllComponents(ElSelect).length).toBe(1)
    expect(wrapper.text()).toContain('组内已有挂载实例，数据库类型不可修改')
  })

  it('修改成员角色调用 updateMemberRole', async () => {
    state.groups = [groupFixture()]
    const wrapper = mountView()
    await flushPromises()

    await expandFirstGroup(wrapper)
    await findButton(wrapper, '改角色')!.trigger('click')
    await flushPromises()

    await findButton(wrapper, '保存', true)!.trigger('click')
    await flushPromises()

    expect(assetsApi.updateMemberRole).toHaveBeenCalledWith(1, 1, 'rac_node')
  })
})

describe('AssetsView 角色矩阵按类型收紧（v1.3）', () => {
  it('Oracle RAC 集群角色只有 RAC 节点与备库，不含 MGR 节点', async () => {
    state.groups = [groupFixture()]
    state.hosts = [hostFixture()]
    const wrapper = mountView({ dbType: 'oracle' })
    await flushPromises()

    await expandFirstGroup(wrapper)
    await findButton(wrapper, '添加主机成员')!.trigger('click')
    await flushPromises()

    const labels = wrapper.findAllComponents(ElOption).map((item) => item.props('label'))
    expect(labels).toContain('RAC 节点')
    expect(labels).toContain('备库 / DG')
    expect(labels).not.toContain('MGR 节点')
  })

  it('MySQL MGR 集群角色为 MGR 节点 + 从库，默认角色为 MGR 节点', async () => {
    state.groups = [
      groupFixture({ id: 2, name: 'MySQL 集群', db_type: 'mysql', form: 'cluster', members: [] }),
    ]
    state.hosts = [hostFixture()]
    const wrapper = mountView({ dbType: 'mysql' })
    await flushPromises()

    await expandFirstGroup(wrapper)
    await findButton(wrapper, '添加主机成员')!.trigger('click')
    await flushPromises()

    const labels = wrapper.findAllComponents(ElOption).map((item) => item.props('label'))
    expect(labels).toContain('MGR 节点')
    expect(labels).toContain('从库')
    expect(labels).not.toContain('RAC 节点')
    expect(labels).not.toContain('备库 / DG')

    await findButton(wrapper, '添加', true)!.trigger('click')
    await flushPromises()
    expect(assetsApi.addMember).toHaveBeenCalledWith(2, 9, 'mgr_node')
  })

  it('SQL Server Always On 角色为主副本/副本，无添加从库入口', async () => {
    state.groups = [
      groupFixture({
        id: 3,
        name: 'AlwaysOn',
        db_type: 'sqlserver',
        form: 'cluster',
        members: [memberFixture({ role: 'primary', instances: [] })],
      }),
    ]
    state.hosts = [hostFixture({ id: 10, name: 'ms-02', ip: '10.0.0.10' })]
    const wrapper = mountView({ dbType: 'sqlserver' })
    await flushPromises()

    await expandFirstGroup(wrapper)
    expect(findButton(wrapper, '添加从库')).toBeUndefined()

    await findButton(wrapper, '添加主机成员')!.trigger('click')
    await flushPromises()
    const labels = wrapper.findAllComponents(ElOption).map((item) => item.props('label'))
    expect(labels).toContain('主副本')
    expect(labels).toContain('副本')
    expect(labels).not.toContain('MGR 节点')

    await findButton(wrapper, '添加', true)!.trigger('click')
    await flushPromises()
    expect(assetsApi.addMember).toHaveBeenCalledWith(3, 10, 'primary')
  })

  it('MySQL/PostgreSQL MGR 集群提供「添加从库」并预置从库角色', async () => {
    state.groups = [
      groupFixture({
        id: 2,
        name: 'MySQL 集群',
        db_type: 'mysql',
        form: 'cluster',
        members: [memberFixture({ role: 'mgr_node', instances: [] })],
      }),
    ]
    state.hosts = [hostFixture()]
    const mysqlWrapper = mountView({ dbType: 'mysql' })
    await flushPromises()
    await expandFirstGroup(mysqlWrapper)
    const mysqlStandby = findButton(mysqlWrapper, '添加从库')
    expect(mysqlStandby).toBeDefined()
    await mysqlStandby!.trigger('click')
    await flushPromises()
    await findButton(mysqlWrapper, '添加', true)!.trigger('click')
    await flushPromises()
    expect(assetsApi.addMember).toHaveBeenCalledWith(2, 9, 'standby')

    vi.mocked(assetsApi.addMember).mockClear()
    state.groups = [
      groupFixture({
        id: 4,
        name: 'PG 集群',
        db_type: 'postgresql',
        form: 'cluster',
        members: [memberFixture({ role: 'mgr_node', instances: [] })],
      }),
    ]
    const pgWrapper = mountView({ dbType: 'postgresql' })
    await flushPromises()
    await expandFirstGroup(pgWrapper)
    const pgStandby = findButton(pgWrapper, '添加从库')
    expect(pgStandby).toBeDefined()
    await pgStandby!.trigger('click')
    await flushPromises()
    await findButton(pgWrapper, '添加', true)!.trigger('click')
    await flushPromises()
    expect(assetsApi.addMember).toHaveBeenCalledWith(4, 9, 'standby')
  })
})

describe('AssetsView v1.5 编辑实例与架构下拉', () => {
  it('编辑实例面板同时支持添加与移出，移出后保持打开', async () => {
    state.groups = [groupFixture()]
    state.unmanaged = [
      { id: 61, name: 'free-oracle', db_type: 'oracle', environment: 'production' },
    ]
    const confirmSpy = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)
    const wrapper = mountView()
    await flushPromises()
    await expandFirstGroup(wrapper)
    await findButton(wrapper, '编辑实例')!.trigger('click')
    await flushPromises()

    expect(wrapper.text()).toContain('已挂载实例')
    expect(wrapper.text()).toContain('rac1')

    const vm = wrapper.vm as unknown as {
      instanceDialog: { visible: boolean; instanceId: number | null }
    }
    vm.instanceDialog.instanceId = 61
    await nextTick()
    await findButton(wrapper, '添加', true)!.trigger('click')
    await flushPromises()
    expect(assetsApi.mountInstance).toHaveBeenCalledWith(1, 1, 61)

    await findButton(wrapper, '移出', true)!.trigger('click')
    await flushPromises()
    expect(confirmSpy).toHaveBeenCalled()
    expect(assetsApi.unmountInstance).toHaveBeenCalledWith(1, 1, 11)
    expect(vm.instanceDialog.visible).toBe(true)
    confirmSpy.mockRestore()
  })

  it('数据刷新后资产组架构下拉保持展开，不自动收起', async () => {
    state.groups = [groupFixture()]
    const wrapper = mountView()
    await flushPromises()
    await findButton(wrapper, '编辑')!.trigger('click')
    await flushPromises()

    const trigger = wrapper.find('.el-dialog .el-select__wrapper')
    expect(trigger.exists()).toBe(true)
    await trigger.trigger('click')
    await flushPromises()

    const popper = document.querySelector('.el-select__popper') as HTMLElement | null
    expect(popper).toBeTruthy()
    expect(popper!.style.display).not.toBe('none')

    // 模拟配置修改过程中的数据刷新
    await (wrapper.vm as unknown as { load: () => Promise<void> }).load()
    await flushPromises()

    const after = document.querySelector('.el-select__popper') as HTMLElement | null
    expect(after).toBeTruthy()
    expect(after!.style.display).not.toBe('none')
  })
})

describe('AssetsView 资产组全部展开 / 全部收起（v1.6）', () => {
  function delay(ms = 80) {
    return new Promise((resolve) => setTimeout(resolve, ms))
  }
  function visibilities(wrapper: ReturnType<typeof mount>) {
    return wrapper.findAll('[data-test="group-detail"]').map((item) => item.isVisible())
  }

  it('页面加载后所有资产组详情默认展开', async () => {
    state.groups = [
      groupFixture({ id: 1 }),
      groupFixture({ id: 2, name: 'DG 主从组', form: 'master_slave' }),
    ]
    const wrapper = mountView()
    await flushPromises()

    const details = wrapper.findAll('[data-test="group-detail"]')
    expect(details.length).toBe(2)
    expect(visibilities(wrapper)).toEqual([true, true])
  })

  it('点击「全部收起」隐藏所有详情，点击「全部展开」恢复', async () => {
    state.groups = [
      groupFixture({ id: 1 }),
      groupFixture({ id: 2, name: 'DG 主从组', form: 'master_slave' }),
    ]
    const wrapper = mountView()
    await flushPromises()

    await wrapper.find('[data-test="collapse-all"]').trigger('click')
    await nextTick()
    await delay()
    expect(visibilities(wrapper)).toEqual([false, false])

    await wrapper.find('[data-test="expand-all"]').trigger('click')
    await nextTick()
    await delay()
    expect(visibilities(wrapper)).toEqual([true, true])
  })

  it('单独收起某组后，点「全部展开」能恢复', async () => {
    state.groups = [
      groupFixture({ id: 1 }),
      groupFixture({ id: 2, name: 'DG 主从组', form: 'master_slave' }),
    ]
    const wrapper = mountView()
    await flushPromises()

    await wrapper.findAll('[data-test="fold-toggle"]')[0].trigger('click')
    await nextTick()
    await delay()
    expect(visibilities(wrapper)).toEqual([false, true])

    await wrapper.find('[data-test="expand-all"]').trigger('click')
    await nextTick()
    await delay()
    expect(visibilities(wrapper)).toEqual([true, true])
  })

  it('只读用户也能看到两个按钮', async () => {
    state.groups = [groupFixture()]
    const wrapper = mountView({ role: 'viewer' })
    await flushPromises()

    expect(wrapper.find('[data-test="expand-all"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="collapse-all"]').exists()).toBe(true)
  })

  it('增删资产组刷新列表后保持最近一次的展开状态', async () => {
    state.groups = [groupFixture({ id: 1 })]
    const wrapper = mountView()
    await flushPromises()

    await wrapper.find('[data-test="collapse-all"]').trigger('click')
    await nextTick()
    await delay()
    expect(visibilities(wrapper)).toEqual([false])

    // 模拟新增资产组后的列表刷新
    state.groups = [
      groupFixture({ id: 1 }),
      groupFixture({ id: 2, name: '新增组', form: 'standalone' }),
    ]
    await (wrapper.vm as unknown as { load: () => Promise<void> }).load()
    await flushPromises()
    await nextTick()

    expect(visibilities(wrapper)).toEqual([false, false])
  })
})

describe('AssetsView 权限（v1.2）', () => {
  it('管理员可见写操作入口，只读用户不可见', async () => {
    state.groups = [groupFixture()]
    const adminWrapper = mountView({ role: 'admin' })
    await flushPromises()
    await expandFirstGroup(adminWrapper)
    expect(adminWrapper.text()).toContain('新建资产组')
    expect(adminWrapper.text()).toContain('添加主机成员')
    expect(adminWrapper.text()).toContain('添加从库')
    expect(adminWrapper.text()).toContain('编辑实例')
    // v1.5：行内不再提供移出
    expect(adminWrapper.findAll('[data-test="remove-instance"]').length).toBe(0)

    const viewerWrapper = mountView({ role: 'viewer' })
    await flushPromises()
    expect(viewerWrapper.text()).not.toContain('新建资产组')
    // 只读用户的详情区仍可展开查看成员
    await expandFirstGroup(viewerWrapper)
    expect(viewerWrapper.text()).not.toContain('添加主机成员')
    expect(viewerWrapper.text()).not.toContain('编辑实例')
    expect(viewerWrapper.text()).not.toContain('改角色')
  })
})

describe('AssetsView 资产组拖拽排序（v2.1）', () => {
  function dragComponents(wrapper: ReturnType<typeof mount>) {
    return wrapper.findAllComponents({ name: 'draggable' })
  }

  it('四个数据库类型子页均渲染可拖拽容器', async () => {
    const cases: Array<[string, Record<string, unknown>]> = [
      ['oracle', { id: 1, name: 'ora-group', db_type: 'oracle', form: 'cluster' }],
      ['mysql', { id: 2, name: 'my-group', db_type: 'mysql', form: 'cluster' }],
      ['postgresql', { id: 3, name: 'pg-group', db_type: 'postgresql', form: 'cluster' }],
      ['sqlserver', { id: 4, name: 'ms-group', db_type: 'sqlserver', form: 'cluster' }],
    ]
    for (const [dbType, fixture] of cases) {
      state.groups = [groupFixture(fixture)]
      const wrapper = mountView({ dbType })
      await flushPromises()
      expect(wrapper.find('[data-test="group-draggable"]').exists()).toBe(true)
      const components = dragComponents(wrapper)
      expect(components.length).toBe(1)
      expect((components[0].vm as unknown as { $attrs: { disabled: boolean } }).$attrs.disabled).toBe(
        false,
      )
    }
  })

  it('拖拽结束按当前类型与形态提交完整 id 顺序并刷新服务端数据', async () => {
    state.groups = [
      groupFixture({ id: 1, name: 'A' }),
      groupFixture({ id: 2, name: 'B' }),
      groupFixture({ id: 3, name: 'C' }),
    ]
    const wrapper = mountView({ dbType: 'oracle' })
    await flushPromises()
    expect(assetsApi.listGroups).toHaveBeenCalledTimes(1)

    const comp = dragComponents(wrapper)[0]
    comp.vm.$emit('start')
    comp.vm.$emit('end', { oldIndex: 0, newIndex: 2 })
    await flushPromises()

    expect(assetsApi.reorderGroups).toHaveBeenCalledWith('oracle', 'cluster', [2, 3, 1])
    expect(assetsApi.listGroups).toHaveBeenCalledTimes(2)
  })

  it('保存失败时提示并回滚为服务端顺序', async () => {
    state.groups = [
      groupFixture({ id: 1, name: 'A' }),
      groupFixture({ id: 2, name: 'B' }),
    ]
    const errorSpy = vi.spyOn(ElMessage, 'error')
    vi.mocked(assetsApi.reorderGroups).mockRejectedValueOnce(new Error('网络错误'))
    const wrapper = mountView()
    await flushPromises()

    const comp = dragComponents(wrapper)[0]
    comp.vm.$emit('start')
    comp.vm.$emit('end', { oldIndex: 0, newIndex: 1 })
    await flushPromises()

    expect(assetsApi.reorderGroups).toHaveBeenCalledWith('oracle', 'cluster', [2, 1])
    expect(errorSpy).toHaveBeenCalled()
    // 初次加载 + 失败后回滚刷新
    expect(assetsApi.listGroups).toHaveBeenCalledTimes(2)
    errorSpy.mockRestore()
  })

  it('只读用户拖拽禁用并给出提示', async () => {
    state.groups = [
      groupFixture({ id: 1, name: 'A' }),
      groupFixture({ id: 2, name: 'B' }),
    ]
    const wrapper = mountView({ role: 'viewer' })
    await flushPromises()

    const comp = dragComponents(wrapper)[0]
    expect((comp.vm as unknown as { $attrs: { disabled: boolean } }).$attrs.disabled).toBe(true)
    expect(wrapper.text()).toContain('仅管理员可调整顺序')
  })

  it('RAC 集群与主从分区各自独立拖拽', async () => {
    state.groups = [
      groupFixture({ id: 1, name: 'RAC-A', form: 'cluster' }),
      groupFixture({ id: 2, name: 'RAC-B', form: 'cluster', members: [] }),
      groupFixture({ id: 3, name: 'DG-A', form: 'master_slave', members: [] }),
      groupFixture({ id: 4, name: 'DG-B', form: 'master_slave', members: [] }),
    ]
    const wrapper = mountView({ dbType: 'oracle' })
    await flushPromises()

    const masterSlave = dragComponents(wrapper).find(
      (item) => item.attributes('data-form') === 'master_slave',
    )
    expect(masterSlave).toBeDefined()
    masterSlave!.vm.$emit('start')
    masterSlave!.vm.$emit('end', { oldIndex: 0, newIndex: 1 })
    await flushPromises()

    expect(assetsApi.reorderGroups).toHaveBeenCalledWith('oracle', 'master_slave', [4, 3])
  })
})

describe('AssetsView 数据库类型文本展示（v2.1-E2）', () => {
  const cases: Array<[string, string]> = [
    ['oracle', 'Oracle'],
    ['mysql', 'MySQL'],
    ['postgresql', 'PostgreSQL'],
    ['sqlserver', 'SQL Server'],
  ]

  it('新建资产组弹窗对四种类型均完整展示且不换行', async () => {
    for (const [dbType, label] of cases) {
      const wrapper = mountView({ dbType })
      await flushPromises()
      await findButton(wrapper, '新建资产组')!.trigger('click')
      await flushPromises()

      const node = wrapper.find('[data-test="group-db-type-fixed"]')
      expect(node.text()).toBe(label)
      expect(node.classes()).toContain('db-type-text')
      // 标签列宽需容纳「数据库类型」及必填星号，避免标签文字换行
      expect(wrapper.findComponent(ElForm).props('labelWidth')).toBe('100px')
      wrapper.unmount()
    }
  })

  it('资产组卡片上的类型标签完整展示且带不换行样式类', async () => {
    state.groups = [groupFixture({ id: 1, db_type: 'sqlserver', form: 'cluster' })]
    const wrapper = mountView({ dbType: 'sqlserver' })
    await flushPromises()

    const tag = wrapper.find('[data-test="group-db-type-tag"]')
    expect(tag.text()).toBe('SQL Server')
    expect(tag.classes()).toContain('db-type-text')
  })
})

describe('AssetsView 自定义录入实例（v2.1-E3）', () => {
  const customFixture = {
    id: 5,
    group_id: 1,
    name: 'legacy-ora-01',
    db_type: 'oracle',
    host: '10.0.9.9',
    port: 1521,
    database_name: 'LEGACY',
  }

  async function openInstanceDialog(wrapper: ReturnType<typeof mount>) {
    await expandFirstGroup(wrapper)
    await findButton(wrapper, '编辑实例')!.trigger('click')
    await flushPromises()
  }

  it('编辑实例面板保留未纳管选择并提供手动录入入口', async () => {
    state.groups = [groupFixture()]
    state.unmanaged = [
      { id: 61, name: 'free-oracle', db_type: 'oracle', environment: 'production' },
    ]
    const wrapper = mountView()
    await flushPromises()
    await openInstanceDialog(wrapper)

    expect(wrapper.find('[data-test="instance-add-mode"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('从未纳管实例选择')
    expect(wrapper.text()).toContain('手动录入')
    // 默认仍为未纳管实例选择
    expect(wrapper.find('[data-test="mount-instance-select"]').exists()).toBe(true)
  })

  it('手动录入提交正确的请求体后刷新资产组', async () => {
    state.groups = [groupFixture()]
    const wrapper = mountView()
    await flushPromises()
    await openInstanceDialog(wrapper)

    ;(wrapper.vm as unknown as { instanceDialog: { mode: string } }).instanceDialog.mode =
      'manual'
    await nextTick()
    expect(wrapper.find('[data-test="custom-db-type"]').text()).toBe('Oracle')

    await wrapper.find('[data-test="custom-name"]').setValue('legacy-ora-01')
    await wrapper.find('[data-test="custom-host"]').setValue('10.0.9.9')
    await wrapper.find('[data-test="custom-database"]').setValue('LEGACY')
    await findButton(wrapper, '添加', true)!.trigger('click')
    await flushPromises()

    expect(assetsApi.createCustomInstance).toHaveBeenCalledWith(1, {
      name: 'legacy-ora-01',
      db_type: 'oracle',
      host: '10.0.9.9',
      port: 1521,
      database_name: 'LEGACY',
    })
    expect(assetsApi.listGroups).toHaveBeenCalledTimes(2)
  })

  it('自定义实例缺少名称或主机时拦截提交', async () => {
    state.groups = [groupFixture()]
    const wrapper = mountView()
    await flushPromises()
    await openInstanceDialog(wrapper)
    ;(wrapper.vm as unknown as { instanceDialog: { mode: string } }).instanceDialog.mode =
      'manual'
    await nextTick()

    const warnSpy = vi.spyOn(ElMessage, 'warning')
    await findButton(wrapper, '添加', true)!.trigger('click')
    await flushPromises()

    expect(assetsApi.createCustomInstance).not.toHaveBeenCalled()
    expect(warnSpy).toHaveBeenCalled()
    warnSpy.mockRestore()
  })

  it('资产组卡片展示自定义实例标签，可编辑与移除', async () => {
    state.groups = [groupFixture({ custom_instances: [{ ...customFixture }] })]
    const wrapper = mountView()
    await flushPromises()

    const row = wrapper.find('[data-test="custom-instance-row"]')
    expect(row.exists()).toBe(true)
    expect(row.text()).toContain('自定义')
    expect(row.text()).toContain('legacy-ora-01')
    expect(row.text()).toContain('10.0.9.9:1521')

    await row.find('[data-test="edit-custom"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-test="custom-edit-dialog"]').exists()).toBe(true)

    const nameInput = wrapper.find('[data-test="custom-edit-name"]')
    expect((nameInput.element as HTMLInputElement).value).toBe('legacy-ora-01')
    await nameInput.setValue('legacy-ora-02')
    await findButton(wrapper, '保存', true)!.trigger('click')
    await flushPromises()

    expect(assetsApi.updateCustomInstance).toHaveBeenCalledWith(1, 5, {
      name: 'legacy-ora-02',
      host: '10.0.9.9',
      port: 1521,
      database_name: 'LEGACY',
    })

    const confirmSpy = vi
      .spyOn(ElMessageBox, 'confirm')
      .mockResolvedValue('confirm' as never)
    await wrapper.find('[data-test="remove-custom"]').trigger('click')
    await flushPromises()
    expect(assetsApi.removeCustomInstance).toHaveBeenCalledWith(1, 5)
    confirmSpy.mockRestore()
  })

  it('只读用户可查看自定义实例但无录入/编辑/移除入口', async () => {
    state.groups = [groupFixture({ custom_instances: [{ ...customFixture }] })]
    const wrapper = mountView({ role: 'viewer' })
    await flushPromises()

    expect(wrapper.find('[data-test="custom-instance-row"]').text()).toContain('legacy-ora-01')
    expect(wrapper.find('[data-test="edit-custom"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="remove-custom"]').exists()).toBe(false)
    expect(findButton(wrapper, '编辑实例')).toBeUndefined()
  })
})
