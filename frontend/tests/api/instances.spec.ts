import { describe, expect, it } from 'vitest'
import { DB_TYPES, DEFAULT_PORTS, defaultPortFor } from '@/api/instances'

describe('DB_TYPES', () => {
  it('数据库类型下拉顺序为 Oracle > MySQL > PostgreSQL > SQL Server', () => {
    expect(DB_TYPES.map((item) => item.value)).toEqual([
      'oracle',
      'mysql',
      'postgresql',
      'sqlserver',
    ])
    expect(DB_TYPES.map((item) => item.label)).toEqual([
      'Oracle',
      'MySQL',
      'PostgreSQL',
      'SQL Server',
    ])
  })
})

describe('defaultPortFor', () => {
  it('返回各数据库类型的默认端口', () => {
    expect(DEFAULT_PORTS).toEqual({
      oracle: 1521,
      mysql: 3306,
      postgresql: 5432,
      sqlserver: 1433,
    })
    expect(defaultPortFor('oracle')).toBe(1521)
    expect(defaultPortFor('mysql')).toBe(3306)
    expect(defaultPortFor('postgresql')).toBe(5432)
    expect(defaultPortFor('sqlserver')).toBe(1433)
  })

  it('未知类型返回 undefined', () => {
    expect(defaultPortFor('unknown')).toBeUndefined()
  })
})

