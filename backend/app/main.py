"""FastAPI 应用工厂与生命周期。

启动顺序：建表 → 初始化管理员 → 启动存储写入 → 启动调度器 → 启动后台任务（汇总/清理/自动备份）。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from starlette.requests import Request

from app.api import ai, assets, auth, dashboard, instance_detail, instances, logs, settings_api, users
from app.api.deps import current_account
from app.collectors import oracle_driver
from app.core.config import Settings
from app.core.crypto import CredentialCipher
from app.core.logging import configure_logging, stop_logging
from app.core.preflight import check_database
from app.core.request_timing import RequestTimingMiddleware
from app.core.secrets import ensure_jwt_secret
from app.core.static_site import mount_static_site, resolve_static_dir
from app.core.version import APP_COMMIT, APP_VERSION
from app.db.engine import make_asyncpg_pool, make_engine, make_session_factory
from app.db.schema import init_schema
from app.scheduler.engine import CollectorScheduler
from app.services import health as health_service, partitions
from app.services.maintenance import MaintenanceRunner, run_log_collection
from app.services.watchdog import Watchdog, validate_heartbeat_periods
from app.services.config_repo import UserRepository
from app.services.health_watch import WATCH_INTERVAL_S, HealthWatch
from app.services.storage import StorageService
from app.services.token_blacklist import blacklist

logger = logging.getLogger(__name__)

# 前端构建产物目录（构建时复制到 app/static；PyInstaller 打包时作为数据文件打入）
STATIC_DIR = Path(__file__).resolve().parent / "static"

FRONTEND_ASSET = re.compile(r"assets/(index-[^\"']+\.js)")


def _frontend_asset(static_dir: Path | None) -> str | None:
    """从入口 HTML 提取前端主包文件名，便于部署后核对页面与后端是否同版本。"""
    if static_dir is None:
        return None
    index = static_dir / "index.html"
    if not index.is_file():
        return None
    match = FRONTEND_ASSET.search(index.read_text(encoding="utf-8", errors="ignore"))
    return match.group(1) if match else None


async def _bootstrap_admin(settings: Settings, session_factory) -> None:
    async with session_factory() as session:
        repo = UserRepository(session)
        if await repo.count() == 0:
            await repo.create(settings.bootstrap_admin_user, settings.bootstrap_admin_password)
            logger.info("已创建初始管理员账号: %s", settings.bootstrap_admin_user)


def _beat_heartbeat(state, name: str) -> None:
    """向看门狗上报后台循环心跳。"""
    watchdog = getattr(state, "watchdog", None)
    if watchdog is not None:
        watchdog.beat(name)


async def _health_watch_loop(state) -> None:
    """v2.7：健康看护（30s），越阈值与恢复只写系统日志，不落库。"""
    watch = HealthWatch(state)
    state.health_watch = watch
    while True:
        try:
            await watch.run_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 看护任务异常不能退出
            logger.error("健康看护任务失败: %s", exc)
        _beat_heartbeat(state, "health_watch")
        await asyncio.sleep(WATCH_INTERVAL_S)


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or Settings()
    configure_logging()
    blacklist.clear()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # 启动自检：数据库连通性（库不存在自动创建）+ 密钥自管理
        Path(cfg.data_dir).mkdir(parents=True, exist_ok=True)
        cfg.jwt_secret = ensure_jwt_secret(cfg)
        logger.info("启动自检：%s", await check_database(cfg))

        engine = make_engine(cfg)
        await init_schema(engine)
        app.state.settings = cfg
        app.state.engine = engine
        app.state.session_factory = make_session_factory(engine)
        app.state.cipher = CredentialCipher(cfg.master_key_file)
        await _bootstrap_admin(cfg, app.state.session_factory)

        app.state.storage = StorageService(
            cfg.async_dsn,
            acquire_timeout_s=cfg.store_acquire_timeout_s,
            max_buffer_rows=cfg.storage_buffer_max_rows,
            template_cache_size=cfg.sql_template_cache_size,
        )
        await app.state.storage.start()
        # 1.2：日志明细与会话快照按天分区，启动时保证当天与次日分区存在（幂等；
        # 未迁移的存量库会自动跳过 session_snapshots）
        try:
            await partitions.ensure_daily_partitions(app.state.storage.pool, "log_entries")
            await partitions.ensure_table_partitions(app.state.storage.pool, "session_snapshots")
        except Exception as exc:  # noqa: BLE001 - 分区初始化失败不阻断启动
            logger.warning("分区初始化失败: %s", exc)
        # 必须在任何 Oracle 连接创建之前决定驱动模式（11g 需 thick）
        if cfg.oracle_thick_mode or cfg.oracle_client_lib_dir:
            oracle_driver.configure(cfg.oracle_client_lib_dir or None)
        app.state.scheduler = CollectorScheduler(
            cfg, app.state.storage, app.state.session_factory, app.state.cipher
        )
        # v2.7：单机自愈看门狗（秒级感知 + 组件级自愈 + 进程级重启）
        # 3.0：超时与连续缺失阈值可配置，并在启动时校验心跳周期契约
        app.state.watchdog = Watchdog(
            app.state,
            heartbeat_timeout_s=cfg.watchdog_heartbeat_timeout_s,
            miss_threshold=cfg.watchdog_miss_threshold,
        )
        heartbeats = ["storage"]
        periods: dict[str, float] = {"storage": app.state.storage.flush_interval}
        if cfg.enable_scheduler:
            heartbeats.append("scheduler")
            periods["scheduler"] = float(cfg.default_sample_interval_s)
        if cfg.enable_maintenance:
            heartbeats.extend(["maintenance", "health_watch"])
            periods["maintenance"] = cfg.maintenance_heartbeat_interval_s
            periods["health_watch"] = WATCH_INTERVAL_S
        validate_heartbeat_periods(periods, cfg.watchdog_heartbeat_timeout_s)
        for name in heartbeats:
            app.state.watchdog.register(name)
        app.state.scheduler.watchdog = app.state.watchdog
        app.state.storage.watchdog = app.state.watchdog
        app.state.ai_tasks = set()
        app.state.background = set()
        app.state.backup_lock = asyncio.Lock()
        # 3.0：维护任务拆分为聚合/备份两个独立任务，心跳与任务解耦
        app.state.maintenance = MaintenanceRunner(
            app.state,
            heartbeat_interval_s=cfg.maintenance_heartbeat_interval_s,
            maintenance_startup_delay_s=cfg.maintenance_startup_delay_s,
            backup_startup_delay_s=cfg.backup_startup_delay_s,
            log_job=lambda: run_log_collection(app.state),
        )
        # v2.6：运行时长与事件循环延迟采样（健康监控依据）
        app.state.started_at = time.time()
        app.state.loop_lag = health_service.LoopLagSampler()
        app.state.loop_lag.start()
        if cfg.enable_scheduler:
            await app.state.scheduler.start()
        if cfg.enable_maintenance:
            app.state.maintenance.start()
            app.state.background.add(asyncio.create_task(_health_watch_loop(app.state)))
            app.state.background.add(asyncio.create_task(app.state.watchdog.run()))
        try:
            yield
        finally:
            await app.state.maintenance.stop()
            for background in list(app.state.background):
                background.cancel()
            await asyncio.gather(*app.state.background, return_exceptions=True)
            for ai_task in list(app.state.ai_tasks):
                ai_task.cancel()
            await asyncio.gather(*app.state.ai_tasks, return_exceptions=True)
            await app.state.scheduler.stop()
            await app.state.loop_lag.stop()
            await app.state.storage.stop()
            await engine.dispose()
            stop_logging()

    app = FastAPI(title=cfg.app_name, version="1.0.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # 3.0：接口耗时观测（在 gzip 内层，避免压缩耗时混入统计）
    app.add_middleware(RequestTimingMiddleware, slow_request_ms=cfg.slow_request_ms)
    # v2.5：接口与静态资源启用 gzip，降低概览/会话大响应体的传输耗时
    # 1.1：压缩等级 5→3，概览 238KB 响应体在实测中耗时更低，体积差异可接受
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=3)

    @app.exception_handler(Exception)
    async def unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        # 1.3：带上请求标识/路径/异常首行，便于在日志中定位到具体请求
        request_id = uuid.uuid4().hex[:12]
        first_line = (str(exc) or type(exc).__name__).splitlines()[0][:200]
        logger.exception(
            "未处理异常 rid=%s %s %s：%s",
            request_id,
            request.method,
            request.url.path,
            first_line,
        )
        return JSONResponse(status_code=500, content={"detail": "服务器内部错误"})

    app.include_router(auth.router)
    app.include_router(instances.router)
    app.include_router(instance_detail.router)
    app.include_router(dashboard.router)
    app.include_router(ai.router)
    app.include_router(settings_api.router)
    app.include_router(users.router)
    app.include_router(logs.router)
    app.include_router(assets.router)

    # 单二进制部署：前端构建产物由后端直接托管（无产物时不影响 API 调试）
    static_dir = resolve_static_dir(STATIC_DIR, cfg.static_dir)

    def _health_payload(request: Request) -> dict[str, object]:
        return {
            "status": "ok",
            "app": cfg.app_name,
            "version": APP_VERSION,
            "commit": APP_COMMIT,
            "frontend": _frontend_asset(static_dir),
            "time": datetime.now(timezone.utc).isoformat(),
            # v2.6：向后兼容扩展，原有字段不变
            "detail": health_service.collect_health(request.app.state),
        }

    @app.get("/api/health")
    async def health(request: Request) -> dict[str, object]:
        return _health_payload(request)

    @app.get("/api/health/detail")
    async def health_detail(
        request: Request, _account=Depends(current_account)
    ) -> dict[str, object]:
        return health_service.collect_health(request.app.state)

    if mount_static_site(app, static_dir):
        logger.info("已托管前端静态站点: %s", static_dir)

    return app


app = create_app()
