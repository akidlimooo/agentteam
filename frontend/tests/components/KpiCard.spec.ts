import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import KpiCard from '@/components/KpiCard.vue'

describe('KpiCard', () => {
  it('渲染标题、数值与提示', () => {
    const wrapper = mount(KpiCard, {
      props: { title: '活跃会话', value: 42, unit: '个', hint: '当前活跃会话数' },
    })
    expect(wrapper.text()).toContain('活跃会话')
    expect(wrapper.text()).toContain('42')
    expect(wrapper.text()).toContain('个')
    expect(wrapper.text()).toContain('当前活跃会话数')
  })

  it('点击可下钻卡片触发 select 事件', async () => {
    const wrapper = mount(KpiCard, { props: { title: '阻塞会话', value: 2, clickable: true } })
    await wrapper.trigger('click')
    expect(wrapper.emitted('select')).toHaveLength(1)
  })

  it('不可点击时不触发事件', async () => {
    const wrapper = mount(KpiCard, { props: { title: '实例总数', value: 3 } })
    await wrapper.trigger('click')
    expect(wrapper.emitted('select')).toBeUndefined()
  })

  it('按 tone 输出样式类', () => {
    const wrapper = mount(KpiCard, { props: { title: '异常', value: 1, tone: 'danger' } })
    expect(wrapper.classes()).toContain('tone-danger')
  })
})
