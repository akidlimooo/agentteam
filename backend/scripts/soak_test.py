"""2.6 稳定性压测骨架：假采集器 + 并发查询 + 运行指标采样。

用途：在测试/预发环境模拟「N 个实例持续采集 + M 个并发查询」，观察
事件循环延迟、内存 RSS、asyncpg 连接池、写入缓冲是否平稳，用于验证
卡死修复效果（P1）与后续长稳压测（P4）。

用法（cwd backend）：
    ..\\.venv\\Scripts\\python.exe -m scripts.soak_test --instances 100 --concurrency 20 --duration 120
    ..\\.venv\\Scripts\\python.exe -m scripts.soak_test --instances 20 --duration 600 --out soak-20.csv

注意：
- 默认使用 dbops_soak 库（不存在时请先创建），脚本会清空其中业务表；
- 假采集器每实例固定 200ms 采集耗时，不连接真实数据库；
- 结束后输出 CSV 与汇总判定（延迟 P95、RSS 趋势、请求超时数）。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import logging
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy import text

from app.collectors.base import (
    BaseCollector,
    CollectionResult,
    InstanceConn,
    MetricSample,
    SessionSnapshot,
)
from app.core.config import Settings
from app.db.schema import init_schema
from app.main import create_app
from app.scheduler.engine import CollectorScheduler

DEFAULT_DSN = os.environ.get(
    "DBOPS_SOAK_DATABASE_URL",
    "postgresql+asyncpg://postgres@127.0.0.1:55432/dbops_soak",
)

RESET_TABLES = (
    "session_snapshots",
    "wait_events",
    "metrics",
    "wait_summary",
    "metric_summary",
    "sql_text",
    "sql_templates",
    "ai_reports",
    "instance_status",
    "instances",
)


class FakeCollector(BaseCollector):
    """假采集器：不连源库，固定延迟后返回固定会话/指标。"""

    db_type = "postgresql"

    def __init__(
        self,
        conn: InstanceConn,
        timeout_s: float,
        delay_s: float,
        sessions: int,
        fail_ratio: float = 0.0,
    ) -> None:
        super().__init__(conn, timeout_s)
        self.delay_s = delay_s
        self.session_count = sessions
        self.name = conn.database or "fake"
        # 故障注入：按主机地址稳定挑选一部分实例，每次都连接失败
        bucket = sum(int(part) for part in conn.host.split(".") if part.isdigit()) % 100
        self.fail = fail_ratio > 0 and bucket < int(fail_ratio * 100)

    async def collect(self) -> CollectionResult:
        if self.fail:
            raise ConnectionRefusedError("injected failure")
        return await super().collect()

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def fetch_version(self) -> str:
        return "fake-16"

    async def fetch_sessions(self) -> list[SessionSnapshot]:
        await asyncio.sleep(self.delay_s)
        base = int(time.time()) // 5
        return [
            SessionSnapshot(
                session_id=f"{self.name}-{base}-{i}",
                db_user="app",
                client_addr=f"10.0.0.{i % 250 + 1}",
                status="active",
                sql_text=f"select * from t_{i} where id = {base}",
                run_time_s=float(i),
                database_name="fakedb",
                cpu_time_ms=1000 + base + i,
                logical_reads=5000 + base + i,
                physical_reads=100 + i,
                physical_writes=10 + i,
            )
            for i in range(self.session_count)
        ]

    async def fetch_metrics(self) -> list[MetricSample]:
        base = int(time.time()) // 5
        return [
            MetricSample(name="sessions_active", value=float(self.session_count)),
            MetricSample(name="qps", value=float(base % 1000)),
        ]

    async def _fetch_error_log_lines(self, max_lines: int) -> list[str]:
        return [f"fake error log line {index}" for index in range(min(max_lines, 3))]


@dataclass
class Sample:
    ts: str
    rss_mb: float | None
    lag_avg_ms: float
    lag_max_ms: float
    pool_size: int
    pool_idle: int
    pool_max: int
    buffered_rows: int
    rows_written: int
    write_errors: int
    requests: int
    errors: int
    timeouts: int


@dataclass
class Stats:
    latencies: list[float] = field(default_factory=list)
    requests: int = 0
    errors: int = 0
    timeouts: int = 0
    status_codes: dict[int, int] = field(default_factory=dict)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="2.6 稳定性压测骨架")
    parser.add_argument("--instances", type=int, default=100, help="模拟实例数")
    parser.add_argument("--concurrency", type=int, default=20, help="并发查询客户端数")
    parser.add_argument("--duration", type=int, default=120, help="持续秒数")
    parser.add_argument("--sessions", type=int, default=20, help="每实例会话数")
    parser.add_argument("--collect-delay", type=float, default=0.2, help="单实例采集耗时（秒）")
    parser.add_argument("--failure-ratio", type=float, default=0.0, help="故障注入：采集失败实例占比 0~1")
    parser.add_argument("--sample-interval", type=float, default=10.0, help="指标采样间隔（秒）")
    parser.add_argument("--dsn", default=DEFAULT_DSN, help="测试库 SQLAlchemy DSN")
    parser.add_argument("--out", default="", help="CSV 输出路径（默认 soak-<实例数>-<时间戳>.csv）")
    parser.add_argument("--no-reset", action="store_true", help="不清空测试库业务表")
    return parser.parse_args()


def rss_mb() -> float | None:
    """读取当前进程 RSS（MB），跨平台尽力而为。"""
    if sys.platform.startswith("linux"):
        try:
            with open("/proc/self/status", encoding="utf-8") as handle:
                for line in handle:
                    if line.startswith("VmRSS:"):
                        return round(int(line.split()[1]) / 1024, 1)
        except OSError:
            return None
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            kernel32 = ctypes.WinDLL("kernel32.dll")
            psapi = ctypes.WinDLL("psapi.dll")
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            if psapi.GetProcessMemoryInfo(
                kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
            ):
                return round(counters.WorkingSetSize / 1048576, 1)
        except Exception:  # noqa: BLE001 - 取不到内存指标不影响压测
            return None
    return None


class LoopLagSampler:
    """事件循环延迟采样：每 0.5s 唤醒一次，比较实际等待与期望间隔。"""

    def __init__(self, interval: float = 0.5) -> None:
        self.interval = interval
        self.lags: list[float] = []
        self._task: asyncio.Task[None] | None = None
        self._running = False

    def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    async def _loop(self) -> None:
        loop = asyncio.get_running_loop()
        while self._running:
            started = loop.time()
            await asyncio.sleep(self.interval)
            elapsed = loop.time() - started
            self.lags.append(max((elapsed - self.interval) * 1000, 0.0))
            if len(self.lags) > 4000:
                del self.lags[:1000]

    def snapshot(self) -> tuple[float, float]:
        recent = self.lags[-60:] or [0.0]
        return statistics.fmean(recent), max(recent)


async def reset_tables(app) -> None:
    async with app.state.engine.begin() as conn:
        await conn.execute(
            text("TRUNCATE " + ", ".join(RESET_TABLES) + " RESTART IDENTITY CASCADE")
        )


async def seed_instances(app, count: int) -> None:
    cipher = app.state.cipher
    password_enc = cipher.encrypt("fake-password")
    async with app.state.engine.begin() as conn:
        for index in range(count):
            await conn.execute(
                text(
                    """
                    INSERT INTO instances (name, db_type, host, port, database_name,
                                           username, password_enc, enabled, sample_interval_s)
                    VALUES (:name, 'postgresql', :host, :port, 'fakedb',
                            'monitor', :password_enc, TRUE, 5)
                    ON CONFLICT (name) DO NOTHING
                    """
                ),
                {
                    "name": f"soak-{index + 1}",
                    "host": f"10.9.{index // 250}.{index % 250 + 1}",
                    "port": 6500 + index % 500,
                    "password_enc": password_enc,
                },
            )


async def worker(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    stats: Stats,
    deadline: float,
) -> None:
    endpoints = ("/api/health", "/api/instances", "/api/health/detail")
    index = 0
    while time.monotonic() < deadline:
        url = endpoints[index % len(endpoints)]
        index += 1
        started = time.perf_counter()
        try:
            response = await client.get(url, headers=headers, timeout=30.0)
            elapsed = (time.perf_counter() - started) * 1000
            stats.status_codes[response.status_code] = (
                stats.status_codes.get(response.status_code, 0) + 1
            )
            if response.status_code >= 500:
                stats.errors += 1
            elif response.status_code not in (200, 401, 404):
                stats.errors += 1
            else:
                stats.latencies.append(elapsed)
        except (httpx.TimeoutException, asyncio.TimeoutError):
            stats.timeouts += 1
        except Exception:  # noqa: BLE001 - 单次请求失败继续压测
            stats.errors += 1
        finally:
            stats.requests += 1
        await asyncio.sleep(0.05)


def pool_stats(storage: Any) -> tuple[int, int, int]:
    pool = getattr(storage, "pool", None)
    if pool is None:
        return 0, 0, 0
    with contextlib.suppress(Exception):
        return pool.get_size(), pool.get_idle_size(), pool.get_max_size()
    return 0, 0, 0


def buffered_rows(storage: Any) -> int:
    with contextlib.suppress(Exception):
        return storage.buffered_rows
    return 0


async def run(args: argparse.Namespace) -> int:
    settings = Settings(
        database_url=args.dsn,
        data_dir=os.path.join(os.getcwd(), "data-soak"),
        backup_dir=os.path.join(os.getcwd(), "data-soak", "backups"),
        jwt_secret="soak-secret",
        enable_scheduler=False,
        enable_maintenance=False,
        bootstrap_admin_user="admin",
        bootstrap_admin_password="admin123",
    )
    app = create_app(settings)
    # 压测会发起大量请求，关闭 httpx 逐请求日志，避免日志文件膨胀
    logging.getLogger().setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    stats = Stats()
    samples: list[Sample] = []

    async with app.router.lifespan_context(app):
        engine = app.state.engine
        await init_schema(engine)
        if not args.no_reset:
            await reset_tables(app)
        await seed_instances(app, args.instances)

        scheduler = CollectorScheduler(
            settings,
            app.state.storage,
            app.state.session_factory,
            app.state.cipher,
            collector_factory=lambda db_type, conn, timeout_s: FakeCollector(
                conn, timeout_s, args.collect_delay, args.sessions, args.failure_ratio
            ),
        )
        await scheduler.start()

        lag = LoopLagSampler()
        lag.start()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://soak") as client:
            login = await client.post(
                "/api/auth/login", json={"username": "admin", "password": "admin123"}
            )
            token = login.json().get("access_token", "") if login.status_code == 200 else ""
            headers = {"Authorization": f"Bearer {token}"} if token else {}

            deadline = time.monotonic() + args.duration
            workers = [
                asyncio.create_task(worker(client, headers, stats, deadline))
                for _ in range(args.concurrency)
            ]

            next_sample = time.monotonic()
            print(
                f"开始压测：实例 {args.instances}，并发 {args.concurrency}，时长 {args.duration}s",
                flush=True,
            )
            while time.monotonic() < deadline:
                await asyncio.sleep(max(min(args.sample_interval, deadline - time.monotonic()), 0))
                avg_lag, max_lag = lag.snapshot()
                size, idle, max_size = pool_stats(app.state.storage)
                samples.append(
                    Sample(
                        ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        rss_mb=rss_mb(),
                        lag_avg_ms=round(avg_lag, 2),
                        lag_max_ms=round(max_lag, 2),
                        pool_size=size,
                        pool_idle=idle,
                        pool_max=max_size,
                        buffered_rows=buffered_rows(app.state.storage),
                        rows_written=app.state.storage.rows_written,
                        write_errors=app.state.storage.write_errors,
                        requests=stats.requests,
                        errors=stats.errors,
                        timeouts=stats.timeouts,
                    )
                )
                print(
                    f"[{len(samples):03d}] rss={samples[-1].rss_mb}MB lag_avg={samples[-1].lag_avg_ms}ms "
                    f"lag_max={samples[-1].lag_max_ms}ms pool={size}/{max_size} "
                    f"buf={samples[-1].buffered_rows} req={stats.requests} err={stats.errors} "
                    f"timeout={stats.timeouts}",
                    flush=True,
                )

            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            await asyncio.sleep(2.5)  # 等待最后一次写入 flush 完成

        await lag.stop()
        await scheduler.stop()

        # 补一条收尾样本，便于观察停止后的池与缓冲状态
        avg_lag, max_lag = lag.snapshot()
        size, idle, max_size = pool_stats(app.state.storage)
        samples.append(
            Sample(
                ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                rss_mb=rss_mb(),
                lag_avg_ms=round(avg_lag, 2),
                lag_max_ms=round(max_lag, 2),
                pool_size=size,
                pool_idle=idle,
                pool_max=max_size,
                buffered_rows=buffered_rows(app.state.storage),
                rows_written=app.state.storage.rows_written,
                write_errors=app.state.storage.write_errors,
                requests=stats.requests,
                errors=stats.errors,
                timeouts=stats.timeouts,
            )
        )

    out_path = args.out or f"soak-{args.instances}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
    with open(out_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(Sample.__dataclass_fields__))
        writer.writeheader()
        for sample in samples:
            writer.writerow(sample.__dict__)

    lags = sorted(lag.lags)
    p95_lag = lags[int(len(lags) * 0.95)] if lags else 0.0
    max_lag = lags[-1] if lags else 0.0
    latencies = sorted(stats.latencies)
    p95_latency = latencies[int(len(latencies) * 0.95)] if latencies else 0.0
    rss_values = [s.rss_mb for s in samples if s.rss_mb is not None]
    rss_growth = (rss_values[-1] - rss_values[0]) if len(rss_values) >= 2 else 0.0

    print("\n===== 压测汇总 =====")
    print(f"请求总数: {stats.requests}，错误: {stats.errors}，超时: {stats.timeouts}")
    print(f"状态码分布: {stats.status_codes}")
    print(f"请求延迟 P95: {p95_latency:.1f}ms")
    print(f"事件循环延迟 P95: {p95_lag:.1f}ms，最大: {max_lag:.1f}ms")
    print(f"RSS 首末变化: {rss_growth:+.1f}MB（{rss_values[:1]} -> {rss_values[-1:]}）")
    print(f"写入行数: {samples[-1].rows_written if samples else 0}，写入错误: {samples[-1].write_errors if samples else 0}")
    print(f"CSV: {out_path}")

    verdict = "PASS"
    if stats.timeouts or stats.errors:
        verdict = "FAIL"
    if max_lag >= 1000 or p95_lag >= 200:
        verdict = "FAIL"
    print(f"判定: {verdict}")
    return 0 if verdict == "PASS" else 1


def main() -> None:
    args = parse_args()
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
