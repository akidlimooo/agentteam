import { afterEach, describe, expect, it } from 'vitest'
import { nextTick } from 'vue'
import { mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import SessionDrawer from '@/components/SessionDrawer.vue'
import type { SessionDrawerData, SessionRow } from '@/api/instanceDetail'

const session: SessionRow = {
  session_id: '12345',
  db_user: 'app',
  client_addr: '10.0.0.1',
  status: 'active',
  wait_event: 'enq: TX - row lock contention',
  wait_class: 'LOCK',
  wait_ms: 5200,
  blocking_session_id: '12340',
  run_time_s: 61.2,
  sql_text: 'UPDATE orders SET status = 1 WHERE id = 42',
  sql_hash: 123,
}

const mountedWrappers: ReturnType<typeof mount>[] = []

function mountDrawer(
  modelValue: boolean,
  row: SessionDrawerData | null,
  sqlSourceLimit?: number | null,
) {
  const wrapper = mount(SessionDrawer, {
    props: { modelValue, session: row, sqlSourceLimit },
    global: { plugins: [ElementPlus] },
    attachTo: document.body,
  })
  mountedWrappers.push(wrapper)
  return wrapper
}

afterEach(() => {
  while (mountedWrappers.length > 0) mountedWrappers.pop()?.unmount()
  document.body.innerHTML = ''
})

describe('SessionDrawer', () => {
  it('打开时展示会话详情与完整 SQL', async () => {
    mountDrawer(true, session)
    await nextTick()
    await nextTick()
    const text = document.body.textContent ?? ''
    expect(text).toContain('会话详情')
    expect(text).toContain('12345')
    expect(text).toContain('10.0.0.1')
    expect(text).toContain('enq: TX - row lock contention')
    expect(text).toContain('UPDATE orders SET status = 1 WHERE id = 42')
  })

  it('无会话时展示占位', async () => {
    mountDrawer(true, null)
    await nextTick()
    await nextTick()
    expect(document.body.textContent).toContain('未选择会话')
  })

  it('SQL 达到源库上限时显示标注', async () => {
    mountDrawer(true, { ...session, sql_text: 'x'.repeat(1024) }, 1024)
    await nextTick()
    await nextTick()
    expect(document.body.textContent).toContain('源库仅保留前 1024 字符')
  })

  it('SQL 未达源库上限时不显示标注', async () => {
    mountDrawer(true, { ...session, sql_text: 'SELECT 1' }, 1024)
    await nextTick()
    await nextTick()
    expect(document.body.textContent).not.toContain('源库仅保留前')
  })

  it('展示 v1.7 新增字段并保留 SQL 换行', async () => {
    const rich: SessionDrawerData = {
      ...session,
      database_name: 'sales',
      cpu_delta_ms: 15.5,
      logical_reads_delta: 88,
      blocker_session_id: '12340',
      blocked_sessions: '12346|SELECT 9; 12347|SELECT 10',
      sql_text: 'SELECT *\n  FROM orders\n WHERE id = 1',
    }
    mountDrawer(true, rich)
    await nextTick()
    await nextTick()
    const text = document.body.textContent ?? ''
    expect(text).toContain('数据库')
    expect(text).toContain('sales')
    expect(text).toContain('15.50')
    expect(text).toContain('88')
    expect(text).toContain('12346|SELECT 9; 12347|SELECT 10')
    expect(text).toContain('SELECT *\n  FROM orders')
  })

  it('关闭时向父组件同步 modelValue', async () => {
    const wrapper = mountDrawer(true, session)
    await nextTick()
    await nextTick()
    const buttons = Array.from(document.body.querySelectorAll('button'))
    const closeButton = buttons.find((button) => button.textContent?.includes('关闭'))
    expect(closeButton).toBeTruthy()
    closeButton?.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    expect(wrapper.emitted('update:modelValue')?.[0]).toEqual([false])
  })
})
