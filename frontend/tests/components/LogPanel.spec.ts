import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus, { ElMessageBox } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'
import LogPanel from '@/components/LogPanel.vue'
import { useAuthStore } from '@/stores/auth'
import { logsApi } from '@/api/logs'

const pushMock = vi.hoisted(() => vi.fn())

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: pushMock }),
}))

vi.mock('@/api/logs', () => ({
  logsApi: {
    list: vi.fn(),
    collect: vi.fn(),
    detail: vi.fn(),
    analyze: vi.fn(),
    search: vi.fn(),
    getSettings: vi.fn(),
    updateSettings: vi.fn(),
    resetSettings: vi.fn(),
    remove: vi.fn(),
  },
}))

const RECORD = {
  id: 1,
  instance_id: 9,
  instance_name: 'prod-pg',
  db_type: 'postgresql',
  status: 'done' as const,
  lines: 2,
  error_kind: null,
  error_message: null,
  created_at: '2026-11-17T10:00:00+08:00',
}

const ENTRY = {
  id: 11,
  instance_id: 9,
  ts: '2026-12-21T10:00:00+08:00',
  level: 'ERROR',
  error_code: 'ORA-00600',
  source: 'alert',
  message: '出现 ORA-00600 错误',
}

// 组件挂载后会保留去抖定时器，用例结束统一卸载，避免影响后续用例
const mounted: ReturnType<typeof mount>[] = []

function mountPanel(role: 'admin' | 'viewer' = 'admin') {
  const pinia = createPinia()
  setActivePinia(pinia)
  const auth = useAuthStore()
  auth.token = 't'
  auth.username = 'tester'
  auth.role = role
  const wrapper = mount(LogPanel, {
    props: { instanceId: 9 },
    global: { plugins: [ElementPlus, pinia] },
    attachTo: document.body,
  })
  mounted.push(wrapper)
  return wrapper
}


describe('LogPanel', () => {
  afterEach(() => {
    mounted.splice(0).forEach((wrapper) => wrapper.unmount())
  })

  beforeEach(() => {
    pushMock.mockReset()
    vi.mocked(logsApi.list).mockResolvedValue({ data: [RECORD] } as never)
    vi.mocked(logsApi.collect).mockResolvedValue({ data: RECORD } as never)
    vi.mocked(logsApi.analyze).mockResolvedValue({ data: { id: 12 } } as never)
    vi.mocked(logsApi.detail).mockResolvedValue({
      data: { ...RECORD, content: 'ERROR: boom\nWARNING: slow' },
    } as never)
    vi.mocked(logsApi.search).mockResolvedValue({
      data: { items: [], next_cursor: null, total_estimate: 0 },
    } as never)
    vi.mocked(logsApi.getSettings).mockResolvedValue({
      data: {
        instance_id: 9,
        enabled: false,
        interval_seconds: 300,
        last_run: null,
        filter_lines: 500,
      },
    } as never)
    vi.mocked(logsApi.updateSettings).mockResolvedValue({
      data: {
        instance_id: 9,
        enabled: true,
        interval_seconds: 300,
        last_run: null,
        filter_lines: 500,
      },
    } as never)
    vi.mocked(logsApi.resetSettings).mockResolvedValue({
      data: {
        instance_id: 9,
        enabled: false,
        interval_seconds: 300,
        last_run: null,
        filter_lines: 500,
      },
    } as never)
    vi.mocked(logsApi.remove).mockResolvedValue({
      data: { id: 1, deleted_entries: 2, had_entries: true },
    } as never)
  })

  it('挂载时加载采集历史', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    expect(logsApi.list).toHaveBeenCalledWith(9)
    expect(wrapper.text()).toContain('成功')
    expect(wrapper.text()).toContain('2')
  })

  it('管理员可见采集按钮，只读用户不可见', async () => {
    const admin = mountPanel('admin')
    await flushPromises()
    expect(admin.text()).toContain('采集日志')

    const viewer = mountPanel('viewer')
    await flushPromises()
    expect(viewer.text()).not.toContain('采集日志')
    expect(viewer.text()).toContain('刷新')
  })

  it('test_collect_refreshes_list_from_server', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    // 采集后再拉一次列表，并以服务端返回为准渲染
    vi.mocked(logsApi.list).mockClear()
    vi.mocked(logsApi.list).mockResolvedValue({
      data: [{ ...RECORD, id: 2, lines: 10 }],
    } as never)
    await wrapper.findAll('button').find((btn) => btn.text().includes('采集日志'))!.trigger('click')
    await flushPromises()

    expect(logsApi.collect).toHaveBeenCalledWith(9, 500)
    expect(logsApi.list).toHaveBeenCalledTimes(1)
    expect(wrapper.text()).toContain('成功')
    expect(wrapper.text()).toContain('10')
  })

  it('采集失败展示可读原因', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    vi.mocked(logsApi.collect).mockResolvedValue({
      data: {
        ...RECORD,
        status: 'failed',
        lines: 0,
        error_kind: 'permission',
        error_message: '权限不足：需授予 pg_read_server_files 角色',
      },
    } as never)

    await wrapper.findAll('button').find((btn) => btn.text().includes('采集日志'))!.trigger('click')
    await flushPromises()

    expect(document.body.textContent).toContain('权限不足')
  })

  it('查看详情渲染日志内容', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    const viewButton = wrapper.findAll('button').find((btn) => btn.text() === '查看')!
    await viewButton.trigger('click')
    await flushPromises()

    expect(logsApi.detail).toHaveBeenCalledWith(1)
    expect(document.body.textContent).toContain('ERROR: boom')
    expect(document.body.textContent).toContain('WARNING: slow')
  })

  it('只读用户也可发起 AI 日志分析并跳转报告', async () => {
    const wrapper = mountPanel('viewer')
    await flushPromises()

    const analyzeButton = wrapper.findAll('button').find((btn) => btn.text().includes('AI 分析'))
    expect(analyzeButton).toBeTruthy()
    await analyzeButton!.trigger('click')
    await flushPromises()

    expect(logsApi.analyze).toHaveBeenCalledWith(1)
    expect(pushMock).toHaveBeenCalledWith('/ai-reports/12')
  })

  it('采集失败的记录不提供 AI 分析入口', async () => {
    vi.mocked(logsApi.list).mockResolvedValue({
      data: [{ ...RECORD, status: 'failed', lines: 0, error_message: '权限不足' }],
    } as never)
    const wrapper = mountPanel('admin')
    await flushPromises()

    expect(wrapper.findAll('button').some((btn) => btn.text().includes('AI 分析'))).toBe(false)
  })

  it('结构化检索渲染条目并高亮关键词', async () => {
    vi.mocked(logsApi.search).mockResolvedValue({
      data: { items: [ENTRY], next_cursor: null, total_estimate: 1 },
    } as never)
    const wrapper = mountPanel()
    await flushPromises()

    const input = wrapper.find('input[placeholder="关键词，如 ORA-00600"]')
    await input.setValue('ORA-00600')
    const searchButton = wrapper.findAll('button').find((btn) => btn.text() === '查询')!
    await searchButton.trigger('click')
    await flushPromises()

    expect(logsApi.search).toHaveBeenLastCalledWith(
      expect.objectContaining({ instance_id: 9, q: 'ORA-00600', limit: 50 }),
    )
    expect(wrapper.html()).toContain('<mark>ORA-00600</mark>')
  })

  it('检索分页使用游标翻页', async () => {
    vi.mocked(logsApi.search)
      .mockResolvedValueOnce({
        data: { items: [ENTRY], next_cursor: 'c1', total_estimate: 120 },
      } as never)
      .mockResolvedValueOnce({
        data: { items: [{ ...ENTRY, id: 12 }], next_cursor: null, total_estimate: 120 },
      } as never)
    const wrapper = mountPanel()
    await flushPromises()

    const next = wrapper.findAll('button').find((btn) => btn.text() === '下一页')!
    await next.trigger('click')
    await flushPromises()

    expect(logsApi.search).toHaveBeenLastCalledWith(expect.objectContaining({ cursor: 'c1' }))

    const prev = wrapper.findAll('button').find((btn) => btn.text() === '上一页')!
    await prev.trigger('click')
    await flushPromises()
    const lastCall = vi.mocked(logsApi.search).mock.calls.at(-1)![0] as unknown as Record<
      string,
      unknown
    >
    expect(lastCall.cursor).toBeUndefined()
  })

  it('无数据显示暂无日志', async () => {
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.text()).toContain('暂无日志')
  })

  it('检索失败显示原因并可重试', async () => {
    vi.mocked(logsApi.search).mockRejectedValueOnce(new Error('network'))
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.text()).toContain('加载失败')
    const before = vi.mocked(logsApi.search).mock.calls.length
    const retry = wrapper.findAll('button').find((btn) => btn.text() === '重试')!
    await retry.trigger('click')
    await flushPromises()

    expect(vi.mocked(logsApi.search).mock.calls.length).toBe(before + 1)
  })

  it('管理员可切换自动采集开关', async () => {
    const wrapper = mountPanel('admin')
    await flushPromises()

    const switchEl = wrapper.find('.el-switch')
    expect(switchEl.exists()).toBe(true)
    await switchEl.trigger('click')
    await flushPromises()

    expect(logsApi.updateSettings).toHaveBeenCalledWith(9, { enabled: true })
  })

  it('只读用户看不到自动采集开关', async () => {
    const wrapper = mountPanel('viewer')
    await flushPromises()

    expect(wrapper.find('.el-switch').exists()).toBe(false)
  })

  // ---- 1.3 P4：采集筛选设置 ----
  // ---- 1.4 P5：删除采集记录 ----
  it('test_delete_visible_only_for_admin', async () => {
    const admin = mountPanel('admin')
    await flushPromises()
    expect(admin.findAll('button').some((btn) => btn.text() === '删除')).toBe(true)

    const viewer = mountPanel('viewer')
    await flushPromises()
    expect(viewer.findAll('button').some((btn) => btn.text() === '删除')).toBe(false)
  })

  it('test_delete_requires_confirm_and_calls_api', async () => {
    const wrapper = mountPanel('admin')
    await flushPromises()
    const confirmSpy = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)

    const button = wrapper.findAll('button').find((btn) => btn.text() === '删除')!
    await button.trigger('click')
    await flushPromises()

    expect(confirmSpy).toHaveBeenCalled()
    expect(String(confirmSpy.mock.calls[0][0])).toContain('结构化日志也会一并删除')
    expect(logsApi.remove).toHaveBeenCalledWith(9, 1)
    expect(document.body.textContent).toContain('已删除采集记录')
    confirmSpy.mockRestore()
  })

  it('test_delete_cancel_keeps_row', async () => {
    const wrapper = mountPanel('admin')
    await flushPromises()
    const before = vi.mocked(logsApi.remove).mock.calls.length
    const confirmSpy = vi
      .spyOn(ElMessageBox, 'confirm')
      .mockRejectedValue(new Error('cancel') as never)

    const button = wrapper.findAll('button').find((btn) => btn.text() === '删除')!
    await button.trigger('click')
    await flushPromises()

    expect(vi.mocked(logsApi.remove).mock.calls.length).toBe(before)
    expect(wrapper.text()).toContain('成功')
    confirmSpy.mockRestore()
  })

  it('test_delete_removes_row_and_refreshes_search', async () => {
    const wrapper = mountPanel('admin')
    await flushPromises()
    vi.mocked(logsApi.remove).mockResolvedValue({
      data: { id: 1, deleted_entries: 2, had_entries: true },
    } as never)
    vi.mocked(logsApi.list).mockResolvedValue({ data: [] } as never)
    const searchBefore = vi.mocked(logsApi.search).mock.calls.length
    const confirmSpy = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)

    const button = wrapper.findAll('button').find((btn) => btn.text() === '删除')!
    await button.trigger('click')
    await flushPromises()

    expect(logsApi.remove).toHaveBeenCalledWith(9, 1)
    expect(wrapper.text()).not.toContain('成功')
    expect(vi.mocked(logsApi.search).mock.calls.length).toBe(searchBefore + 1)
    confirmSpy.mockRestore()
  })

  it('test_delete_legacy_record_hints_no_entries', async () => {
    const wrapper = mountPanel('admin')
    await flushPromises()
    vi.mocked(logsApi.remove).mockResolvedValue({
      data: { id: 1, deleted_entries: 0, had_entries: false },
    } as never)
    const confirmSpy = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)

    const button = wrapper.findAll('button').find((btn) => btn.text() === '删除')!
    await button.trigger('click')
    await flushPromises()

    expect(document.body.textContent).toContain('该记录无关联的结构化日志')
    confirmSpy.mockRestore()
  })

  // ---- 1.4 P4：只剩三档行数、无模式控件 ----
  it('test_default_line_option_is_500', async () => {
    const wrapper = mountPanel('admin')
    await flushPromises()

    const vm = wrapper.vm as unknown as { filterForm: { lines: number } }
    expect(vm.filterForm.lines).toBe(500)
    expect(wrapper.text()).toContain('采集设置')
    expect(wrapper.text()).toContain('每次采集最近 N 行日志')
  })

  it('test_no_mode_switch_control', async () => {
    const wrapper = mountPanel('admin')
    await flushPromises()

    const text = wrapper.text()
    expect(text).not.toContain('行数模式')
    expect(text).not.toContain('时段模式')
    expect(text).not.toContain('自定义行数')
    expect(wrapper.find('.el-radio-group').exists()).toBe(false)
    expect(wrapper.find('[data-test="filter-range"]').exists()).toBe(false)
    expect(wrapper.find('[data-test="filter-custom-lines"]').exists()).toBe(false)
  })

  it('test_only_three_line_options', async () => {
    const wrapper = mountPanel('admin')
    await flushPromises()

    const vm = wrapper.vm as unknown as { filterForm: { lines: number } }
    const lineLabels = wrapper
      .findAllComponents({ name: 'ElOption' })
      .map((item) => String(item.props('label')))
      .filter((label) => label.endsWith(' 行'))
    expect(lineLabels).toEqual(['最近 500 行', '最近 1000 行', '最近 5000 行'])
    expect(wrapper.find('[data-test="filter-lines"]').exists()).toBe(true)

    // 只能选三档：选择 1000 后采集与保存都按 1000 执行
    vm.filterForm.lines = 1000
    await flushPromises()
    expect(vm.filterForm.lines).toBe(1000)
  })

  it('保存设置调用 PUT 只带 filter_lines', async () => {
    const wrapper = mountPanel('admin')
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      filterForm: { lines: number }
      saveFilter: () => Promise<void>
    }

    vm.filterForm.lines = 1000
    await vm.saveFilter()
    await flushPromises()

    expect(logsApi.updateSettings).toHaveBeenCalledWith(9, { filter_lines: 1000 })
  })

  it('保存非三档行数时前端拦截，不发请求', async () => {
    const wrapper = mountPanel('admin')
    await flushPromises()
    const vm = wrapper.vm as unknown as {
      filterForm: { lines: number }
      saveFilter: () => Promise<void>
    }
    const before = vi.mocked(logsApi.updateSettings).mock.calls.length

    vm.filterForm.lines = 2000
    await vm.saveFilter()
    expect(document.body.textContent).toContain('只支持 500 / 1000 / 5000')

    expect(vi.mocked(logsApi.updateSettings).mock.calls.length).toBe(before)
  })

  it('恢复默认需二次确认后调用 reset 接口', async () => {
    const wrapper = mountPanel('admin')
    await flushPromises()
    const confirmSpy = vi.spyOn(ElMessageBox, 'confirm').mockResolvedValue('confirm' as never)

    await wrapper.findAll('button').find((btn) => btn.text().includes('恢复默认'))!.trigger('click')
    await flushPromises()

    expect(confirmSpy).toHaveBeenCalled()
    expect(logsApi.resetSettings).toHaveBeenCalledWith(9)
    confirmSpy.mockRestore()
  })

  it('取消二次确认时不调用 reset 接口', async () => {
    const wrapper = mountPanel('admin')
    await flushPromises()
    const before = vi.mocked(logsApi.resetSettings).mock.calls.length
    const confirmSpy = vi
      .spyOn(ElMessageBox, 'confirm')
      .mockRejectedValue(new Error('cancel') as never)

    await wrapper.findAll('button').find((btn) => btn.text().includes('恢复默认'))!.trigger('click')
    await flushPromises()

    expect(vi.mocked(logsApi.resetSettings).mock.calls.length).toBe(before)
    confirmSpy.mockRestore()
  })

  it('只读用户采集设置只读且无保存/恢复按钮', async () => {
    const wrapper = mountPanel('viewer')
    await flushPromises()

    expect(wrapper.find('.filter-settings').classes()).toContain('is-readonly')
    expect(wrapper.text()).toContain('只读用户仅可查看采集设置')
    expect(wrapper.findAll('button').some((btn) => btn.text().includes('保存设置'))).toBe(false)
    expect(wrapper.findAll('button').some((btn) => btn.text().includes('恢复默认'))).toBe(false)
  })

  // ---- 1.4 P0：R1/R2 复现（修复前失败，修复后保留为回归）----
  it('test_repro_collect_sends_selected_lines', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    const vm = wrapper.vm as unknown as { filterForm: { lines: number | string } }
    vm.filterForm.lines = 1000
    await flushPromises()

    await wrapper.findAll('button').find((btn) => btn.text().includes('采集日志'))!.trigger('click')
    await flushPromises()

    expect(logsApi.collect).toHaveBeenCalledWith(9, 1000)
  })

  it('test_repro_list_error_not_masked_as_no_data', async () => {
    vi.mocked(logsApi.list).mockRejectedValueOnce(new Error('后端 500'))
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.text()).toContain('加载采集记录失败')
    expect(wrapper.text()).not.toContain('暂无日志采集记录')
  })

  it('test_repro_list_refreshes_after_collect', async () => {
    const wrapper = mountPanel()
    await flushPromises()
    const before = vi.mocked(logsApi.list).mock.calls.length

    await wrapper.findAll('button').find((btn) => btn.text().includes('采集日志'))!.trigger('click')
    await flushPromises()

    expect(vi.mocked(logsApi.list).mock.calls.length).toBe(before + 1)
  })

  // ---- 1.4 P2：采集记录列表（错误可见 + 空态）----
  it('test_list_load_failure_shows_error_with_retry', async () => {
    vi.mocked(logsApi.list).mockRejectedValueOnce(new Error('后端 500'))
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.text()).toContain('加载采集记录失败')
    expect(wrapper.text()).toContain('后端 500')
    const retry = wrapper
      .find('[data-test="records-error"]')
      .findAll('button')
      .find((btn) => btn.text() === '重试')!
    vi.mocked(logsApi.list).mockResolvedValue({ data: [RECORD] } as never)
    await retry.trigger('click')
    await flushPromises()

    expect(wrapper.find('[data-test="records-error"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('成功')
  })

  it('test_empty_list_shows_placeholder', async () => {
    vi.mocked(logsApi.list).mockResolvedValue({ data: [] } as never)
    const wrapper = mountPanel()
    await flushPromises()

    expect(wrapper.text()).toContain('暂无采集记录')
    expect(wrapper.find('[data-test="records-error"]').exists()).toBe(false)
  })

  // ---- 1.4 P1：三档行数选择即生效 ----
  it.each([500, 1000, 5000])('test_collect_sends_selected_lines（%i 行）', async (lines) => {
    const wrapper = mountPanel()
    await flushPromises()
    const vm = wrapper.vm as unknown as { filterForm: { lines: number | string } }
    vm.filterForm.lines = lines
    await flushPromises()

    await wrapper.findAll('button').find((btn) => btn.text().includes('采集日志'))!.trigger('click')
    await flushPromises()

    expect(logsApi.collect).toHaveBeenLastCalledWith(9, lines)
  })

  it('test_line_change_saves_settings', async () => {
    vi.mocked(logsApi.updateSettings).mockClear()
    const wrapper = mountPanel()
    await flushPromises()
    // 加载回填服务端配置不回写，避免无意义 PUT
    expect(logsApi.updateSettings).not.toHaveBeenCalled()

    const vm = wrapper.vm as unknown as { filterForm: { lines: number | string } }
    vm.filterForm.lines = 1000
    await new Promise((resolve) => setTimeout(resolve, 350))
    await flushPromises()

    expect(logsApi.updateSettings).toHaveBeenCalledWith(9, { filter_lines: 1000 })
  })
})
