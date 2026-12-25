"""全局配置：环境变量前缀 DBOPS_，支持 .env 文件。"""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DBOPS_", env_file=".env", extra="ignore")

    app_name: str = "AI 数据库智能运维平台"
    database_url: str = "postgresql+asyncpg://postgres@127.0.0.1:55432/dbops"
    # 服务监听地址（二进制部署时由 config.yaml 的 server 段覆盖）
    listen_host: str = "0.0.0.0"
    listen_port: int = 8080
    jwt_secret: str = "dev-only-secret-change-in-production"
    jwt_algorithm: str = "HS256"
    token_expire_minutes: int = 720

    data_dir: str = "./data"
    master_key_path: str = ""
    backup_dir: str = ""
    # 前端静态产物目录；留空则使用应用内置的 app/static（二进制包内已包含）
    static_dir: str = ""

    min_sample_interval_s: int = 5
    default_sample_interval_s: int = 5
    default_retention_days: int = 7
    summary_retention_days: int = 365
    collect_timeout_s: float = 2.0
    # 1.4.1：建连单独限时。Oracle thick 模式首次建连（装载 OCI、建立会话）常超过 2s，
    # 与「单次查询预算」混用会把正常实例误判为连接超时。
    collect_connect_timeout_s: float = 10.0
    # 1.4.1：会话快照只存活跃/阻塞相关会话（忙碌实例全量入库 6 天即 1.9 亿行）
    session_store_active_only: bool = True
    schedule_concurrency: int = 100
    failure_threshold: int = 3
    failure_backoff_s: int = 30
    # v2.4：可选指标（容量类等）每 N 个采集周期执行一次，默认 5
    optional_metrics_every_n: int = 5
    aggregate_bucket_minutes: int = 30
    # Oracle 11g 等旧版本服务器不支持 thin 模式，需启用 thick 模式并指定 Instant Client 目录
    oracle_thick_mode: bool = False
    oracle_client_lib_dir: str = ""
    # 异常判定：最近一次成功采集距今超过 N 倍采样间隔即视为异常
    abnormal_interval_factor: int = 3

    bootstrap_admin_user: str = "admin"
    bootstrap_admin_password: str = "admin123"

    enable_scheduler: bool = True
    enable_maintenance: bool = True

    # v2.6：稳定性相关（连接/缓冲/队列/备份超时与缓存上限）
    store_acquire_timeout_s: float = 10.0
    storage_buffer_max_rows: int = 200_000
    db_pool_timeout_s: float = 10.0
    sql_template_cache_size: int = 5000
    collect_queue_timeout_s: float = 30.0
    backup_timeout_s: float = 900.0

    # 3.0：看门狗心跳超时与连续缺失阈值（超时需 >= 2 倍最长心跳周期）
    watchdog_heartbeat_timeout_s: float = 150.0
    watchdog_miss_threshold: int = 2
    # 3.0：维护任务心跳周期与首轮错峰（避免启动即重活、避免心跳长时间缺失）
    maintenance_heartbeat_interval_s: float = 10.0
    maintenance_startup_delay_s: float = 600.0
    backup_startup_delay_s: float = 900.0
    # 3.0：慢请求日志阈值（毫秒）
    slow_request_ms: int = 1000

    @property
    def async_dsn(self) -> str:
        """asyncpg 直连 DSN（去掉 SQLAlchemy 驱动后缀）。"""
        return self.database_url.replace("postgresql+asyncpg://", "postgresql://")

    @property
    def master_key_file(self) -> Path:
        if self.master_key_path:
            return Path(self.master_key_path)
        return Path(self.data_dir) / "master.key"

    @property
    def backup_path(self) -> Path:
        if self.backup_dir:
            return Path(self.backup_dir)
        return Path(self.data_dir) / "backups"
