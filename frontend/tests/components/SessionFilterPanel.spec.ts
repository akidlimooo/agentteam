import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import ElementPlus, { ElOption, ElSelect, ElSwitch } from 'element-plus'
import SessionFilterPanel, {
  type SessionFilterValues,
} from '@/components/SessionFilterPanel.vue'

const EMPTY: SessionFilterValues = {
  db_user: '',
  client_addr: '',
  database_name: '',
  active_only: false,
  wait_event: '',
  wait_class: '',
  sql_keyword: '',
}

function mountPanel(modelValue: SessionFilterValues = { ...EMPTY }) {
  return mount(SessionFilterPanel, {
    props: {
      modelValue,
      waitEventOptions: [
        { event_name: 'ClientRead', wait_class: 'NETWORK', samples: 6 },
        { event_name: 'db file sequential read', wait_class: 'IO', samples: 3 },
      ],
    },
    global: { plugins: [ElementPlus] },
  })
}

describe('会话筛选面板', () => {
  it('渲染六个文本/下拉字段、活跃开关与操作按钮', () => {
    const wrapper = mountPanel()
    for (const key of [
      'filter-db-user',
      'filter-client-addr',
      'filter-database-name',
      'filter-active-only',
      'filter-wait-event',
      'filter-wait-class',
      'filter-sql-keyword',
    ]) {
      expect(wrapper.find(`[data-test="${key}"]`).exists(), key).toBe(true)
    }
    expect(wrapper.find('[data-test="filter-status"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="session-filter-apply"]').exists()).toBe(true)
    expect(wrapper.find('[data-test="session-filter-reset"]').exists()).toBe(true)
  })

  it('等待事件下拉使用传入的选项', () => {
    const wrapper = mountPanel()
    const select = wrapper.findAllComponents(ElSelect)[0]
    const labels = select
      .findAllComponents(ElOption)
      .map((item) => item.props('label'))
    expect(labels).toEqual(['ClientRead', 'db file sequential read'])
  })

  it('点击筛选携带全部条件与活跃开关', async () => {
    const wrapper = mountPanel()
    await wrapper.find('[data-test="filter-db-user"]').setValue('app')
    await wrapper.find('[data-test="filter-client-addr"]').setValue('10.0.0.1')
    await wrapper.find('[data-test="filter-database-name"]').setValue('orders')
    wrapper.findComponent(ElSwitch).vm.$emit('update:modelValue', true)
    await wrapper.find('[data-test="filter-sql-keyword"]').setValue('FROM t')

    const selects = wrapper.findAllComponents(ElSelect)
    await selects[0].vm.$emit('update:modelValue', 'ClientRead')
    await selects[1].vm.$emit('update:modelValue', 'LOCK')

    await wrapper.find('[data-test="session-filter-apply"]').trigger('click')
    expect(wrapper.emitted('apply')?.at(-1)?.[0]).toEqual({
      db_user: 'app',
      client_addr: '10.0.0.1',
      database_name: 'orders',
      active_only: true,
      wait_event: 'ClientRead',
      wait_class: 'LOCK',
      sql_keyword: 'FROM t',
    })
  })

  it('重置清空草稿并关闭活跃开关', async () => {
    const wrapper = mountPanel({
      db_user: 'app',
      client_addr: '10.0.0.1',
      database_name: 'orders',
      active_only: true,
      wait_event: 'ClientRead',
      wait_class: 'LOCK',
      sql_keyword: 'FROM t',
    })
    await wrapper.find('[data-test="session-filter-reset"]').trigger('click')
    expect(wrapper.emitted('reset')).toBeTruthy()

    await wrapper.find('[data-test="session-filter-apply"]').trigger('click')
    expect(wrapper.emitted('apply')?.at(-1)?.[0]).toEqual(EMPTY)
  })

  it('外部条件变化同步到面板', async () => {
    const wrapper = mountPanel()
    await wrapper.setProps({ modelValue: { ...EMPTY, db_user: 'report' } })
    await wrapper.find('[data-test="session-filter-apply"]').trigger('click')
    expect(wrapper.emitted('apply')?.at(-1)?.[0]).toMatchObject({ db_user: 'report' })
  })
})
