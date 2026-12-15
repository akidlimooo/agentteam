import { createRouter, createWebHistory } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { setUnauthorizedHandler } from '@/api/client'
import AppLayout from '@/layouts/AppLayout.vue'
import {
  loadAiReportDetail,
  loadAiReports,
  loadAssets,
  loadAssetsModule,
  loadDashboard,
  loadInstanceDetail,
  loadInstances,
  loadInstancesModule,
  loadLogin,
  loadSettings,
} from './preload'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/login',
      name: 'login',
      component: loadLogin,
      meta: { public: true, title: '登录' },
    },
    {
      path: '/',
      component: AppLayout,
      children: [
        { path: '', name: 'dashboard', component: loadDashboard, meta: { title: '总览仪表盘' } },
        {
          // 实例管理模块：按数据库类型拆四个子页（v1.2），类型由路由 props 固定
          path: 'instances',
          component: loadInstancesModule,
          children: [
            { path: '', redirect: '/instances/oracle' },
            {
              path: 'oracle',
              name: 'instances-oracle',
              component: loadInstances,
              props: { dbType: 'oracle' },
              meta: { title: 'Oracle 实例' },
            },
            {
              path: 'mysql',
              name: 'instances-mysql',
              component: loadInstances,
              props: { dbType: 'mysql' },
              meta: { title: 'MySQL 实例' },
            },
            {
              path: 'postgresql',
              name: 'instances-postgresql',
              component: loadInstances,
              props: { dbType: 'postgresql' },
              meta: { title: 'PostgreSQL 实例' },
            },
            {
              path: 'sqlserver',
              name: 'instances-sqlserver',
              component: loadInstances,
              props: { dbType: 'sqlserver' },
              meta: { title: 'SQL Server 实例' },
            },
          ],
        },
        {
          // 资产管理模块：按数据库类型拆四个子页（v1.2），类型由路由 props 固定
          path: 'assets',
          component: loadAssetsModule,
          children: [
            { path: '', redirect: '/assets/oracle' },
            {
              path: 'oracle',
              name: 'assets-oracle',
              component: loadAssets,
              props: { dbType: 'oracle' },
              meta: { title: 'Oracle 资产' },
            },
            {
              path: 'mysql',
              name: 'assets-mysql',
              component: loadAssets,
              props: { dbType: 'mysql' },
              meta: { title: 'MySQL 资产' },
            },
            {
              path: 'postgresql',
              name: 'assets-postgresql',
              component: loadAssets,
              props: { dbType: 'postgresql' },
              meta: { title: 'PostgreSQL 资产' },
            },
            {
              path: 'sqlserver',
              name: 'assets-sqlserver',
              component: loadAssets,
              props: { dbType: 'sqlserver' },
              meta: { title: 'SQL Server 资产' },
            },
            // 信息汇总已整体移除，旧地址直接回到默认子页
            { path: 'summary', redirect: '/assets/oracle' },
          ],
        },
        // 旧独立入口重定向，保证既有书签不 404
        { path: 'summary', redirect: '/assets/oracle' },
        {
          path: 'instances/:id',
          name: 'instance-detail',
          component: loadInstanceDetail,
          props: true,
          meta: { title: '实例详情' },
        },
        { path: 'ai-reports', name: 'ai-reports', component: loadAiReports, meta: { title: 'AI 诊断报告' } },
        {
          path: 'ai-reports/:id',
          name: 'ai-report-detail',
          component: loadAiReportDetail,
          props: true,
          meta: { title: '诊断报告详情' },
        },
        { path: 'settings', name: 'settings', component: loadSettings, meta: { title: '系统设置' } },
      ],
    },
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ],
})

router.beforeEach((to) => {
  const auth = useAuthStore()
  if (!auth.token) auth.restore()
  if (to.meta.public) {
    if (auth.isAuthenticated && to.name === 'login') {
      return { path: '/' }
    }
    return true
  }
  if (!auth.isAuthenticated) {
    return { path: '/login', query: { redirect: to.fullPath } }
  }
  return true
})

router.afterEach((to) => {
  const title = typeof to.meta.title === 'string' ? to.meta.title : ''
  document.title = title ? `${title} · AI 数据库智能运维平台` : 'AI 数据库智能运维平台'
})

setUnauthorizedHandler(() => {
  const auth = useAuthStore()
  auth.clear()
  if (router.currentRoute.value.name !== 'login') {
    router.replace({ path: '/login', query: { redirect: router.currentRoute.value.fullPath } })
  }
})

export default router
