"""1.2 P0 取证：四个时间范围会话汇总/原始接口基准（仅测试库使用）。

用法（在 backend 目录执行）：
    ..\\.venv\\Scripts\\python.exe scripts\\bench_session_raw.py --dsn postgresql://postgres@127.0.0.1:55432/dbops_bench_test --repeat 5 --explain

输出：
    1. 每个时间范围 × 接口的状态码、X-Elapsed-Ms（P50/P95）、total、返回条数；
    2. 「汇总 + 原始并发」模拟前端进入会话页的真实负载；
    3. --explain 时对最慢的计数/当页 SQL 执行 EXPLAIN (ANALYZE, BUFFERS)；
    4. --csv 指定的明细 CSV（默认 /tmp/session_raw_bench.csv），可重复执行对比。

安全约束：只允许库名包含 test 的连接串执行；不改业务代码，只做只读查询。
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import statistics
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import asyncpg
import httpx

from app.core.config import Settings
from app.main import create_app

LOCAL_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_DSN = "postgresql://postgres@127.0.0.1:55432/dbops_bench_test"
RANGE_KEYS = ("today", "yesterday", "beforeYesterday", "7d")


def _sqlalchemy_dsn(dsn: str) -> str:
    if dsn.startswith("postgresql+asyncpg://"):
        return dsn
    return dsn.replace("postgresql://", "postgresql+asyncpg://", 1)


def _ranges(now: datetime) -> dict[str, tuple[datetime, datetime]]:
    """与前端 resolveRange 一致：今天/昨天/前天为自然日，近七天为含今天的近 7 个自然日。"""
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    before = today - timedelta(days=2)
    week = today - timedelta(days=6)
    return {
        "today": (today, now),
        "yesterday": (yesterday, today),
        "beforeYesterday": (before, yesterday),
        "7d": (week, now),
    }


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * ratio))))
    return ordered[index]


class RecordingPool:
    """记录 SQL 的池代理：取证时捕获 count/当页 SQL，供 EXPLAIN 复用。"""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.calls.append((sql, args))
        return await self._pool.fetch(sql, *args)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        return await self._pool.fetchval(sql, *args)

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        self.calls.append((sql, args))
        return await self._pool.fetchrow(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._pool, name)


async def _timed(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        response = await client.get(url, headers=headers)
    except Exception as exc:  # noqa: BLE001 - 取证脚本记录异常即可
        return {
            "status": 0,
            "wall_ms": (time.perf_counter() - started) * 1000,
            "x_elapsed_ms": "",
            "total": "",
            "items": "",
            "error": type(exc).__name__ + ": " + str(exc)[:200],
        }
    wall_ms = (time.perf_counter() - started) * 1000
    body: dict[str, Any] = {}
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 - 非 JSON 响应只记录原始文本
        body = {"detail": response.text[:200]}
    return {
        "status": response.status_code,
        "wall_ms": wall_ms,
        "x_elapsed_ms": float(response.headers["X-Elapsed-Ms"]) if "X-Elapsed-Ms" in response.headers else "",
        "total": body.get("total", ""),
        "items": len(body.get("items") or []),
        "error": "" if response.status_code == 200 else str(body.get("detail", ""))[:200],
    }


def _build_cases(instance_id: int, window: tuple[datetime, datetime]) -> list[tuple[str, str]]:
    start, end = (value.isoformat() for value in window)
    # 时区偏移里的 "+" 必须在查询串中转义，否则会被 FastAPI 解析成空格
    stamp = urlencode({"start": start, "end": end})
    raw = f"/api/instances/{instance_id}/session-raw?{stamp}"
    summary = f"/api/instances/{instance_id}/session-summary?{stamp}"
    return [
        ("raw_blocking_p1", f"{raw}&blocking_only=true&page=1&page_size=100"),
        (
            "raw_blocking_p2_wait_sort",
            f"{raw}&blocking_only=true&page=2&page_size=100&sort_by=wait_ms&sort_order=desc",
        ),
        ("summary_p1", f"{summary}&page=1&page_size=100"),
    ]


async def _explain(conn: asyncpg.Connection, sql: str, args: tuple[Any, ...], label: str) -> str:
    """EXPLAIN 用独立连接（不设 command_timeout），避免超时把取证脚本打断。"""
    try:
        rows = await conn.fetch("EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) " + sql, *args)
    except Exception as exc:  # noqa: BLE001 - 取证失败也要留下记录
        text = f"EXPLAIN {label} 失败：{type(exc).__name__}: {exc}"
        print("\n" + text)
        return text
    text = "\n".join(row[0] for row in rows)
    print(f"\n===== EXPLAIN {label} =====")
    print(text)
    return text


async def _db_info(pool: asyncpg.Pool) -> None:
    size = await pool.fetchval("SELECT pg_size_pretty(pg_total_relation_size('session_snapshots'))")
    rows = await pool.fetchval("SELECT count(*) FROM session_snapshots")
    print(f"\n[库信息] session_snapshots 行数={rows} 总大小={size}")
    indexes = await pool.fetch(
        "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'session_snapshots' ORDER BY indexname"
    )
    for row in indexes:
        print("  " + row["indexdef"])


async def main() -> None:
    parser = argparse.ArgumentParser(description="1.2 P0 会话接口基准")
    parser.add_argument("--dsn", default=DEFAULT_DSN)
    parser.add_argument("--instance-id", type=int, default=0, help="默认取快照最多的实例")
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--csv", default="/tmp/session_raw_bench.csv")
    parser.add_argument("--explain", action="store_true", help="对阻塞原始查询执行 EXPLAIN ANALYZE")
    parser.add_argument("--explain-out", default="/tmp/session_raw_explain.txt")
    args = parser.parse_args()

    database = args.dsn.rsplit("/", 1)[-1].split("?")[0]
    if "test" not in database.lower():
        raise SystemExit(f"拒绝在非测试库 {database} 执行；请使用名称包含 test 的基准库")

    settings = Settings(
        database_url=_sqlalchemy_dsn(args.dsn),
        data_dir="/tmp/bench-data",
        backup_dir="/tmp/bench-data/backups",
        jwt_secret="bench-secret",
        enable_scheduler=False,
        enable_maintenance=False,
        bootstrap_admin_user="admin",
        bootstrap_admin_password="admin123",
    )
    app = create_app(settings)
    records: list[dict[str, Any]] = []
    explains: list[str] = []

    async with app.router.lifespan_context(app):
        storage = app.state.storage
        real_pool: asyncpg.Pool = storage.pool
        instance_id = args.instance_id or int(
            await real_pool.fetchval(
                "SELECT instance_id FROM session_snapshots GROUP BY instance_id ORDER BY count(*) DESC LIMIT 1"
            )
            or 0
        )
        if not instance_id:
            raise SystemExit("基准库没有会话快照，请先运行 scripts/seed_perf_data.py")
        await _db_info(real_pool)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://bench", timeout=120.0) as client:
            login = await client.post(
                "/api/auth/login", json={"username": "admin", "password": "admin123"}
            )
            if login.status_code != 200:
                raise SystemExit(f"登录失败：{login.status_code} {login.text[:200]}")
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            windows = _ranges(datetime.now(LOCAL_TZ))

            for key in RANGE_KEYS:
                for name, url in _build_cases(instance_id, windows[key]):
                    for run in range(1, args.repeat + 1):
                        outcome = await _timed(client, url, headers)
                        records.append({"range": key, "case": name, "run": run, **outcome})
                        print(
                            f"{key:16s} {name:26s} run={run} status={outcome['status']} "
                            f"x_ms={outcome['x_elapsed_ms']} total={outcome['total']} "
                            f"items={outcome['items']} {outcome['error']}"
                        )

            # 模拟前端进入会话页：汇总 + 原始并发
            for key in RANGE_KEYS:
                summary_url = _build_cases(instance_id, windows[key])[2][1]
                raw_url = _build_cases(instance_id, windows[key])[0][1]
                for run in range(1, args.repeat + 1):
                    started = time.perf_counter()
                    pair = await asyncio.gather(
                        _timed(client, summary_url, headers),
                        _timed(client, raw_url, headers),
                    )
                    elapsed = (time.perf_counter() - started) * 1000
                    for name, outcome in zip(("summary_p1", "raw_blocking_p1"), pair):
                        records.append(
                            {
                                "range": key,
                                "case": f"concurrent_{name}",
                                "run": run,
                                **outcome,
                                "wall_ms": elapsed,
                            }
                        )
                    print(
                        f"{key:16s} concurrent run={run} both_ms={elapsed:.0f} "
                        f"summary={pair[0]['status']}/{pair[0]['x_elapsed_ms']} "
                        f"raw={pair[1]['status']}/{pair[1]['x_elapsed_ms']}"
                    )

            if args.explain:
                proxy = RecordingPool(real_pool)
                storage.pool = proxy
                try:
                    proxy.calls.clear()
                    await _timed(
                        client, _build_cases(instance_id, windows["7d"])[0][1] + "&refresh=true", headers
                    )
                finally:
                    storage.pool = real_pool
                trace_conn = await asyncpg.connect(dsn=args.dsn, command_timeout=None)
                try:
                    for sql, call_args in proxy.calls:
                        stripped = sql.lstrip()
                        if stripped.startswith("SELECT count(*)"):
                            explains.append(
                                await _explain(trace_conn, sql, call_args, "7d blocking count")
                            )
                        elif stripped.startswith("SELECT s.ts"):
                            explains.append(
                                await _explain(trace_conn, sql, call_args, "7d blocking page")
                            )
                finally:
                    await trace_conn.close()

    print("\n===== 汇总（X-Elapsed-Ms） =====")
    for key in RANGE_KEYS:
        for name, _ in _build_cases(instance_id, (datetime.now(LOCAL_TZ),) * 2):
            sample = [
                float(row["x_elapsed_ms"])
                for row in records
                if row["range"] == key and row["case"] == name and row["x_elapsed_ms"] != ""
            ]
            statuses = {row["status"] for row in records if row["range"] == key and row["case"] == name}
            if sample:
                print(
                    f"{key:16s} {name:26s} status={sorted(statuses)} "
                    f"P50={_percentile(sample, 0.5):.0f}ms P95={_percentile(sample, 0.95):.0f}ms "
                    f"max={max(sample):.0f}ms n={len(sample)}"
                )

    csv_path = Path(args.csv)
    fieldnames = ["range", "case", "run", "status", "wall_ms", "x_elapsed_ms", "total", "items", "error"]
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
    print(f"\nCSV 已写入 {csv_path}")

    if explains:
        explain_path = Path(args.explain_out)
        explain_path.write_text("\n\n".join(explains), encoding="utf-8")
        print(f"EXPLAIN 已写入 {explain_path}")
    print("完成：实例", instance_id, "重复", args.repeat, "次")


if __name__ == "__main__":
    asyncio.run(main())
