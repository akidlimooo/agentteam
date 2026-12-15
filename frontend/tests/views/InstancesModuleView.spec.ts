import { afterEach, describe, expect, it } from 'vitest'
import { nextTick } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import ElementPlus from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'
import InstancesModuleView from '@/views/InstancesModuleView.vue'

const makeChild = (label: string) => ({ template: `<div data-test="${label}">${label}</div>` })
// 与真实布局一致：由 RouterView 渲染模块容器，避免直接挂载造成路由递归渲染
const RouterHost = { template: '<RouterView />' }

const mountedWrappers: ReturnType<typeof mount>[] = []

function createTestRouter() {
  return createRouter({
    history: createMemoryHistory(),
    routes: [
      {
        path: '/instances',
        component: InstancesModuleView,
        children: [
          { path: '', redirect: '/instances/oracle' },
          { path: 'oracle', name: 'instances-oracle', component: makeChild('oracle-child') },
          { path: 'mysql', name: 'instances-mysql', component: makeChild('mysql-child') },
          {
            path: 'postgresql',
            name: 'instances-postgresql',
            component: makeChild('pg-child'),
          },
          {
            path: 'sqlserver',
            name: 'instances-sqlserver',
            component: makeChild('mssql-child'),
          },
        ],
      },
      { path: '/instances/:id', name: 'instance-detail', component: makeChild('detail') },
    ],
  })
}

async function mountModule(path = '/instances') {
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

describe('InstancesModuleView 实例管理类型子页容器（v1.2）', () => {
  it('渲染四个类型页签，默认落在 Oracle 子页', async () => {
    const { wrapper, router } = await mountModule('/instances')

    const labels = wrapper.findAll('.el-tabs__item').map((item) => item.text())
    expect(labels).toEqual(['Oracle', 'MySQL', 'PostgreSQL', 'SQL Server'])
    expect(router.currentRoute.value.name).toBe('instances-oracle')
    expect(router.currentRoute.value.path).toBe('/instances/oracle')
    expect(wrapper.find('[data-test="oracle-child"]').exists()).toBe(true)
    expect(wrapper.findAll('.el-tabs__item')[0].classes()).toContain('is-active')
  })

  it('点击页签切换到对应类型子路由', async () => {
    const { wrapper, router } = await mountModule('/instances')

    await clickTab(wrapper, 'MySQL')

    expect(router.currentRoute.value.name).toBe('instances-mysql')
    expect(router.currentRoute.value.path).toBe('/instances/mysql')
    expect(wrapper.find('[data-test="mysql-child"]').exists()).toBe(true)
    expect(wrapper.findAll('.el-tabs__item')[1].classes()).toContain('is-active')
  })

  it('直接访问类型子路由时页签跟随；实例详情路由不受影响', async () => {
    const { wrapper, router } = await mountModule('/instances/postgresql')
    expect(wrapper.findAll('.el-tabs__item')[2].classes()).toContain('is-active')

    await router.push('/instances/12')
    await flushPromises()
    expect(router.currentRoute.value.name).toBe('instance-detail')
    expect(wrapper.find('[data-test="detail"]').exists()).toBe(true)
  })
})
