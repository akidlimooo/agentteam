"""v2.5 性能基准造数脚本（仅用于测试/基准库）。

用法（在 backend 目录执行）：
    ..\\.venv\\Scripts\\python.exe scripts\\seed_perf_data.py --preset depth --clean
    ..\\.venv\\Scripts\\python.exe scripts\\seed_perf_data.py --instances 100 --days 7

1.2 取证新增：--blocking-ratio 0.4 可按比例放大被阻塞会话（最坏阻塞场景）。

预设：
    depth    1 实例 × 31 天 × 每 tick 20 会话（单实例深数据）
    breadth  100 实例 × 7 天 × 每 tick 1 会话（多实例广度）

安全约束：默认只允许库名包含 test 的数据库执行；确需在其它库执行时加 --force。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg

# 允许以 `python scripts/seed_perf_data.py` 直接运行时导入后端包（分区补建复用应用实现）
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import partitions  # noqa: E402

# 概览接口使用的指标清单（与 app/api/instance_detail.py 的 OVERVIEW_METRICS 保持一致）
METRIC_NAMES = (
    "connections_total",
    "sessions_active",
    "blocking_sessions",
    "qps",
    "tps",
    "cache_hit_ratio",
    "slow_queries",
    "connections_used_pct",
    "capacity_used_pct",
    "database_size_bytes",
)

SESSION_COLUMNS = [
    "ts", "instance_id", "session_id", "db_user", "client_addr", "status",
    "wait_event", "wait_class", "wait_resource", "wait_ms",
    "blocking_session_id", "sql_hash", "run_time_s",
    "database_name", "cpu_delta_ms", "logical_reads_delta",
    "sql_template_hash",
]

METRIC_COLUMNS = ["ts", "instance_id", "metric_name", "value"]

DEFAULT_DSN = "postgresql://postgres@127.0.0.1:55432/dbops_test"


def aligned_now(interval: int = 5) -> datetime:
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return now - timedelta(seconds=now.second % interval)


def _metric_value(name: str, tick: int, sessions_per_tick: int) -> float:
    if name == "sessions_active":
        return float(sessions_per_tick)
    if name == "blocking_sessions":
        return 1.0
    if name == "connections_total":
        return float(50 + tick % 20)
    if name == "qps":
        return float(100 + tick % 97)
    if name == "tps":
        return float(20 + tick % 13)
    if name == "cache_hit_ratio":
        return 95.0 + (tick % 40) / 10
    if name == "slow_queries":
        return float(tick % 5)
    if name == "connections_used_pct":
        return 30.0 + tick % 20
    if name == "capacity_used_pct":
        return 40.0 + tick % 15
    return float(1_000_000_000 + tick)


async def create_instances(
    pool: asyncpg.Pool,
    count: int,
    *,
    db_type: str = "sqlserver",
    prefix: str = "perf",
) -> list[int]:
    """创建基准实例（含 instance_status 行），返回实例 id 列表。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    ids: list[int] = []
    for index in range(count):
        instance_id = await pool.fetchval(
            "INSERT INTO instances (name, db_type, host, port, database_name, "
            "username, password_enc) VALUES ($1, $2, $3, $4, $5, $6, 'x') RETURNING id",
            f"{prefix}-{stamp}-{index}",
            db_type,
            "127.0.0.1",
            1433,
            "perfdb",
            "perfuser",
        )
        await pool.execute(
            "INSERT INTO instance_status (instance_id, last_success_at, last_collect_at) "
            "VALUES ($1, now(), now()) ON CONFLICT (instance_id) DO NOTHING",
            instance_id,
        )
        ids.append(int(instance_id))
    return ids


async def seed_templates(pool: asyncpg.Pool, template_count: int) -> None:
    rows = [(index + 1, f"SELECT * FROM perf_t{index} WHERE id = ?") for index in range(template_count)]
    await pool.executemany(
        "INSERT INTO sql_templates (hash, text) VALUES ($1, $2) ON CONFLICT (hash) DO NOTHING",
        rows,
    )
    await pool.executemany(
        "INSERT INTO sql_text (hash, text) VALUES ($1, $2) ON CONFLICT (hash) DO NOTHING",
        rows,
    )


async def seed_dataset(
    pool: asyncpg.Pool,
    instance_ids: list[int],
    *,
    days: int = 7,
    sessions_per_tick: int = 6,
    interval: int = 5,
    template_count: int = 20,
    end: datetime | None = None,
    batch_size: int = 40_000,
    with_metrics: bool = True,
    blocking_ratio: float = 0.0,
) -> dict[str, object]:
    """为指定实例生成 5 秒对齐的指标与会话快照。

    默认（blocking_ratio=0）每个采集时刻只有最后一个会话被 s1 阻塞，
    因此每个时刻的「被阻塞数」为 1，阻塞筛选（含阻塞者）应有 2 行。

    blocking_ratio > 0 时按比例放大被阻塞会话数（最坏阻塞场景取证用）：
    末尾 round(ratio * sessions_per_tick) 个会话被前面的会话轮转阻塞，
    阻塞者自身不被阻塞，用于评估大区间阻塞筛选的扫描成本。
    """
    end = end or aligned_now(interval)
    start = end - timedelta(days=days)
    ticks = int((end - start).total_seconds() // interval)
    template_count = max(1, min(template_count, sessions_per_tick))
    # 按造数时间范围补建 session_snapshots 日分区：7 天深度造数会覆盖已过期分区
    start_day = start.astimezone(timezone.utc).date()
    end_day = end.astimezone(timezone.utc).date()
    await partitions.ensure_partitions_for_days(
        pool,
        "session_snapshots",
        [start_day + timedelta(days=offset) for offset in range((end_day - start_day).days + 1)],
    )
    await seed_templates(pool, template_count)

    if blocking_ratio > 0:
        blocked_count = max(1, round(blocking_ratio * sessions_per_tick))
        blocked_count = min(blocked_count, max(sessions_per_tick - 1, 1))
        blocker_count = max(sessions_per_tick - blocked_count, 1)
    else:
        blocked_count = 1 if sessions_per_tick >= 2 else 0
        blocker_count = 1

    session_batch: list[tuple] = []
    metric_batch: list[tuple] = []

    async def flush() -> None:
        if session_batch:
            await pool.copy_records_to_table(
                "session_snapshots", records=session_batch, columns=SESSION_COLUMNS
            )
            session_batch.clear()
        if metric_batch:
            await pool.copy_records_to_table(
                "metrics", records=metric_batch, columns=METRIC_COLUMNS
            )
            metric_batch.clear()

    for instance_id in instance_ids:
        for tick in range(ticks):
            ts = start + timedelta(seconds=tick * interval)
            for name in METRIC_NAMES:
                if not with_metrics:
                    break
                metric_batch.append(
                    (ts, instance_id, name, _metric_value(name, tick, sessions_per_tick))
                )
            for index in range(sessions_per_tick):
                session_id = f"s{index + 1}"
                if blocking_ratio > 0:
                    blocked = sessions_per_tick >= 2 and index >= sessions_per_tick - blocked_count
                    blocker = f"s{index % blocker_count + 1}" if blocked else None
                else:
                    blocked = index == sessions_per_tick - 1 and sessions_per_tick >= 2
                    blocker = "s1" if blocked else None
                session_batch.append(
                    (
                        ts,
                        instance_id,
                        session_id,
                        "app",
                        f"10.0.1.{index % 5 + 1}",
                        "running",
                        "enq: TX - row lock contention" if blocked else "CXPACKET",
                        "LOCK" if blocked else "OTHER",
                        "lock" if blocked else "cpu",
                        100 + tick % 900,
                        blocker,
                        index % template_count + 1,
                        60.0,
                        "perfdb",
                        10 + index,
                        100 + index,
                        index % template_count + 1,
                    )
                )
            if len(session_batch) >= batch_size or len(metric_batch) >= batch_size:
                await flush()
    await flush()
    await pool.execute("ANALYZE session_snapshots")
    if with_metrics:
        await pool.execute("ANALYZE metrics")
    return {
        "start": start,
        "end": end,
        "ticks": ticks,
        "instance_ids": instance_ids,
        "session_rows": ticks * sessions_per_tick * len(instance_ids),
        "metric_rows": ticks * len(METRIC_NAMES) * len(instance_ids),
        "templates": template_count,
        "sessions_per_tick": sessions_per_tick,
        "blocking_ratio": blocking_ratio,
    }


async def truncate_all(pool: asyncpg.Pool) -> None:
    await pool.execute(
        "TRUNCATE session_snapshots, wait_events, metrics, wait_summary, metric_summary, "
        "sql_text, sql_templates, instance_status, instances RESTART IDENTITY CASCADE"
    )


async def main() -> None:
    parser = argparse.ArgumentParser(description="v2.5 性能基准造数")
    parser.add_argument("--dsn", default=DEFAULT_DSN)
    parser.add_argument("--preset", choices=["depth", "breadth", "custom"], default="custom")
    parser.add_argument("--instances", type=int, default=1)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--sessions-per-tick", type=int, default=6)
    parser.add_argument(
        "--blocking-ratio",
        type=float,
        default=0.0,
        help="被阻塞会话占比（0~1）；0 表示沿用“每时刻 1 个被阻塞会话”的默认造数",
    )
    parser.add_argument("--interval", type=int, default=5)
    parser.add_argument("--db-type", default="sqlserver")
    parser.add_argument("--clean", action="store_true", help="先清空时序与实例表")
    parser.add_argument("--force", action="store_true", help="允许在非测试库执行")
    args = parser.parse_args()

    if args.preset == "depth":
        args.instances, args.days, args.sessions_per_tick = 1, 31, 20
    elif args.preset == "breadth":
        args.instances, args.days, args.sessions_per_tick = 100, 7, 1

    database = args.dsn.rsplit("/", 1)[-1].split("?")[0]
    if "test" not in database.lower() and not args.force:
        raise SystemExit(f"拒绝在非测试库 {database} 执行；确需执行请加 --force")

    pool = await asyncpg.create_pool(dsn=args.dsn, min_size=1, max_size=4)
    try:
        if args.clean:
            await truncate_all(pool)
        ids = await create_instances(pool, args.instances, db_type=args.db_type)
        result = await seed_dataset(
            pool,
            ids,
            days=args.days,
            sessions_per_tick=args.sessions_per_tick,
            interval=args.interval,
            blocking_ratio=args.blocking_ratio,
        )
        print(
            f"造数完成：实例 {len(ids)} 个，窗口 {result['start']} ~ {result['end']}，"
            f"采集点 {result['ticks']}，会话 {result['session_rows']} 行，"
            f"指标 {result['metric_rows']} 行，阻塞占比 {result['blocking_ratio']}"
        )
        print("实例 ID：", ids)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
