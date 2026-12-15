import { afterEach, describe, expect, it } from 'vitest'
import { nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'
import AssetsModuleView from '@/views/AssetsModuleView.vue'

const makeChild = (label: string) => ({ template: `<div data-test="${label}">${label}</div>` })
// 与真实布局一致：由 RouterView 渲染模块容器，避免直接挂载造成路由递归渲染
const RouterHost = { template: '<RouterView />' }

const mountedWrappers: ReturnType<typeof mount>[] = []

function createTestRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      {
        path: '/assets',
        component: AssetsModuleView,
        children: [
          { path: '', redirect: '/assets/oracle' },
          { path: 'oracle', name: 'assets-oracle', component: makeChild('oracle-child') },
          { path: 'mysql', name: 'assets-mysql', component: makeChild('mysql-child') },
          { path: 'postgresql', name: 'assets-postgresql', component: makeChild('pg-child') },
          { path: 'sqlserver', name: 'assets-sqlserver', component: makeChild('mssql-child') },
          { path: 'summary', redirect: '/assets/oracle' },
        ],
      },
      { path: '/summary', redirect: '/assets/oracle' },
    ],
  })
}

async function mountModule(path = '/assets') {
  const router = createTestRouter()
  await router.push(path)
  await router.isReady()
  const wrapper = mount(RouterHost, {
    global: { plugins: [ElementPlus, router] },
    attachTo: document.body,
  })
  mountedWrappers.push(wrapper)
  await flushPromises()
  return { wrapper, router }
}

async function clickTab(wrapper: ReturnType<typeof mount>, label: string) {
  for (let i = 0; i < 10; i += 1) {
    const target = wrapper.findAll('.el-tabs__item').find((item) => item.text() === label)
    if (target) {
      await target.trigger('click')
      await flushPromises()
      await nextTick()
      return
    }
    await flushPromises()
    await nextTick()
  }
  throw new Error(`未找到页签：${label}`)
}

afterEach(() => {
  while (mountedWrappers.length > 0) mountedWrappers.pop()?.unmount()
  document.body.innerHTML = ''
})

describe('AssetsModuleView 资产管理类型子页容器（v1.2）', () => {
  it('渲染四个类型页签，默认落在 Oracle 子页', async () => {
    const { wrapper, router } = await mountModule('/assets')

    const labels = wrapper.findAll('.el-tabs__item').map((item) => item.text())
    expect(labels).toEqual(['Oracle', 'MySQL', 'PostgreSQL', 'SQL Server'])
    expect(router.currentRoute.value.name).toBe('assets-oracle')
    expect(router.currentRoute.value.path).toBe('/assets/oracle')
    expect(wrapper.find('[data-test="oracle-child"]').exists()).toBe(true)
    expect(wrapper.findAll('.el-tabs__item')[0].classes()).toContain('is-active')
  })

  it('点击页签切换到对应类型子路由', async () => {
    const { wrapper, router } = await mountModule('/assets')

    await clickTab(wrapper, 'SQL Server')

    expect(router.currentRoute.value.name).toBe('assets-sqlserver')
    expect(router.currentRoute.value.path).toBe('/assets/sqlserver')
    expect(wrapper.find('[data-test="mssql-child"]').exists()).toBe(true)
    expect(wrapper.findAll('.el-tabs__item')[3].classes()).toContain('is-active')
  })

  it('直接访问类型子路由时页签跟随', async () => {
    const { wrapper, router } = await mountModule('/assets/mysql')

    expect(router.currentRoute.value.name).toBe('assets-mysql')
    expect(wrapper.findAll('.el-tabs__item')[1].classes()).toContain('is-active')
    expect(wrapper.find('[data-test="mysql-child"]').exists()).toBe(true)
  })

  it('信息汇总移除后，/assets/summary 与旧 /summary 都回到 /assets/oracle', async () => {
    const { wrapper, router } = await mountModule('/assets/summary')
    expect(router.currentRoute.value.path).toBe('/assets/oracle')
    expect(router.currentRoute.value.name).toBe('assets-oracle')
    expect(wrapper.find('[data-test="oracle-child"]').exists()).toBe(true)

    await router.push('/summary')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/assets/oracle')
    expect(wrapper.findAll('.el-tabs__item').map((item) => item.text())).toEqual([
      'Oracle',
      'MySQL',
      'PostgreSQL',
      'SQL Server',
    ])
  })
})
