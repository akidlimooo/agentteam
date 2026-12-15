import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import TrendChart from '@/components/TrendChart.vue'

const zrMock = vi.hoisted(() => ({ on: vi.fn(), off: vi.fn() }))

const chartMock = vi.hoisted(() => ({
  setOption: vi.fn(),
  on: vi.fn(),
  off: vi.fn(),
  resize: vi.fn(),
  dispose: vi.fn(),
  getZr: vi.fn(() => zrMock),
  containPixel: vi.fn(() => true),
  convertFromPixel: vi.fn(),
}))

vi.mock('echarts', () => ({ init: vi.fn(() => chartMock) }))

const series = [
  {
    name: '活跃会话',
    points: [
      { ts: '2026-12-08T10:00:00Z', value: 47 },
      { ts: '2026-12-08T10:00:05Z', value: 50 },
    ],
  },
  {
    name: '阻塞会话',
    points: [
      { ts: '2026-12-08T10:00:00Z', value: 5 },
      { ts: '2026-12-08T10:00:05Z', value: 6 },
    ],
  },
]

function mountChart(props: Record<string, unknown> = {}) {
  const pinia = createPinia()
  setActivePinia(pinia)
  return mount(TrendChart, {
    props: { series, ...props },
    global: { plugins: [pinia] },
  })
}

/** 取出 ZRender 点击回调，按指定像素位置模拟点击 */
function clickCanvas(offsetX = 120, offsetY = 120) {
  const handler = zrMock.on.mock.calls.find((call) => call[0] === 'click')![1] as (event: {
    offsetX: number
    offsetY: number
  }) => void
  handler({ offsetX, offsetY })
}

beforeEach(() => {
  chartMock.setOption.mockClear()
  chartMock.on.mockClear()
  chartMock.getZr.mockClear()
  chartMock.containPixel.mockClear()
  chartMock.containPixel.mockReturnValue(true)
  chartMock.convertFromPixel.mockReset()
  zrMock.on.mockClear()
})

describe('TrendChart 首屏渲染优化（v2.5）', () => {
  it('关闭动画，且相同数据不重复全量重绘', async () => {
    const wrapper = mountChart()
    const option = chartMock.setOption.mock.calls.at(-1)![0] as { animation?: boolean }
    expect(option.animation).toBe(false)

    chartMock.setOption.mockClear()
    await wrapper.setProps({
      series: [
        { name: '活跃会话', points: [...series[0].points] },
        { name: '阻塞会话', points: [...series[1].points] },
      ],
    })
    expect(chartMock.setOption).not.toHaveBeenCalled()
  })

  it('数据内容变化时重新渲染', async () => {
    const wrapper = mountChart()
    chartMock.setOption.mockClear()
    await wrapper.setProps({
      series: [{ name: '活跃会话', points: [{ ts: '2026-12-08T10:00:10Z', value: 60 }] }],
    })
    expect(chartMock.setOption).toHaveBeenCalledTimes(1)
  })
})

describe('TrendChart 趋势点提示与点击（v2.1-E4）', () => {
  it('tooltip 展示时间点及活跃/阻塞会话数值', () => {
    mountChart()
    const option = chartMock.setOption.mock.calls.at(-1)![0] as {
      tooltip: { formatter: (params: unknown) => string }
    }
    const ms = new Date('2026-12-08T10:00:00Z').getTime()
    const html = option.tooltip.formatter([
      { axisValue: ms, value: [ms, 47], seriesName: '活跃会话', marker: '●' },
      { axisValue: ms, value: [ms, 5], seriesName: '阻塞会话', marker: '●' },
    ])
    expect(html).toContain('活跃会话：47')
    expect(html).toContain('阻塞会话：5')
  })

  it('clickable 时点击绘图区按最近时间点回传各系列原始值', () => {
    const wrapper = mountChart({ clickable: true })
    // 点击位置略早于 10:00:05，应就近命中该快照
    chartMock.convertFromPixel.mockReturnValue(new Date('2026-12-08T10:00:04Z').getTime())
    clickCanvas()

    expect(wrapper.emitted('point-click')![0][0]).toEqual({
      ts: '2026-12-08T10:00:05.000Z',
      values: { 活跃会话: 50, 阻塞会话: 6 },
    })
  })

  it('点击绘图区外（图例/坐标轴等）不触发跳转', () => {
    const wrapper = mountChart({ clickable: true })
    chartMock.containPixel.mockReturnValue(false)
    chartMock.convertFromPixel.mockReturnValue(new Date('2026-12-08T10:00:05Z').getTime())
    clickCanvas()

    expect(wrapper.emitted('point-click')).toBeUndefined()
  })

  it('未开启 clickable 时不触发跳转事件', () => {
    const wrapper = mountChart()
    chartMock.convertFromPixel.mockReturnValue(new Date('2026-12-08T10:00:00Z').getTime())
    clickCanvas()
    expect(wrapper.emitted('point-click')).toBeUndefined()
  })
})
