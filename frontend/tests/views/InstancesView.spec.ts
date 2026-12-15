import { afterEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElInput, ElInputNumber, ElOption, ElSelect, ElSwitch, ElTableColumn } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import InstancesView from '@/views/InstancesView.vue'
import { useAuthStore } from '@/stores/auth'

const state = vi.hoisted(() => ({
  rows: [] as Record<string, unknown>[],
  created: [] as Record<string, unknown>[],
  updated: [] as Record<string, unknown>[],
}))

vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))

vi.mock('@/api/instances', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/instances')>()
  return {
    ...actual,
    instancesApi: {
      list: vi.fn(async () => ({ data: [...state.rows] })),
      get: vi.fn(),
      create: vi.fn(async (payload: Record<string, unknown>) => {
        state.created.push(payload)
        return { data: { id: 100, ...payload } }
      }),
      update: vi.fn(async (id: number, payload: Record<string, unknown>) => {
        state.updated.push({ id, ...payload })
        return { data: { id, ...payload } }
      }),
      remove: vi.fn(),
      setEnabled: vi.fn(),
      testConnection: vi.fn(),
      testSaved: vi.fn(),
      collect: vi.fn(),
    },
  }
})

const mountedWrappers: ReturnType<typeof mount>[] = []

function mountView(
  options: { role?: 'admin' | 'viewer'; dbType?: string } = {},
) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.token = 'test-token'
  auth.username = 'tester'
  auth.role = options.role ?? 'admin'

  const wrapper = mount(InstancesView, {
    props: { dbType: (options.dbType ?? 'oracle') as never },
    global: { plugins: [ElementPlus, pinia] },
    attachTo: document.body,
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

async function clickButton(wrapper: ReturnType<typeof mount>, text: string) {
  const button = wrapper.findAll('button').find((item) => item.text().includes(text))
  expect(button, `未找到按钮：${text}`).toBeTruthy()
  await button!.trigger('click')
  await flushPromises()
  await nextTick()
}

function currentPort(wrapper: ReturnType<typeof mount>) {
  return wrapper.findAllComponents(ElInputNumber)[0].props('modelValue')
}

/** 按占位符定位表单项（下拉框内部也有 ElInput，不能按下标取） */
function inputByPlaceholder(wrapper: ReturnType<typeof mount>, keyword: string) {
  const input = wrapper
    .findAllComponents(ElInput)
    .find((item) => String(item.props('placeholder') ?? '').includes(keyword))
  expect(input, `未找到输入框：${keyword}`).toBeTruthy()
  return input!
}

async function fillForm(
  wrapper: ReturnType<typeof mount>,
  values: Record<string, string>,
) {
  for (const [keyword, value] of Object.entries(values)) {
    const input = inputByPlaceholder(wrapper, keyword)
    input.vm.$emit('update:modelValue', value)
    await nextTick()
  }
}

afterEach(() => {
  while (mountedWrappers.length > 0) mountedWrappers.pop()?.unmount()
  document.body.innerHTML = ''
  state.rows = []
  state.created = []
  state.updated = []
})

const rows = [
  {
    id: 1,
    name: 'prod-pg-sh01',
    db_type: 'postgresql',
    host: '10.0.0.11',
    port: 5432,
    database_name: 'dbops',
    username: 'reader',
    business_system: '日志平台',
    environment: 'production',
    enabled: true,
  },
  {
    id: 2,
    name: 'prod-mysql',
    db_type: 'mysql',
    host: '10.0.0.12',
    port: 3306,
    database_name: 'shop',
    username: 'reader',
    business_system: '订单中心',
    environment: 'production',
    enabled: true,
  },
  {
    id: 3,
    name: 'ora-core',
    db_type: 'oracle',
    host: '192.168.123.26',
    port: 1521,
    database_name: 'ORCL',
    username: 'reader',
    business_system: '核心交易',
    environment: 'test',
    enabled: true,
  },
  {
    id: 4,
    name: 'ora-report',
    db_type: 'oracle',
    host: '10.0.1.50',
    port: 1521,
    database_name: 'REPORT',
    username: 'reader',
    business_system: '报表平台',
    environment: 'production',
    enabled: true,
  },
]

describe('InstancesView 类型子页（v1.2）', () => {
  async function mountWithRows(dbType: string) {
    state.rows = rows.map((row) => ({ ...row }))
    const wrapper = mountView({ dbType })
    await flushPromises()
    return wrapper
  }

  function visibleNames(wrapper: ReturnType<typeof mount>): string[] {
    return wrapper.findAll('.el-table__row').map((row) => row.text())
  }

  async function setKeyword(wrapper: ReturnType<typeof mount>, value: string) {
    const input = inputByPlaceholder(wrapper, '搜索实例名')
    input.vm.$emit('update:modelValue', value)
    await nextTick()
  }

  async function setEnvFilter(wrapper: ReturnType<typeof mount>, value: string) {
    const select = wrapper
      .findAllComponents(ElSelect)
      .find((item) => item.props('placeholder') === '全部环境')
    expect(select, '未找到环境筛选下拉').toBeTruthy()
    select!.vm.$emit('update:modelValue', value)
    await nextTick()
  }

  it('每个子页只展示本类型实例', async () => {
    const ora = await mountWithRows('oracle')
    expect(visibleNames(ora)).toHaveLength(2)

    const mysql = await mountWithRows('mysql')
    expect(visibleNames(mysql)).toHaveLength(1)
    expect(visibleNames(mysql)[0]).toContain('prod-mysql')

    const pg = await mountWithRows('postgresql')
    expect(visibleNames(pg)).toHaveLength(1)

    const mssql = await mountWithRows('sqlserver')
    expect(visibleNames(mssql)).toHaveLength(0)
  })

  it('类型筛选下拉已移除（类型固定由子页承担），环境筛选保留', async () => {
    const wrapper = await mountWithRows('oracle')
    const placeholders = wrapper.findAllComponents(ElSelect).map((item) => item.props('placeholder'))
    expect(placeholders).not.toContain('全部类型')
    expect(placeholders).toContain('全部环境')
  })

  it('按实例名 / IP / 数据库名 / 业务系统四个维度模糊搜索', async () => {
    const wrapper = await mountWithRows('oracle')

    await setKeyword(wrapper, 'ora-c')
    expect(visibleNames(wrapper)).toHaveLength(1)
    expect(visibleNames(wrapper)[0]).toContain('ora-core')

    await setKeyword(wrapper, '192.168')
    expect(visibleNames(wrapper)).toHaveLength(1)

    await setKeyword(wrapper, 'report')
    expect(visibleNames(wrapper)).toHaveLength(1)
    expect(visibleNames(wrapper)[0]).toContain('ora-report')

    await setKeyword(wrapper, '核心交易')
    expect(visibleNames(wrapper)).toHaveLength(1)
    expect(visibleNames(wrapper)[0]).toContain('ora-core')
  })

  it('搜索与环境筛选叠加，清空后恢复本类型全量', async () => {
    const wrapper = await mountWithRows('oracle')

    await setEnvFilter(wrapper, 'test')
    expect(visibleNames(wrapper)).toHaveLength(1)

    await setKeyword(wrapper, '报表')
    expect(visibleNames(wrapper)).toHaveLength(0)

    await clickButton(wrapper, '清空筛选')
    expect(visibleNames(wrapper)).toHaveLength(2)
  })

  it('无命中时展示空态提示', async () => {
    const wrapper = await mountWithRows('oracle')
    await setKeyword(wrapper, 'not-exist-instance')

    expect(visibleNames(wrapper)).toHaveLength(0)
    expect(wrapper.text()).toContain('没有匹配的实例')
  })
})

describe('InstancesView 新增表单（v1.2）', () => {
  it('新增默认使用当前子页类型与默认端口', async () => {
    const wrapper = mountView({ dbType: 'oracle' })
    await flushPromises()
    await clickButton(wrapper, '新增实例')

    expect(currentPort(wrapper)).toBe(1521)

    const mysql = mountView({ dbType: 'mysql' })
    await flushPromises()
    await clickButton(mysql, '新增实例')
    expect(currentPort(mysql)).toBe(3306)
  })

  it('表单包含业务系统与备注输入项，类型选择锁定', async () => {
    const wrapper = mountView({ dbType: 'oracle' })
    await flushPromises()
    await clickButton(wrapper, '新增实例')

    expect(wrapper.text()).toContain('业务系统')
    expect(wrapper.text()).toContain('备注')

    const typeSelect = wrapper
      .findAllComponents(ElSelect)
      .find((item) => item.props('placeholder') === undefined)
    expect(typeSelect).toBeTruthy()
    expect(typeSelect!.props('disabled')).toBe(true)
    expect(typeSelect!.props('modelValue')).toBe('oracle')
  })

  it('数据库名为空时拦截提交', async () => {
    const wrapper = mountView({ dbType: 'oracle' })
    await flushPromises()
    await clickButton(wrapper, '新增实例')

    await fillForm(wrapper, {
      '如 prod-pg': 'new-inst',
      '只读监控账号': 'system',
      '必填，数据库密码': 'secret',
    })

    await clickButton(wrapper, '保存')
    expect(state.created).toHaveLength(0)
  })

  it('密码为空时拦截提交', async () => {
    const wrapper = mountView({ dbType: 'oracle' })
    await flushPromises()
    await clickButton(wrapper, '新增实例')

    await fillForm(wrapper, {
      '如 prod-pg': 'new-inst',
      '必填，如 ORCL': 'ORCL',
      '只读监控账号': 'system',
    })

    await clickButton(wrapper, '保存')
    expect(state.created).toHaveLength(0)
  })

  it('填写完整后提交，携带业务系统与备注且类型固定为子页类型', async () => {
    const wrapper = mountView({ dbType: 'oracle' })
    await flushPromises()
    await clickButton(wrapper, '新增实例')

    await fillForm(wrapper, {
      '如 prod-pg': 'new-inst',
      '10.0.0.10': '10.0.0.20',
      '必填，如 ORCL': 'ORCL',
      '只读监控账号': 'system',
      '必填，数据库密码': 'secret',
      '可选，如 订单中心': '订单中心',
      '可选，补充说明': '核心库，变更需审批',
    })

    await clickButton(wrapper, '保存')
    await flushPromises()

    expect(state.created).toHaveLength(1)
    const payload = state.created[0]
    expect(payload.db_type).toBe('oracle')
    expect(payload.database_name).toBe('ORCL')
    expect(payload.business_system).toBe('订单中心')
    expect(payload.remark).toBe('核心库，变更需审批')
  })
})

describe('InstancesView 环境枚举收敛（V3）', () => {
  async function mountWith(list: Record<string, unknown>[]) {
    state.rows = list.map((row) => ({ ...row }))
    const wrapper = mountView({ dbType: 'mysql' })
    await flushPromises()
    return wrapper
  }

  function envSelect(wrapper: ReturnType<typeof mount>) {
    return wrapper
      .findAllComponents(ElSelect)
      .find((item) => item.props('placeholder') === '全部环境')
  }

  it('环境下拉仅保留生产/测试两项', async () => {
    const wrapper = await mountWith([])
    const select = envSelect(wrapper)
    expect(select).toBeTruthy()

    const labels = select!
      .findAllComponents(ElOption)
      .map((item) => item.props('label'))
    expect(labels).toEqual(['全部环境', '生产环境', '测试环境'])
    expect(labels).not.toContain('预发')
    expect(labels).not.toContain('开发')
  })

  it('存量非生产/测试环境实例展示需调整提示', async () => {
    const wrapper = await mountWith([
      {
        id: 9,
        name: 'legacy-dev',
        db_type: 'mysql',
        host: '10.0.0.9',
        port: 3306,
        database_name: 'app',
        username: 'reader',
        environment: 'development',
        environment_deprecated: true,
        enabled: true,
      },
    ])

    expect(wrapper.text()).toContain('需调整')
    expect(wrapper.text()).toContain('development')
  })

  it('编辑存量实例时提示原环境值并默认选生产', async () => {
    const wrapper = await mountWith([
      {
        id: 9,
        name: 'legacy-dev',
        db_type: 'mysql',
        host: '10.0.0.9',
        port: 3306,
        database_name: 'app',
        username: 'reader',
        environment: 'development',
        environment_deprecated: true,
        enabled: true,
      },
    ])

    await clickButton(wrapper, '编辑')
    expect(wrapper.text()).toContain('原环境值「development」已不再支持')
  })

  it('实例表单不再登记所属主机与 License（统一在资产管理中挂载）', async () => {
    const wrapper = await mountWith([
      {
        id: 5,
        name: 'prod-mysql',
        db_type: 'mysql',
        host: '10.0.0.11',
        port: 3306,
        database_name: 'shop',
        username: 'reader',
        environment: 'production',
        environment_deprecated: false,
        enabled: true,
      },
    ])

    await clickButton(wrapper, '编辑')
    expect(wrapper.text()).not.toContain('所属主机')
    expect(wrapper.text()).not.toContain('License 数量')
  })
})

describe('InstancesView 只读用户界面权限', () => {
  const row = {
    id: 1,
    name: 'prod-ora-sh01',
    db_type: 'oracle',
    host: '10.0.0.11',
    port: 1521,
    database_name: 'ORCL',
    username: 'reader',
    environment: 'production',
    enabled: true,
  }

  it('只读用户看不到新增、编辑、删除、立即采集入口', async () => {
    state.rows = [{ ...row }]
    const wrapper = mountView({ role: 'viewer', dbType: 'oracle' })
    await flushPromises()

    expect(wrapper.text()).not.toContain('新增实例')
    expect(wrapper.text()).not.toContain('立即采集')
    expect(wrapper.text()).not.toContain('编辑')
    expect(wrapper.text()).not.toContain('删除')
    // 采集开关退化为状态标签
    expect(wrapper.text()).toContain('已启用')
    expect(wrapper.findAllComponents(ElSwitch)).toHaveLength(0)
  })

  it('管理员可见新增与行内操作入口', async () => {
    state.rows = [{ ...row }]
    const wrapper = mountView({ role: 'admin', dbType: 'oracle' })
    await flushPromises()

    expect(wrapper.text()).toContain('新增实例')
    expect(wrapper.text()).toContain('立即采集')
    expect(wrapper.text()).toContain('编辑')
    expect(wrapper.text()).toContain('删除')
    expect(wrapper.findAllComponents(ElSwitch).length).toBeGreaterThan(0)
  })
})

describe('InstancesView 操作列通栏（v1.4）', () => {
  const row = {
    id: 1,
    name: 'prod-ora-sh01',
    db_type: 'oracle',
    host: '10.0.0.11',
    port: 1521,
    database_name: 'ORCL',
    username: 'reader',
    environment: 'production',
    enabled: true,
  }

  it('操作列拓宽至 340，按钮一行排开不换行', async () => {
    state.rows = [{ ...row }]
    const wrapper = mountView({ role: 'admin', dbType: 'oracle' })
    await flushPromises()

    const opCol = wrapper.find('.op-col')
    expect(opCol.exists()).toBe(true)
    // 操作列拓宽为 340，容纳 5 按钮一行
    const opColumn = wrapper.findAllComponents(ElTableColumn).find((column) => {
      const props = column.props() as Record<string, unknown>
      return props.label === '操作'
    })
    expect(opColumn, '未找到操作列').toBeTruthy()
    expect(String((opColumn!.props() as Record<string, unknown>).width)).toBe('340')

    // 管理员 5 个操作在同一通栏容器内
    expect(opCol.text()).toContain('详情')
    expect(opCol.text()).toContain('测试连接')
    expect(opCol.text()).toContain('立即采集')
    expect(opCol.text()).toContain('编辑')
    expect(opCol.text()).toContain('删除')
  })
})

describe('InstancesView 数据库类型文本展示（v2.1-E2）', () => {
  it('类型列展示完整类型名称且使用不换行样式类', async () => {
    state.rows = rows.map((row) => ({ ...row }))
    const wrapper = mountView({ dbType: 'postgresql' })
    await flushPromises()

    const cells = wrapper.findAll('[data-test="instance-db-type"]')
    expect(cells).toHaveLength(1)
    expect(cells[0].text()).toBe('PostgreSQL')
    expect(cells[0].classes()).toContain('db-type-text')
  })
})
