import { afterEach, describe, expect, it } from 'vitest'
import { defineComponent, nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import AssetGroupCard from '@/components/AssetGroupCard.vue'

const mountedWrappers: ReturnType<typeof mount>[] = []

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
        business_system: '核心交易系统',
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
    remark: '承载核心交易',
    member_count: 2,
    cpu_cores_total: 48,
    memory_gb_total: 320,
    license_total: 3,
    members: [
      memberFixture(),
      memberFixture({
        member_id: 2,
        host_id: 2,
        host_name: 'dg-02',
        host_ip: '10.0.0.12',
        cpu_cores: 16,
        memory_gb: 64,
        license_count: 1,
        role: 'standby',
        instances: [],
      }),
    ],
    ...overrides,
  }
}

function mountCard(group = groupFixture(), isAdmin = true, expanded = true) {
  const wrapper = mount(AssetGroupCard, {
    props: { group: group as never, isAdmin, expanded },
    global: {
      plugins: [ElementPlus],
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

function findButton(wrapper: ReturnType<typeof mount>, text: string) {
  return wrapper.findAll('button').find((item) => item.text().includes(text))
}

afterEach(() => {
  while (mountedWrappers.length > 0) mountedWrappers.pop()?.unmount()
  document.body.innerHTML = ''
})

describe('AssetGroupCard 行式列表（v1.2）', () => {
  it('主行展示组名、类型、架构、主机数与 License，默认展开', () => {
    const wrapper = mountCard()

    const text = wrapper.text()
    expect(text).toContain('核心 RAC 集群')
    expect(text).toContain('Oracle')
    expect(text).toContain('RAC 集群')
    expect(text).toContain('2 台主机')
    expect(text).toContain('License 3')
    expect(wrapper.find('[data-test="fold-toggle"]').attributes('aria-expanded')).toBe('true')
    expect(wrapper.find('[data-test="group-detail"]').isVisible()).toBe(true)
  })

  it('详情：成员表为「实例」「业务系统」列，主机一行不重复', async () => {
    const wrapper = mountCard()

    const detail = wrapper.find('[data-test="group-detail"]')
    expect(detail.isVisible()).toBe(true)
    expect(detail.text()).toContain('组备注：承载核心交易')

    const headers = wrapper.findAll('[data-test="member-table"] th').map((th) => th.text())
    expect(headers).toContain('实例')
    expect(headers).toContain('业务系统')
    expect(headers).not.toContain('挂载实例')

    // 主机粒度：两台主机两行（多实例不增行）
    const rows = wrapper.findAll('[data-test="member-host"]')
    expect(rows.length).toBe(2)
    expect(rows[0].text()).toContain('ora-01')
    expect(rows[0].text()).toContain('10.0.0.11')
    expect(rows[0].text()).toContain('RAC 节点')
    expect(rows[0].text()).toContain('32')
    expect(rows[0].text()).toContain('256')
    expect(rows[0].text()).toContain('rac1')
    expect(rows[0].find('[data-test="member-business-system"]').text()).toBe('核心交易系统')
    // 无实例主机：实例/业务系统留空
    expect(rows[1].text()).toContain('备库 / DG')
    expect(rows[1].find('[data-test="instance-empty"]').exists()).toBe(true)
    expect(rows[1].find('[data-test="member-business-system"]').text()).toBe('—')

    const link = wrapper.find('[data-test="member-instance"]')
    expect(link.attributes('href')).toBe('/instances/11')

    // 受控折叠：点击只派发事件，由父组件决定是否收起
    await wrapper.find('[data-test="fold-toggle"]').trigger('click')
    expect(wrapper.emitted('update:expanded')?.[0]).toEqual([false])
    await wrapper.setProps({ expanded: false })
    await nextTick()
    expect(wrapper.find('[data-test="group-detail"]').isVisible()).toBe(false)
  })

  it('多实例主机仍为一行：实例/业务系统在单元格内纵向堆叠并一一对应', async () => {
    const wrapper = mountCard(
      groupFixture({
        members: [
          memberFixture({
            instances: [
              memberFixture().instances[0],
              {
                instance_id: 12,
                instance_name: 'rac2',
                db_type: 'oracle',
                environment: 'production',
                environment_deprecated: false,
                business_system: null,
              },
            ],
          }),
        ],
      }),
    )
    // 严格禁止新增行：一台主机只有一行
    const rows = wrapper.findAll('[data-test="member-host"]')
    expect(rows.length).toBe(1)
    expect(rows[0].find('.host-name').text()).toBe('ora-01')
    // 主机字段只出现一次
    expect(rows[0].findAll('.host-name')).toHaveLength(1)

    const links = rows[0].findAll('[data-test="member-instance"]')
    expect(links.map((item) => item.text())).toEqual(['rac1', 'rac2'])
    const bizValues = rows[0]
      .find('[data-test="member-business-system"]')
      .findAll('.stack-row')
      .map((item) => item.text())
    expect(bizValues).toEqual(['核心交易系统', '—'])
    // v1.5：实例行末不再有「移出」，入口统一为「编辑实例」
    expect(rows[0].findAll('[data-test="remove-instance"]')).toHaveLength(0)
    expect(rows[0].findAll('[data-test="edit-instance"]')).toHaveLength(1)
  })

  it('多行可同时展开，互不影响', async () => {
    const Host = defineComponent({
      components: { AssetGroupCard },
      data() {
        return {
          groups: [groupFixture(), groupFixture({ id: 2, name: '另一个集群' })],
          expandedMap: {} as Record<number, boolean>,
        }
      },
      methods: {
        isExpanded(id: number): boolean {
          return this.expandedMap[id] ?? true
        },
        setExpanded(id: number, value: boolean): void {
          this.expandedMap[id] = value
        },
      },
      template: `
        <div>
          <AssetGroupCard
            v-for="group in groups"
            :key="group.id"
            :group="group"
            :is-admin="true"
            :expanded="isExpanded(group.id)"
            @update:expanded="(v) => setExpanded(group.id, v)"
          />
        </div>
      `,
    })
    const wrapper = mount(Host, {
      global: {
        plugins: [ElementPlus],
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
    await flushPromises()

    const details = wrapper.findAll('[data-test="group-detail"]')
    expect(details.length).toBe(2)
    expect(details[0].isVisible()).toBe(true)
    expect(details[1].isVisible()).toBe(true)

    // 收起第一个，第二个不受影响
    await wrapper.findAll('[data-test="fold-toggle"]')[0].trigger('click')
    await nextTick()
    const after = wrapper.findAll('[data-test="group-detail"]')
    expect(after[0].isVisible()).toBe(false)
    expect(after[1].isVisible()).toBe(true)
  })

  it('受控：父组件把 expanded 设为 false 时收起', async () => {
    const wrapper = mountCard()
    expect(wrapper.find('[data-test="group-detail"]').isVisible()).toBe(true)

    await wrapper.setProps({ expanded: false })
    await nextTick()

    expect(wrapper.find('[data-test="fold-toggle"]').attributes('aria-expanded')).toBe('false')
    expect(wrapper.find('[data-test="group-detail"]').isVisible()).toBe(false)
  })

  it('Oracle RAC / MySQL MGR / PG MGR 集群提供「添加从库」；SQL Server 与主从组不提供', async () => {
    const clusterWrapper = mountCard()
    await clusterWrapper.find('[data-test="add-standby"]').trigger('click')
    expect(clusterWrapper.emitted('add-standby')).toHaveLength(1)

    for (const dbType of ['mysql', 'postgresql'] as const) {
      const wrapper = mountCard(groupFixture({ id: 2, db_type: dbType }))
      expect(wrapper.find('[data-test="add-standby"]').exists()).toBe(true)
    }

    const mssqlWrapper = mountCard(groupFixture({ id: 4, db_type: 'sqlserver' }))
    expect(mssqlWrapper.find('[data-test="add-standby"]').exists()).toBe(false)

    const masterWrapper = mountCard(groupFixture({ id: 3, form: 'master_slave' }))
    expect(masterWrapper.find('[data-test="add-standby"]').exists()).toBe(false)

    const standaloneWrapper = mountCard(groupFixture({ id: 5, form: 'standalone' }))
    expect(standaloneWrapper.find('[data-test="add-standby"]').exists()).toBe(false)
  })

  it('管理员操作按钮派发对应事件，只读用户无写操作入口', async () => {
    const wrapper = mountCard()

    await findButton(wrapper, '编辑')!.trigger('click')
    await findButton(wrapper, '删除')!.trigger('click')
    await findButton(wrapper, '添加主机成员')!.trigger('click')
    await findButton(wrapper, '编辑实例')!.trigger('click')
    await findButton(wrapper, '改角色')!.trigger('click')
    await findButton(wrapper, '编辑主机')!.trigger('click')
    await findButton(wrapper, '移除成员')!.trigger('click')

    expect(wrapper.emitted('edit')).toHaveLength(1)
    expect(wrapper.emitted('remove')).toHaveLength(1)
    expect(wrapper.emitted('add-member')).toHaveLength(1)
    expect(wrapper.emitted('edit-instance')).toHaveLength(1)
    expect(wrapper.emitted('edit-member-role')).toHaveLength(1)
    expect(wrapper.emitted('edit-host')).toHaveLength(1)
    expect(wrapper.emitted('remove-member')).toHaveLength(1)

    const viewerWrapper = mountCard(groupFixture(), false)
    const viewerText = viewerWrapper.text()
    expect(viewerText).not.toContain('编辑主机')
    expect(viewerText).not.toContain('添加从库')
    expect(viewerText).not.toContain('添加主机成员')
    expect(viewerWrapper.find('[data-test="edit-instance"]').exists()).toBe(false)
  })

  it('数据库类型标签完整展示且统一使用不换行样式类（v2.1-E2）', () => {
    const cases: Array<[string, string]> = [
      ['oracle', 'Oracle'],
      ['mysql', 'MySQL'],
      ['postgresql', 'PostgreSQL'],
      ['sqlserver', 'SQL Server'],
    ]
    for (const [dbType, label] of cases) {
      const wrapper = mountCard(groupFixture({ id: 9, db_type: dbType }))
      const tag = wrapper.find('[data-test="group-db-type-tag"]')
      expect(tag.text()).toBe(label)
      expect(tag.classes()).toContain('db-type-text')
    }
  })
})
