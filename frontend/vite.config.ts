import { fileURLToPath, URL } from 'node:url'
import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vitest/config'

export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    chunkSizeWarningLimit: 1500,
    rollupOptions: {
      output: {
        // 只拆出图表库，其余第三方依赖合并为单个 vendor：
        // 若把 vue/pinia 与 vue-demi 等相互引用的包拆到不同 chunk，会形成 chunk 级循环依赖，
        // 运行时报 "Cannot access before initialization" 导致白屏。
        manualChunks(id) {
          const path = id.split('\\').join('/')
          if (!path.includes('/node_modules/')) return undefined
          if (path.includes('/node_modules/echarts/') || path.includes('/node_modules/zrender/')) {
            return 'echarts'
          }
          return 'vendor'
        },
      },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    include: ['tests/**/*.spec.ts'],
    setupFiles: ['tests/setup.ts'],
    css: false,
  },
})
