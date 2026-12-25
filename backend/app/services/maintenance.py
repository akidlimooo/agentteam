"""3.0：后台维护任务（聚合清理 / 自动备份）与独立心跳。

v2.6 起维护循环在“整轮全部结束”后才上报一次心跳，3.0 拆成：
- 心跳 ticker：固定间隔上报，与任务是否完成解耦；
- 聚合清理任务：独立周期 + 单飞 + 单步超时；
- 自动备份任务：独立周期 + 单飞 + 超时；
- 首轮错峰：启动后延迟一段时间再执行，避免“启动即重活”。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timezone
from typing import Any, Callable

from app.collectors.base import InstanceConn
from app.collectors.registry import build_collector
from app.services import aggregation, backup as backup_service, log_collector, query_cache, retention
from app.services.config_repo import SettingsRepository

logger = logging.getLogger(__name__)

# 1.1：与 settings_api 的磁盘占用缓存键保持一致
STORAGE_CACHE_KEY = "settings:storage"

HEARTBEAT_INTERVAL_S = 10.0
AGGREGATE_INTERVAL_S = 300.0
AUTO_BACKUP_CHECK_INTERVAL_S = 3600.0
MAINTENANCE_STARTUP_DELAY_S = 600.0
BACKUP_STARTUP_DELAY_S = 900.0
AGGREGATE_TIMEOUT_S = 600.0

# 1.2：日志采集检查周期（每实例实际间隔由 log_collect_state.interval_seconds 控制）
LOG_COLLECT_CHECK_INTERVAL_S = 60.0
LOG_COLLECT_STARTUP_DELAY_S = 300.0
LOG_COLLECT_TIMEOUT_S = 300.0
# 1.3：同时采集的实例数上限（避免连接风暴）
LOG_COLLECT_CONCURRENCY = 4


async def run_log_collection(
    state: Any,
    *,
    collector_factory: Callable[[dict[str, Any]], Any] | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """按实例配置的间隔采集 alert 日志；单实例失败只影响自身。

    1.3：实例间并发执行（信号量限制同时打开的实例数），避免多实例串行过慢，
    也避免一次性建立过多连接（连接风暴）。
    """
    pool = state.storage.pool
    moment = now or datetime.now(timezone.utc)
    rows = await log_collector.list_enabled_instances(pool)
    factory = collector_factory or _log_collector_factory(state)
    summary = {"checked": len(rows), "collected": 0, "skipped": 0, "failed": 0}
    semaphore = asyncio.Semaphore(LOG_COLLECT_CONCURRENCY)

    async def collect_one(row: dict[str, Any]) -> str:
        interval = int(row.get("interval_seconds") or LOG_COLLECT_CHECK_INTERVAL_S)
        last = row.get("last_collected_at")
        if last is not None and (moment - last).total_seconds() < interval:
            return "skipped"
        async with semaphore:
            try:
                collector = factory(row)
            except Exception as exc:  # noqa: BLE001 - 单实例初始化失败不影响其它实例
                logger.error("日志采集器初始化失败 instance=%s: %s", row.get("id"), exc)
                return "failed"
            try:
                result = await log_collector.collect_instance(
                    pool, {"id": row["id"], "db_type": row["db_type"]}, collector
                )
            except Exception as exc:  # noqa: BLE001 - 单实例异常不影响其余实例
                logger.warning("日志采集异常 instance=%s: %s", row.get("id"), exc)
                return "failed"
            return "collected" if result["status"] == "done" else "failed"

    outcomes = await asyncio.gather(*(collect_one(row) for row in rows))
    for outcome in outcomes:
        summary[outcome] += 1
    return summary


def _log_collector_factory(state: Any) -> Callable[[dict[str, Any]], Any]:
    def build(row: dict[str, Any]) -> Any:
        password = state.cipher.decrypt(row["password_enc"])
        return build_collector(
            row["db_type"],
            InstanceConn(
                host=row["host"],
                port=row["port"],
                database=row["database_name"],
                username=row["username"],
                password=password,
            ),
            timeout_s=10.0,
            query_timeout_s=30.0,
        )

    return build


async def run_aggregation_and_cleanup(state: Any) -> None:
    """按设置聚合最近指标并清理明细/日志/汇总。"""
    async with state.session_factory() as session:
        repo = SettingsRepository(session)
        minutes = await repo.get_int("aggregate_bucket_minutes", 30)
        detail_days = retention.clamp_days(await repo.get_int("detail_retention_days", 3))
        summary_days = retention.clamp_days(await repo.get_int("summary_retention_days", 7))
        log_days = retention.clamp_log_days(
            await repo.get_int("log_retention_days", retention.LOG_RETENTION_DEFAULT_DAYS)
        )
    await aggregation.aggregate_recent(state.storage.pool, minutes)
    await retention.purge_detail(state.storage.pool, detail_days)
    await retention.purge_logs(state.storage.pool, detail_days)
    await retention.purge_log_entries(state.storage.pool, log_days)
    await retention.purge_log_runs(state.storage.pool, log_days)
    await retention.purge_summary(state.storage.pool, summary_days)
    # 1.1：清理后表行数变化，失效磁盘占用缓存
    query_cache.invalidate(STORAGE_CACHE_KEY)


async def auto_backup(state: Any) -> None:
    """自动备份：单飞 + 超时保护，失败只记录日志，不影响其它维护任务。"""
    lock = getattr(state, "backup_lock", None)
    if lock is None:
        lock = state.backup_lock = asyncio.Lock()
    if lock.locked():
        logger.info("自动备份已在进行中，跳过本次检查")
        return
    async with lock:
        try:
            await asyncio.wait_for(
                _run_auto_backup(state), timeout=state.settings.backup_timeout_s
            )
        except asyncio.TimeoutError:
            logger.error("自动备份超时（%ss），本次备份已取消", state.settings.backup_timeout_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 备份失败不能拖垮维护循环
            logger.error("自动备份失败: %s", exc)


async def _run_auto_backup(state: Any) -> None:
    async with state.session_factory() as session:
        repo = SettingsRepository(session)
        enabled = bool(await repo.get("backup_auto_enabled", True))
        keep = await repo.get_int("backup_keep", 7)
        include_detail = bool(await repo.get("backup_include_detail", False))
    if not enabled:
        return
    backup_dir = state.settings.backup_path
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    existing = list(backup_dir.glob(f"dbops-backup-{today}-*.tar.gz")) if backup_dir.exists() else []
    if existing:
        return
    result = await backup_service.build_backup(
        state.storage.pool,
        backup_dir,
        include_detail,
        filename=f"dbops-backup-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.tar.gz",
    )
    await state.storage.pool.execute(
        "INSERT INTO backups (filename, path, size_bytes, includes_detail, kind) "
        "VALUES ($1, $2, $3, $4, 'auto')",
        result["filename"],
        result["path"],
        result["size_bytes"],
        include_detail,
    )
    # 目录清理属于本地文件操作，放到线程中避免阻塞事件循环
    await asyncio.to_thread(backup_service.prune_backups, backup_dir, keep)
    # 1.1：备份产物变化后失效磁盘占用缓存
    query_cache.invalidate(STORAGE_CACHE_KEY)
    logger.info("自动备份完成: %s", result["filename"])


class MaintenanceRunner:
    """维护任务运行器：心跳与各任务彼此独立。"""

    def __init__(
        self,
        state: Any,
        *,
        aggregate_job: Callable[[], Any] | None = None,
        backup_job: Callable[[], Any] | None = None,
        beat: Callable[[], None] | None = None,
        heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S,
        aggregate_interval_s: float = AGGREGATE_INTERVAL_S,
        backup_interval_s: float = AUTO_BACKUP_CHECK_INTERVAL_S,
        maintenance_startup_delay_s: float = MAINTENANCE_STARTUP_DELAY_S,
        backup_startup_delay_s: float = BACKUP_STARTUP_DELAY_S,
        aggregate_timeout_s: float | None = AGGREGATE_TIMEOUT_S,
        backup_timeout_s: float | None = None,
        log_job: Callable[[], Any] | None = None,
        log_interval_s: float = LOG_COLLECT_CHECK_INTERVAL_S,
        log_startup_delay_s: float = LOG_COLLECT_STARTUP_DELAY_S,
        log_timeout_s: float | None = LOG_COLLECT_TIMEOUT_S,
    ) -> None:
        self.state = state
        self._aggregate_job = aggregate_job
        self._backup_job = backup_job
        self._log_job = log_job
        self._beat = beat
        self.heartbeat_interval_s = heartbeat_interval_s
        self.aggregate_interval_s = aggregate_interval_s
        self.backup_interval_s = backup_interval_s
        self.log_interval_s = log_interval_s
        self.maintenance_startup_delay_s = maintenance_startup_delay_s
        self.backup_startup_delay_s = backup_startup_delay_s
        self.log_startup_delay_s = log_startup_delay_s
        self.aggregate_timeout_s = aggregate_timeout_s
        self.backup_timeout_s = backup_timeout_s
        self.log_timeout_s = log_timeout_s
        self._aggregate_lock = asyncio.Lock()
        self._backup_lock = asyncio.Lock()
        self._log_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task[None]] = []
        self._started = False

    # ---- 生命周期 ----
    @property
    def running(self) -> bool:
        return self._started and any(not task.done() for task in self._tasks)

    def start(self) -> None:
        """启动心跳与两个独立任务循环（幂等）。"""
        if self._tasks:
            return
        self._started = True
        self._tasks.append(asyncio.create_task(self._heartbeat_loop(), name="maintenance-heartbeat"))
        self._tasks.append(
            asyncio.create_task(
                self._worker(
                    "聚合与清理",
                    self.aggregate_once,
                    self.maintenance_startup_delay_s,
                    self.aggregate_interval_s,
                ),
                name="maintenance-aggregate",
            )
        )
        self._tasks.append(
            asyncio.create_task(
                self._worker(
                    "自动备份",
                    self.backup_once,
                    self.backup_startup_delay_s,
                    self.backup_interval_s,
                ),
                name="maintenance-backup",
            )
        )
        if self._log_job is not None:
            self._tasks.append(
                asyncio.create_task(
                    self._worker(
                        "日志采集",
                        self.log_once,
                        self.log_startup_delay_s,
                        self.log_interval_s,
                    ),
                    name="maintenance-log-collect",
                )
            )

    async def stop(self) -> None:
        self._started = False
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    # ---- 心跳 ----
    def _default_beat(self) -> None:
        watchdog = getattr(self.state, "watchdog", None)
        if watchdog is not None:
            watchdog.beat("maintenance")

    async def _heartbeat_loop(self) -> None:
        while True:
            with contextlib.suppress(Exception):
                (self._beat or self._default_beat)()
            await asyncio.sleep(self.heartbeat_interval_s)

    # ---- 任务循环 ----
    async def _worker(
        self,
        label: str,
        job_once: Callable[[], Any],
        startup_delay_s: float,
        period_s: float,
    ) -> None:
        """先按启动延迟错峰，之后按周期执行；单次失败/超时不影响循环。"""
        await asyncio.sleep(startup_delay_s)
        loop = asyncio.get_running_loop()
        while True:
            started = loop.time()
            await job_once()
            spent = loop.time() - started
            await asyncio.sleep(max(0.0, period_s - spent))

    async def _run_job(
        self, label: str, job: Callable[[], Any], timeout_s: float | None
    ) -> bool:
        try:
            if timeout_s is None:
                await job()
            else:
                await asyncio.wait_for(job(), timeout=timeout_s)
            return True
        except asyncio.TimeoutError:
            logger.error("%s任务超时（%ss），本次已跳过", label, timeout_s)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单任务失败不能退出维护循环
            logger.error("%s任务失败: %s", label, exc)
        return False

    async def aggregate_once(self) -> bool:
        """执行一次聚合+清理；已在执行时直接跳过。"""
        if self._aggregate_lock.locked():
            logger.info("聚合与清理任务已在执行，跳过本次触发")
            return False
        async with self._aggregate_lock:
            job = self._aggregate_job or (lambda: run_aggregation_and_cleanup(self.state))
            return await self._run_job("聚合与清理", job, self.aggregate_timeout_s)

    async def backup_once(self) -> bool:
        """执行一次自动备份检查；已在执行时直接跳过。"""
        if self._backup_lock.locked():
            logger.info("自动备份任务已在执行，跳过本次触发")
            return False
        async with self._backup_lock:
            job = self._backup_job or (lambda: auto_backup(self.state))
            return await self._run_job("自动备份", job, self.backup_timeout_s)

    async def log_once(self) -> bool:
        """执行一次日志采集检查；已在执行时直接跳过。"""
        if self._log_lock.locked():
            logger.info("日志采集任务已在执行，跳过本次触发")
            return False
        async with self._log_lock:
            job = self._log_job or (lambda: run_log_collection(self.state))
            return await self._run_job("日志采集", job, self.log_timeout_s)
