import { afterEach, describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import SessionRawTable from '@/components/SessionRawTable.vue'
import type { SessionRawItem } from '@/api/instanceDetail'

const items: SessionRawItem[] = [
  {
    ts: '2026-12-07T10:00:00Z',
    session_id: 'blocker-1',
    database_name: 'db1',
    status: 'active',
    wait_event: null,
    wait_ms: null,
    cpu_delta_ms: null,
    logical_reads_delta: null,
    sql_text: 'UPDATE t SET a = 1',
  },
  {
    ts: '2026-12-07T10:00:00Z',
    session_id: 'waiting-2',
    database_name: 'db1',
    status: 'active',
    wait_event: 'Lock',
    wait_ms: 1200,
    cpu_delta_ms: 2,
    logical_reads_delta: 30,
    blocker_session_id: 'blocker-1',
    blocker_sql: 'UPDATE t SET a = 1',
    sql_text: 'SELECT 1',
  },
]

const mountedWrappers: ReturnType<typeof mount>[] = []

async function mountTable(props: Record<string, unknown> = {}) {
  const wrapper = mount(SessionRawTable, {
    props: { items, total: 2, page: 1, pageSize: 100, ...props },
    global: { plugins: [ElementPlus] },
  })
  mountedWrappers.push(wrapper)
  await flushPromises()
  return wrapper
}

afterEach(() => {
  while (mountedWrappers.length) mountedWrappers.pop()!.unmount()
})

describe('SessionRawTable', () => {
  it('渲染基础列', async () => {
    const wrapper = await mountTable()
    const headers = wrapper.findAll('.el-table__header th').map((item) => item.text())
    for (const label of [
      '会话标识',
      '当前 SQL',
      '采集时间',
      '数据库',
      '状态',
      '等待时长（毫秒）',
      '等待事件',
      '等待资源',
      'CPU 时间（毫秒）',
      '逻辑读次数',
    ]) {
      expect(headers).toContain(label)
    }
  })

  it('切换仅显示阻塞会话时发出事件', async () => {
    const wrapper = await mountTable()
    wrapper.findComponent({ name: 'ElRadioGroup' }).vm.$emit('update:modelValue', true)
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('update:blockingOnly')?.[0]).toEqual([true])
  })

  it('阻塞视图额外显示阻塞两列', async () => {
    const wrapper = await mountTable({ blockingOnly: true })
    const headers = wrapper.findAll('.el-table__header th').map((item) => item.text())
    expect(headers).toContain('阻塞于谁')
    expect(headers).toContain('阻塞谁')
    expect(wrapper.text()).toContain('blocker-1')
  })

  it('阻塞者与被阻塞者行底色不同', async () => {
    const wrapper = await mountTable({ blockingOnly: true })
    expect(wrapper.findAll('tr.row-blocker').length).toBeGreaterThan(0)
    expect(wrapper.findAll('tr.row-blocked').length).toBeGreaterThan(0)
  })

  it('排序与分页触发事件', async () => {
    const wrapper = await mountTable({ total: 300 })
    wrapper.findComponent({ name: 'ElTable' }).vm.$emit('sort-change', {
      prop: 'wait_ms',
      order: 'ascending',
    })
    const pagination = wrapper.findComponent({ name: 'ElPagination' })
    pagination.vm.$emit('current-change', 2)
    pagination.vm.$emit('size-change', 50)
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('sort-change')?.[0]).toEqual([
      { prop: 'wait_ms', order: 'ascending' },
    ])
    expect(wrapper.emitted('page-change')?.[0]).toEqual([2])
    expect(wrapper.emitted('page-size-change')?.[0]).toEqual([50])
  })

  it('无数据时显示空态', async () => {
    const wrapper = await mountTable({ items: [], total: 0 })
    expect(wrapper.find('[data-test="raw-empty"]').text()).toContain('当前时间窗口内没有会话数据')
  })

  it('点击行触发 view-session', async () => {
    const wrapper = await mountTable()
    await wrapper.findAll('.el-table__body tr')[1].trigger('click')
    expect((wrapper.emitted('view-session')?.[0]?.[0] as SessionRawItem).session_id).toBe(
      'waiting-2',
    )
  })
})
