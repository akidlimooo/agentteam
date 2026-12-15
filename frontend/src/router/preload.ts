/**
 * 路由级代码分割：页面组件按需加载，并提供跳转前预取能力。
 *
 * - 路由表直接复用这里的 loader，保证「预取」与「实际跳转」命中同一份模块缓存；
 * - 菜单 hover / 空闲时间预取高频页面，减少点击后等待首个 chunk 的时间。
 */

export const loadLogin = () => import('@/views/LoginView.vue')
export const loadDashboard = () => import('@/views/DashboardView.vue')
export const loadInstancesModule = () => import('@/views/InstancesModuleView.vue')
export const loadInstances = () => import('@/views/InstancesView.vue')
export const loadAssetsModule = () => import('@/views/AssetsModuleView.vue')
export const loadAssets = () => import('@/views/AssetsView.vue')
export const loadInstanceDetail = () => import('@/views/InstanceDetailView.vue')
export const loadAiReports = () => import('@/views/AiReportsView.vue')
export const loadAiReportDetail = () => import('@/views/AiReportDetailView.vue')
export const loadSettings = () => import('@/views/SettingsView.vue')

/** 高频页面（点击菜单前预取），顺序即空闲预取顺序。 */
export const PRELOAD_PATHS = ['/instances', '/ai-reports', '/settings'] as const

/** 预取指定路径对应的页面 chunk；重复调用命中浏览器模块缓存，不会重复下载。 */
export function preloadRoute(path: string): void {
  const tasks: Array<() => Promise<unknown>> = []
  if (path === '/login') {
    tasks.push(loadLogin)
  } else if (path === '/' || path === '') {
    tasks.push(loadDashboard)
  } else if (/^\/instances\/\d+/.test(path)) {
    tasks.push(loadInstanceDetail)
  } else if (path.startsWith('/instances')) {
    tasks.push(loadInstancesModule, loadInstances)
  } else if (path.startsWith('/assets')) {
    tasks.push(loadAssetsModule, loadAssets)
  } else if (/^\/ai-reports\/\d+/.test(path)) {
    tasks.push(loadAiReportDetail)
  } else if (path.startsWith('/ai-reports')) {
    tasks.push(loadAiReports)
  } else if (path.startsWith('/settings')) {
    tasks.push(loadSettings)
  }
  for (const task of tasks) {
    // 预取失败不影响后续实际跳转（跳转时会重新加载并暴露真实错误）
    task().catch(() => undefined)
  }
}

/** 浏览器空闲时预取高频页面，避免抢占首屏资源。 */
export function preloadFrequentRoutes(): void {
  const run = () => {
    for (const path of PRELOAD_PATHS) preloadRoute(path)
  }
  const idle = (window as unknown as { requestIdleCallback?: (cb: () => void) => number })
    .requestIdleCallback
  if (typeof idle === 'function') {
    idle(run)
  } else {
    window.setTimeout(run, 1500)
  }
}
