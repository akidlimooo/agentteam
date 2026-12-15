import { afterEach, describe, expect, it, vi } from 'vitest'
import { apiClient } from '@/api/client'
import { assetsApi } from '@/api/assets'

describe('assetsApi.reorderGroups（v2.1）', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('按数据库类型与形态提交完整 id 顺序', async () => {
    const put = vi.spyOn(apiClient, 'put').mockResolvedValue({ data: { updated: 3 } } as never)

    const response = await assetsApi.reorderGroups('oracle', 'cluster', [3, 1, 2])

    expect(put).toHaveBeenCalledWith('/assets/groups/order', {
      db_type: 'oracle',
      form: 'cluster',
      group_ids: [3, 1, 2],
    })
    expect(response.data.updated).toBe(3)
  })

  it('不同形态使用相同路径但携带各自 form', async () => {
    const put = vi.spyOn(apiClient, 'put').mockResolvedValue({ data: { updated: 2 } } as never)

    await assetsApi.reorderGroups('mysql', 'master_slave', [9, 8])

    expect(put).toHaveBeenCalledWith('/assets/groups/order', {
      db_type: 'mysql',
      form: 'master_slave',
      group_ids: [9, 8],
    })
  })
})

describe('assetsApi 自定义录入实例（v2.1-E3）', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('新增自定义实例使用组内 custom-instances 路径', async () => {
    const post = vi.spyOn(apiClient, 'post').mockResolvedValue({ data: { id: 1 } } as never)

    await assetsApi.createCustomInstance(7, {
      name: 'legacy-ora-01',
      db_type: 'oracle',
      host: '10.0.9.9',
      port: 1521,
      database_name: 'LEGACY',
    })

    expect(post).toHaveBeenCalledWith('/assets/groups/7/custom-instances', {
      name: 'legacy-ora-01',
      db_type: 'oracle',
      host: '10.0.9.9',
      port: 1521,
      database_name: 'LEGACY',
    })
  })

  it('编辑与移除自定义实例携带实例 id', async () => {
    const patch = vi.spyOn(apiClient, 'patch').mockResolvedValue({ data: {} } as never)
    const del = vi.spyOn(apiClient, 'delete').mockResolvedValue({ data: {} } as never)

    await assetsApi.updateCustomInstance(7, 3, { name: 'legacy-ora-02' })
    await assetsApi.removeCustomInstance(7, 3)

    expect(patch).toHaveBeenCalledWith('/assets/groups/7/custom-instances/3', {
      name: 'legacy-ora-02',
    })
    expect(del).toHaveBeenCalledWith('/assets/groups/7/custom-instances/3')
  })
})
