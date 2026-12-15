import { defineStore } from 'pinia'

export type ThemeMode = 'light' | 'dark' | 'system'

const STORAGE_KEY = 'dbops_theme'

let mediaQuery: MediaQueryList | null = null
let mediaHandler: ((event: MediaQueryListEvent) => void) | null = null

export const useThemeStore = defineStore('theme', {
  state: () => ({
    mode: 'system' as ThemeMode,
    systemDark: false,
  }),
  getters: {
    resolvedMode(state): 'light' | 'dark' {
      if (state.mode === 'system') return state.systemDark ? 'dark' : 'light'
      return state.mode
    },
  },
  actions: {
    init() {
      const stored = localStorage.getItem(STORAGE_KEY)
      if (stored === 'light' || stored === 'dark' || stored === 'system') {
        this.mode = stored
      }
      if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
        mediaQuery = window.matchMedia('(prefers-color-scheme: dark)')
        this.systemDark = mediaQuery.matches
        mediaHandler = (event: MediaQueryListEvent) => {
          this.systemDark = event.matches
          if (this.mode === 'system') this.apply()
        }
        mediaQuery.addEventListener?.('change', mediaHandler)
      }
      this.apply()
    },
    setMode(mode: ThemeMode) {
      this.mode = mode
      localStorage.setItem(STORAGE_KEY, mode)
      this.apply()
    },
    toggle() {
      this.setMode(this.resolvedMode === 'dark' ? 'light' : 'dark')
    },
    apply() {
      if (typeof document === 'undefined') return
      document.documentElement.classList.toggle('dark', this.resolvedMode === 'dark')
    },
    dispose() {
      if (mediaQuery && mediaHandler) {
        mediaQuery.removeEventListener?.('change', mediaHandler)
      }
      mediaQuery = null
      mediaHandler = null
    },
  },
})
