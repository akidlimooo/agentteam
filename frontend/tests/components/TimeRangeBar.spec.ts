import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'
import { mount } from '@vue/test-utils'
import ElementPlus, { ElDatePicker, ElMessage, ElSelect } from 'element-plus'
import TimeRangeBar from '@/components/TimeRangeBar.vue'
import { RANGE_OPTIONS } from '@/utils/time'

const NOW = new Date('2026-11-10T12:00:00+08:00')

function buildValue() {
  return {
    key: 'today' as const,
    start: new Date('2026-11-10T00:00:00+08:00').toISOString(),
    end: NOW.toISOString(),
  }
}

function mountBar() {
  return mount(TimeRangeBar, {
    props: { modelValue: buildValue() },
    global: { plugins: [ElementPlus] },
    attachTo: document.body,
  })
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(NOW)
})

afterEach(() => {
  vi.useRealTimers()
  document.body.innerHTML = ''
  vi.restoreAllMocks()
})

describe('TimeRangeBar 页内时间栏', () => {
  it('保留九个快捷项（含自定义）', () => {
    expect(RANGE_OPTIONS.map((item) => item.label)).toEqual([
      '近10秒',
      '近1分钟',
      '近10分钟',
      '近1小时',
      '今天',
      '昨天',
      '前天',
      '近七天',
      '自定义',
    ])
    expect(RANGE_OPTIONS.map((item) => item.value)).toEqual([
      '10s',
      '1m',
      '10m',
      '1h',
      'today',
      'yesterday',
      'beforeYesterday',
      '7d',
      'custom',
    ])
  })

  it('选择快捷项后发出新的起止时间', async () => {
    const wrapper = mountBar()
    wrapper.findComponent(ElSelect).vm.$emit('update:modelValue', '10m')
    await nextTick()

    const emitted = wrapper.emitted('update:modelValue')
    expect(emitted).toBeTruthy()
    const value = emitted![0][0] as { key: string; start: string; end: string }
    expect(value.key).toBe('10m')
    expect(new Date(value.end).getTime() - new Date(value.start).getTime()).toBe(600_000)
  })

  it('修改起止时间自动切自定义', async () => {
    const wrapper = mountBar()
    const pickers = wrapper.findAllComponents(ElDatePicker)
    expect(pickers).toHaveLength(2)

    pickers[0].vm.$emit('update:model-value', '2026-11-10T01:00:00Z')
    await nextTick()

    const emitted = wrapper.emitted('update:modelValue')!
    const value = emitted[emitted.length - 1][0] as { key: string; start: string }
    expect(value.key).toBe('custom')
    expect(value.start).toBe('2026-11-10T01:00:00.000Z')
  })

  it('非法区间提示且不发出更新', async () => {
    const warn = vi.spyOn(ElMessage, 'warning')
    const wrapper = mountBar()
    const pickers = wrapper.findAllComponents(ElDatePicker)

    pickers[1].vm.$emit('update:model-value', '2026-11-09T00:00:00Z')
    await nextTick()

    expect(warn).toHaveBeenCalled()
    expect(wrapper.emitted('update:modelValue')).toBeFalsy()
  })
})
