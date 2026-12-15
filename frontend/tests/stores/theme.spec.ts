import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useThemeStore } from '@/stores/theme'

function matchMediaMock(matches: boolean) {
  return vi.fn().mockImplementation((query: string) => ({
    matches,
    media: query,
    onchange: null,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })) as unknown as typeof window.matchMedia
}

beforeEach(() => {
  localStorage.clear()
  document.documentElement.className = ''
  setActivePinia(createPinia())
  vi.spyOn(window, 'matchMedia').mockImplementation(matchMediaMock(false))
})

afterEach(() => {
  useThemeStore().dispose()
  vi.restoreAllMocks()
})

describe('theme store', () => {
  it('默认跟随系统且系统为浅色', () => {
    const store = useThemeStore()
    store.init()
    expect(store.mode).toBe('system')
    expect(store.resolvedMode).toBe('light')
    expect(document.documentElement.classList.contains('dark')).toBe(false)
  })

  it('设置深色后应用 html.dark 并持久化', () => {
    const store = useThemeStore()
    store.init()
    store.setMode('dark')
    expect(store.resolvedMode).toBe('dark')
    expect(document.documentElement.classList.contains('dark')).toBe(true)
    expect(localStorage.getItem('dbops_theme')).toBe('dark')

    store.setMode('light')
    expect(document.documentElement.classList.contains('dark')).toBe(false)
    expect(localStorage.getItem('dbops_theme')).toBe('light')
  })

  it('toggle 在明暗之间切换', () => {
    const store = useThemeStore()
    store.init()
    store.toggle()
    expect(store.resolvedMode).toBe('dark')
    store.toggle()
    expect(store.resolvedMode).toBe('light')
  })

  it('系统深色时 system 模式解析为 dark', () => {
    vi.spyOn(window, 'matchMedia').mockImplementation(matchMediaMock(true))
    const store = useThemeStore()
    store.init()
    expect(store.systemDark).toBe(true)
    expect(store.resolvedMode).toBe('dark')
    expect(document.documentElement.classList.contains('dark')).toBe(true)
  })

  it('恢复持久化的主题设置', () => {
    localStorage.setItem('dbops_theme', 'dark')
    const store = useThemeStore()
    store.init()
    expect(store.mode).toBe('dark')
    expect(document.documentElement.classList.contains('dark')).toBe(true)
  })
})
