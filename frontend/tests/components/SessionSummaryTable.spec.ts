import { afterEach, describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import SessionSummaryTable from '@/components/SessionSummaryTable.vue'
import type { SessionSummaryItem } from '@/api/instanceDetail'

const items: SessionSummaryItem[] = [
  {
    sql_text: 'SELECT * FROM t WHERE id = ?',
    database_name: 'db1',
    wait_event: 'enq: TX - row lock contention',
    wait_count: 3,
    avg_wait_ms: 120.5,
    max_wait_ms: 500,
    min_wait_ms: 10,
    avg_cpu_ms: null,
    max_cpu_ms: null,
    min_cpu_ms: null,
    avg_logical_reads: null,
    max_logical_reads: null,
    min_logical_reads: null,
    avg_physical_reads: null,
    max_physical_reads: null,
    min_physical_reads: null,
    avg_physical_writes: null,
    max_physical_writes: null,
    min_physical_writes: null,
  },
  {
    sql_text: 'SELECT 1',
    database_name: 'db1',
    wait_event: null,
    wait_count: 1,
    avg_wait_ms: null,
    max_wait_ms: null,
    min_wait_ms: null,
    avg_cpu_ms: null,
    max_cpu_ms: null,
    min_cpu_ms: null,
    avg_logical_reads: null,
    max_logical_reads: null,
    min_logical_reads: null,
    avg_physical_reads: null,
    max_physical_reads: null,
    min_physical_reads: null,
    avg_physical_writes: null,
    max_physical_writes: null,
    min_physical_writes: null,
  },
]

const mountedWrappers: ReturnType<typeof mount>[] = []

async function mountTable(props: Record<string, unknown> = {}) {
  const wrapper = mount(SessionSummaryTable, {
    props: { items, total: items.length, page: 1, pageSize: 100, ...props },
    global: { plugins: [ElementPlus] },
  })
  mountedWrappers.push(wrapper)
  await flushPromises()
  return wrapper
}

afterEach(() => {
  while (mountedWrappers.length) mountedWrappers.pop()!.unmount()
})

describe('SessionSummaryTable', () => {
  it('渲染汇总列与多级表头', async () => {
    const wrapper = await mountTable()
    const headers = wrapper.findAll('.el-table__header th').map((item) => item.text())
    for (const label of [
      'SQL 文本',
      '数据库',
      '等待事件',
      '等待次数',
      '等待时长（毫秒）',
      'CPU 时间（毫秒）',
      '逻辑读次数',
      '物理读次数',
      '物理写次数',
    ]) {
      expect(headers).toContain(label)
    }
    // v2.2：等待事件列位于数据库之后、等待次数之前
    expect(headers.indexOf('数据库')).toBeLessThan(headers.indexOf('等待事件'))
    expect(headers.indexOf('等待事件')).toBeLessThan(headers.indexOf('等待次数'))
    expect(headers.filter((label) => label === '平均').length).toBeGreaterThan(0)
    expect(headers).toContain('最大')
    expect(headers).toContain('最小')
  })

  it('列头排序触发 sort-change 事件', async () => {
    const wrapper = await mountTable()
    wrapper.findComponent({ name: 'ElTable' }).vm.$emit('sort-change', {
      prop: 'wait_count',
      order: 'descending',
    })
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('sort-change')?.[0]).toEqual([
      { prop: 'wait_count', order: 'descending' },
    ])
  })

  it('分页与每页条数变化触发事件', async () => {
    const wrapper = await mountTable({ total: 300 })
    const pagination = wrapper.findComponent({ name: 'ElPagination' })
    pagination.vm.$emit('current-change', 3)
    pagination.vm.$emit('size-change', 50)
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('page-change')?.[0]).toEqual([3])
    expect(wrapper.emitted('page-size-change')?.[0]).toEqual([50])
  })

  it('不支持字段展示说明且数值显示 -', async () => {
    const wrapper = await mountTable({
      unsupportedFields: [
        { field: 'cpu_ms', reason: '当前数据库不支持按会话采集 CPU、逻辑读、物理读/写' },
      ],
    })
    expect(wrapper.find('[data-test="session-unsupported"]').text()).toContain(
      '当前数据库不支持按会话采集',
    )
    expect(wrapper.text()).toContain('-')
  })

  it('无数据时显示空态', async () => {
    const wrapper = await mountTable({ items: [], total: 0 })
    expect(wrapper.find('[data-test="summary-empty"]').text()).toContain(
      '当前时间窗口内没有等待会话',
    )
  })

  it('等待事件列展示主要事件，空值显示 -', async () => {
    const wrapper = await mountTable()
    const rows = wrapper.findAll('.el-table__body tr')
    expect(rows).toHaveLength(2)
    expect(rows[0].findAll('td')[2].text()).toContain('enq: TX - row lock contention')
    expect(rows[1].findAll('td')[2].text()).toBe('-')
  })

  it('点击 SQL 文本触发 view-sql', async () => {
    const wrapper = await mountTable()
    const button = wrapper.find('.el-table__body .el-button')
    await button.trigger('click')
    expect((wrapper.emitted('view-sql')?.[0]?.[0] as SessionSummaryItem).sql_text).toContain(
      'SELECT * FROM t',
    )
  })

  it('点击「查看明细」触发 drill 事件（1.2 下钻入口）', async () => {
    const wrapper = await mountTable({
      items: [
        {
          ...items[0],
          sql_hash: 12345,
          first_ts: '2026-01-01T10:00:00Z',
          last_ts: '2026-01-01T10:00:30Z',
        },
      ],
      total: 1,
    })
    const headers = wrapper.findAll('.el-table__header th').map((item) => item.text())
    expect(headers).toContain('操作')

    await wrapper.find('[data-test="summary-drill"]').trigger('click')
    const payload = wrapper.emitted('drill')?.[0]?.[0] as SessionSummaryItem
    expect(payload.sql_hash).toBe(12345)
    expect(payload.first_ts).toBe('2026-01-01T10:00:00Z')
  })
})
