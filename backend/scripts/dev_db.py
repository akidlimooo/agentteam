"""开发环境辅助脚本：确保本地测试数据库存在。"""

from __future__ import annotations

import asyncio

import asyncpg

HOST = "127.0.0.1"
PORT = 55432
USER = "postgres"


async def main() -> None:
    conn = await asyncpg.connect(host=HOST, port=PORT, user=USER, database="postgres")
    for db in ("dbops", "dbops_test"):
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", db)
        if not exists:
            await conn.execute(f'CREATE DATABASE "{db}"')
            print(f"created database {db}")
    await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
