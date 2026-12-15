<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { systemApi } from '@/api/system'
import { preloadFrequentRoutes, preloadRoute } from '@/router/preload'
import { useAuthStore } from '@/stores/auth'
import { useThemeStore } from '@/stores/theme'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const theme = useThemeStore()

const version = ref('')

const activeMenu = computed(() => {
  const path = route.path
  if (path.startsWith('/instances')) return '/instances'
  if (path.startsWith('/assets')) return '/assets'
  if (path.startsWith('/ai-reports')) return '/ai-reports'
  if (path.startsWith('/settings')) return '/settings'
  return '/'
})

const themeLabel = computed(() => (theme.resolvedMode === 'dark' ? '浅色' : '深色'))

const navItems = [
  { path: '/', label: '总览仪表盘' },
  { path: '/instances', label: '实例管理' },
  { path: '/assets', label: '资产管理' },
  { path: '/ai-reports', label: 'AI 诊断' },
  { path: '/settings', label: '系统设置' },
]

function navigate(path: string) {
  router.push({ path })
}

/** 菜单悬停即预取目标页面 chunk，缩短点击后的白屏/转圈时间。 */
function preload(path: string) {
  preloadRoute(path)
}

onMounted(async () => {
  // 首屏渲染完成后空闲预取高频模块，后续菜单跳转基本无需等待 chunk 下载
  preloadFrequentRoutes()
  // 老会话（升级前登录）localStorage 里没有角色，进入布局时同步一次
  if (auth.token && !auth.role) auth.refreshRole()
  try {
    const { data } = await systemApi.health()
    version.value = data.version
  } catch {
    // 版本号仅用于部署核对，取不到不影响使用
  }
})

async function handleUserCommand(command: string) {
  if (command === 'logout') {
    await auth.logout()
    ElMessage.success('已退出登录')
    router.replace({ path: '/login' })
    return
  }
  if (command === 'settings') {
    navigate('/settings')
  }
}

function goLogin() {
  router.replace({ path: '/login' })
}
</script>

<template>
  <div class="layout">
    <aside class="layout-aside">
      <div class="brand" @click="navigate('/')">
        <div class="brand-logo">DB</div>
        <div class="brand-text">
          <div class="brand-name">AI 数据库运维</div>
          <div class="brand-sub">Intelligent DB Ops</div>
        </div>
      </div>
      <el-menu :default-active="activeMenu" class="layout-menu" @select="navigate">
        <el-menu-item
          v-for="item in navItems"
          :key="item.path"
          :index="item.path"
          @mouseenter="preload(item.path)"
        >
          {{ item.label }}
        </el-menu-item>
      </el-menu>
      <div class="aside-foot">
        <span v-if="version" class="aside-version">v{{ version }}</span>
      </div>
    </aside>

    <div class="layout-body">
      <header class="layout-header">
        <div class="header-context">
          <span class="header-title">{{ route.meta.title || '' }}</span>
        </div>
        <div class="header-actions">
          <el-button size="default" @click="theme.toggle()">{{ themeLabel }}</el-button>
          <el-dropdown v-if="auth.isAuthenticated" trigger="click" @command="handleUserCommand">
            <el-button size="default">{{ auth.username || '未登录' }}</el-button>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item command="settings">系统设置</el-dropdown-item>
                <el-dropdown-item command="logout" divided>退出登录</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
          <el-button v-else size="default" type="primary" @click="goLogin">登录</el-button>
        </div>
      </header>

      <main class="layout-main">
        <router-view />
      </main>
    </div>
  </div>
</template>

<style scoped>
.layout {
  display: flex;
  min-height: 100vh;
  background: var(--el-bg-color-page);
}

.layout-aside {
  width: 208px;
  flex-shrink: 0;
  background: var(--el-bg-color-overlay);
  border-right: 1px solid var(--el-border-color-light);
  display: flex;
  flex-direction: column;
}

.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 18px 16px;
  cursor: pointer;
}

.brand-logo {
  width: 34px;
  height: 34px;
  border-radius: 9px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: linear-gradient(135deg, var(--el-color-primary), #7b6bf0);
  color: #fff;
  font-weight: 700;
  font-size: 14px;
}

.brand-name {
  font-size: 14px;
  font-weight: 600;
  white-space: nowrap;
}

.brand-sub {
  font-size: 11px;
  color: var(--el-text-color-secondary);
}

.layout-menu {
  border-right: none;
  flex: 1;
}

.aside-foot {
  padding: 12px 16px;
  border-top: 1px solid var(--el-border-color-lighter);
}

.aside-version {
  font-size: 11px;
  color: var(--el-text-color-placeholder);
}

.layout-body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.layout-header {
  height: 56px;
  padding: 0 20px;
  display: flex;
  align-items: center;
  gap: 12px;
  background: var(--el-bg-color-overlay);
  border-bottom: 1px solid var(--el-border-color-light);
  position: sticky;
  top: 0;
  z-index: 10;
}

.header-title {
  font-size: 15px;
  font-weight: 600;
}

.header-actions {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 8px;
}

.custom-range {
  max-width: 380px;
}

.layout-main {
  flex: 1;
  min-width: 0;
}

@media (max-width: 900px) {
  .layout-aside {
    width: 64px;
  }

  .brand-text {
    display: none;
  }

  .brand {
    justify-content: center;
    padding: 14px 0;
  }

  .layout-menu {
    --el-menu-item-padding-left: 18px;
  }

  .custom-range {
    display: none;
  }
}
</style>
