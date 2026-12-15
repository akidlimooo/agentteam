import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import WaitTopList from '@/components/WaitTopList.vue'

const items = [
  { event_name: 'enq: TX - row lock contention', wait_class: 'LOCK', total_ms: 10_000, samples: 20, sessions: 3 },
  { event_name: 'db file sequential read', wait_class: 'IO', total_ms: 5_000, samples: 40, sessions: 8 },
]

describe('WaitTopList', () => {
  it('渲染排名、等待类别与时长', () => {
    const wrapper = mount(WaitTopList, { props: { items } })
    expect(wrapper.findAll('.wait-row')).toHaveLength(2)
    expect(wrapper.text()).toContain('enq: TX - row lock contention')
    expect(wrapper.text()).toContain('LOCK')
    expect(wrapper.text()).toContain('10.0s')
    expect(wrapper.text()).toContain('20 次')
    expect(wrapper.text()).toContain('3 会话')
  })

  it('进度条按最大值相对缩放', () => {
    const wrapper = mount(WaitTopList, { props: { items } })
    const bars = wrapper.findAll('.wait-bar-inner')
    expect((bars[0].element as HTMLElement).style.width).toBe('100%')
    expect((bars[1].element as HTMLElement).style.width).toBe('50%')
  })

  it('limit 限制展示条数', () => {
    const wrapper = mount(WaitTopList, { props: { items, limit: 1 } })
    expect(wrapper.findAll('.wait-row')).toHaveLength(1)
  })

  it('空数据展示占位文案', () => {
    const wrapper = mount(WaitTopList, { props: { items: [] } })
    expect(wrapper.text()).toContain('暂无等待事件数据')
  })
})
