"""采集器公共定义：统一数据模型、连接错误分类、SQL 哈希。"""

from __future__ import annotations

import asyncio
import hashlib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from app.collectors.waits import classify
from app.services import runtime_stats


@dataclass(slots=True)
class InstanceConn:
    host: str
    port: int
    database: str | None
    username: str
    password: str


@dataclass(slots=True)
class SessionSnapshot:
    session_id: str
    db_user: str | None = None
    client_addr: str | None = None
    status: str | None = None
    wait_event: str | None = None
    wait_class: str | None = None
    wait_resource: str | None = None
    wait_ms: int = 0
    blocking_session_id: str | None = None
    sql_text: str | None = None
    run_time_s: float | None = None
    # v1.7：会话所属数据库/服务名
    database_name: str | None = None
    # v1.7：性能计数累计值（源库能采集时才有值，采不到保持 None）
    cpu_time_ms: int | None = None
    logical_reads: int | None = None
    physical_reads: int | None = None
    physical_writes: int | None = None


@dataclass(slots=True)
class WaitSample:
    session_id: str
    event_name: str
    wait_class: str
    wait_resource: str
    wait_ms: int


@dataclass(slots=True)
class MetricSample:
    name: str
    value: float


@dataclass(slots=True)
class CollectionResult:
    sessions: list[SessionSnapshot] = field(default_factory=list)
    waits: list[WaitSample] = field(default_factory=list)
    metrics: list[MetricSample] = field(default_factory=list)
    # 本次快照中实际带阻塞关系的会话数；None 表示由存储层按会话计算
    blocking_captured: int | None = None
    # 首页有阻塞但快照无阻塞关系时的原因编码（1-6）
    blocking_reason: int | None = None
    # v2.4：本次采集各 SQL 阶段耗时（秒），用于定位慢实例
    timings: dict[str, float] = field(default_factory=dict)


# 阻塞关系缺失原因编码（与 PRD1.6 2.3 一致）
BLOCKING_REASON_PERMISSION = 1
BLOCKING_REASON_PERFORMANCE_SCHEMA = 2
BLOCKING_REASON_VERSION = 3
BLOCKING_REASON_EXPIRED = 4
BLOCKING_REASON_BLOCKER_MISSING = 5
BLOCKING_REASON_UNKNOWN = 6

BLOCKING_REASON_MESSAGES: dict[int, tuple[str, str]] = {
    BLOCKING_REASON_PERMISSION: ("permission", "账号权限不足，无法查询阻塞关系"),
    BLOCKING_REASON_PERFORMANCE_SCHEMA: ("performance_schema", "MySQL 性能库（performance_schema）未开启"),
    BLOCKING_REASON_VERSION: ("version", "当前数据库版本不支持阻塞关系视图"),
    BLOCKING_REASON_EXPIRED: ("expired", "阻塞可能已结束（两次采样之间结束）"),
    BLOCKING_REASON_BLOCKER_MISSING: ("blocker_missing", "阻塞者不在本次会话快照中"),
    BLOCKING_REASON_UNKNOWN: ("unknown", "未知原因，请结合诊断信息排查"),
}

# 各类数据库在「首页有阻塞、快照无关系」且采集器未给出更具体原因时的默认原因
DEFAULT_BLOCKING_REASON: dict[str, int] = {
    "mysql": BLOCKING_REASON_VERSION,
    "oracle": BLOCKING_REASON_UNKNOWN,
    "postgresql": BLOCKING_REASON_EXPIRED,
    "sqlserver": BLOCKING_REASON_BLOCKER_MISSING,
}


def count_blocked(sessions: Sequence[SessionSnapshot]) -> int:
    """统计带有效阻塞关系的被阻塞会话数（排除自阻塞）。"""
    return sum(
        1
        for s in sessions
        if s.blocking_session_id and s.blocking_session_id != s.session_id
    )


def filter_self_and_idle_sessions(
    sessions: Sequence[SessionSnapshot],
    monitor_user: str | None,
    self_session_id: str | None = None,
) -> list[SessionSnapshot]:
    """v2.3 采集层统一过滤（四库共用）。

    - 剔除采集连接自身会话（按驱动读取到的会话 ID，如 SQL Server @@SPID）；
    - 剔除 db_user 等于监控账号（大小写不敏感）的会话，避免平台自身连接混入；
      该账号产生的探测语句（select 1、use master）随会话一并剔除，不做全局 SQL 黑名单；
    - 剔除 SQL 为空/纯空白且与阻塞无关的空闲会话；
    - 被阻塞会话（blocking_session_id 非空）与阻塞者会话始终保留。
    """
    monitor = (monitor_user or "").strip().lower()
    self_id = str(self_session_id).strip() if self_session_id is not None else ""

    filtered: list[SessionSnapshot] = []
    for s in sessions:
        if self_id and str(s.session_id) == self_id:
            continue
        if monitor and (s.db_user or "").strip().lower() == monitor:
            continue
        filtered.append(s)
    sessions = filtered

    blockers = {
        s.blocking_session_id
        for s in sessions
        if s.blocking_session_id and s.blocking_session_id != s.session_id
    }
    return [
        s
        for s in sessions
        if (s.sql_text or "").strip() != ""
        or bool(s.blocking_session_id)
        or s.session_id in blockers
    ]


def _align_session_metrics(
    metrics: Sequence[MetricSample], sessions: Sequence[SessionSnapshot]
) -> list[MetricSample]:
    """v2.1：按会话快照覆盖 sessions_active / blocking_sessions。

    - 活跃会话数 = 本次采集到的会话快照行数（与原始数据页展示口径一致）；
    - 阻塞会话数 = blocking_session_id 非空的会话数；
    - 其余指标原样保留。
    """
    aligned = [
        MetricSample(name=m.name, value=float(m.value))
        for m in metrics
        if m.name not in ("sessions_active", "blocking_sessions")
    ]
    aligned.append(MetricSample(name="sessions_active", value=float(len(sessions))))
    aligned.append(
        MetricSample(
            name="blocking_sessions",
            value=float(sum(1 for s in sessions if s.blocking_session_id)),
        )
    )
    return aligned


def blocking_reason_text(code: int | None) -> tuple[str | None, str]:
    """原因编码 → (cause, 页面文案)；编码为空时返回正常文案。"""
    if code is None:
        return None, "阻塞关系采集正常"
    return BLOCKING_REASON_MESSAGES.get(code, BLOCKING_REASON_MESSAGES[BLOCKING_REASON_UNKNOWN])


@dataclass(slots=True)
class ConnectionInfo:
    ok: bool
    message: str
    version: str | None = None
    error_kind: str | None = None


LOG_DEFAULT_LINES = 500
# 1.3：采集上限 2000 → 10000（与前端自定义范围一致）
LOG_MAX_LINES = 10000
LOG_READ_TIMEOUT_S = 15.0
# 1.3：大日志量（>1000 行）读取超时放宽到 30s
LOG_READ_TIMEOUT_LONG_S = 30.0
LOG_READ_TIMEOUT_THRESHOLD = 1000
# 1.4.1：日志采集的整体预算 = 建连预算 + 读取预算；关闭连接单独限时，避免挂死线程拖住请求
LOG_CLOSE_TIMEOUT_S = 2.0


def read_timeout_for(max_lines: int) -> float:
    """按行数动态设定日志读取超时：≤1000 行 15s，>1000 行 30s。"""
    try:
        return LOG_READ_TIMEOUT_S if int(max_lines) <= LOG_READ_TIMEOUT_THRESHOLD else LOG_READ_TIMEOUT_LONG_S
    except (TypeError, ValueError):
        return LOG_READ_TIMEOUT_S


def sanitize_log_text(text: str) -> str:
    """去掉 PostgreSQL 无法存储的 NUL 字节。

    Oracle alert log、MySQL error_log 的原文可能夹带 ``\\x00``；直接入库会触发
    ``CharacterNotInRepertoireError``（生产采集接口 500 的根因之一）。
    """
    return (text or "").replace("\x00", "")


def driver_detail(exc: BaseException) -> str:
    """驱动原始异常摘要（含 ORA-/DPI- 编号），用于排查真实失败原因。

    分类文案保持稳定（前端/文档依赖），原始信息作为附加「详情」单独携带。
    """
    text = str(exc).strip()
    name = type(exc).__name__
    if not text:
        return name
    return f"{name}: {text}"


@dataclass(slots=True)
class LogFetchResult:
    """一次错误日志读取的结果（成功与否都返回结构化结果，供接口落库）。"""

    ok: bool
    content: str = ""
    lines: int = 0
    error_kind: str | None = None
    message: str = ""
    # 1.4.1：驱动原始异常（含 ORA-/DPI- 编号），用于定位「连接超时」等模糊提示的真实原因
    detail: str = ""

    @classmethod
    def success(cls, lines: list[str]) -> "LogFetchResult":
        cleaned = [sanitize_log_text(line) for line in lines]
        content = sanitize_log_text("\n".join(cleaned))
        return cls(ok=True, content=content, lines=len(cleaned), message="采集完成")

    @classmethod
    def failure(cls, kind: str, message: str, detail: str = "") -> "LogFetchResult":
        return cls(ok=False, error_kind=kind, message=message, detail=detail)


def log_timestamp_text(value: Any, utc_offset_s: int = 0) -> str:
    """把源库返回的「本地时间」转成带 ``+00:00`` 的文本。

    MySQL / SQL Server 的错误日志时间列不带时区，直接格式化会被 ``parse_line``
    当作 UTC，导致入库时间整体偏移数小时（甚至跨天落到不存在的分区）。
    非 datetime（例如测试桩里的字符串）原样返回；已带时区的值折算到 UTC。
    """
    if not isinstance(value, datetime):
        return str(value)
    if value.tzinfo is None:
        value = value - timedelta(seconds=int(utc_offset_s or 0))
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat(sep=" ")


def classify_log_error(db_type: str, exc: BaseException) -> tuple[str, str]:
    """把日志读取异常归类，并给出可操作的授权/版本提示。"""
    lowered = str(exc).lower()

    version_markers = (
        "performance_schema.error_log",
        "unknown table",
        "table 'performance_schema.error_log' doesn't exist",
    )
    if db_type == "mysql" and any(marker in lowered for marker in version_markers):
        return (
            "version_unsupported",
            "当前 MySQL 版本不支持 performance_schema.error_log（需 8.0.22 及以上）",
        )

    if db_type == "postgresql" and (
        "must be superuser" in lowered or "pg_read_server_files" in lowered
    ):
        return (
            "permission",
            "权限不足：需为采集账号授予 pg_read_server_files（或使用超级用户）后重试",
        )

    permission_hints = {
        "postgresql": "需授予 pg_read_server_files 角色；并确认参数 logging_collector=on",
        "mysql": "需授予 performance_schema.error_log 的 SELECT 权限",
        "oracle": "需授予 SELECT ON V$DIAG_ALERT_EXT（或 SELECT ANY DICTIONARY）",
        "sqlserver": "需授予读取错误日志的权限（securityadmin 或 sysadmin 角色）",
    }
    permission_markers = (
        "ora-00942",
        "ora-01031",
        "insufficient privileges",
        "permission denied",
        "must be superuser",
        "access denied",
        "command denied",
        "1142",
        "1044",
        "the select permission was denied",
        "view server state",
        "not authorized",
    )
    if any(marker in lowered for marker in permission_markers):
        hint = permission_hints.get(db_type, "请确认采集账号具备读取日志的权限")
        return "permission", f"权限不足：{hint}"

    if db_type == "postgresql" and "logging_collector" in lowered:
        return (
            "unsupported",
            "未开启日志收集：请在 postgresql.conf 设置 logging_collector=on 并重启数据库",
        )

    if db_type == "postgresql" and "no such file" in lowered:
        return (
            "unsupported",
            "未找到服务器日志文件：请确认 logging_collector=on 且 log_destination 包含 stderr/csvlog",
        )

    return classify_connection_error(db_type, exc)


def stable_sql_hash(sql: str) -> int:
    """SQL 去重键：对压缩空白后的全文求哈希，展示仍使用原文。"""
    normalized = " ".join(sql.split())
    digest = hashlib.sha256(normalized.encode("utf-8", errors="ignore")).digest()[:8]
    return int.from_bytes(digest, "big", signed=True)


def normalize_sql(sql: str | None) -> str | None:
    """保留原始换行与缩进，仅去掉首尾空白（平台不再截断 SQL）。"""
    if not sql:
        return None
    text = sql.strip()
    return text or None


def classify_connection_error(db_type: str, exc: BaseException) -> tuple[str, str]:
    """把驱动异常归类为 network / auth / permission / unknown，并给出可读原因。"""
    name = type(exc).__name__
    message = str(exc)
    lowered = message.lower()

    # v2.9：驱动不接受连接参数（如 call_timeout 并非 connect() 参数）属于配置/兼容问题；
    # 此类 TypeError 的消息里常带 "timeout" 字样，必须在网络超时判断之前识别。
    if isinstance(exc, TypeError) or "unexpected keyword argument" in lowered:
        return "config", f"连接参数不受当前驱动支持（{name}）：{message[:300]}"

    # 1.4.1：SQL 级超时（Oracle DPI-1067 / ORA-01013 / ORA-03136 等）不是「网络不通」，
    # 必须与连接超时区分，否则会把排查方向误导到端口与防火墙。
    query_timeout_markers = (
        "dpi-1067",
        "call timeout",
        "ora-01013",
        "ora-03136",
        "query timeout",
        "statement timeout",
        "canceling statement",
    )
    if any(marker in lowered for marker in query_timeout_markers):
        return (
            "timeout",
            "查询超时：日志量或实例负载较大（已自动收窄时间窗），可减小采集行数后重试",
        )

    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return (
            "timeout",
            "请求超时：建连或查询未在预算时间内返回（Oracle thick 建连较慢或实例繁忙，可调大采集超时）",
        )
    # 1.3：连接被重置/中断（网络抖动、防火墙断开空闲连接）属于网络问题，不能归为未知错误
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return "network", "连接被重置或中断，请检查网络链路与防火墙空闲连接策略"
    if isinstance(exc, ConnectionError):
        return "network", "网络连接异常，请检查主机端口与网络连通性"
    if isinstance(exc, (ConnectionRefusedError, OSError)) and "refused" in lowered + name.lower():
        return "network", "连接被拒绝，请检查端口与数据库服务状态"
    if "name or service not known" in lowered or "getaddrinfo" in lowered or "11001" in lowered:
        return "network", "主机名无法解析，请检查主机地址"
    if "timeout" in lowered or "timed out" in lowered:
        return "network", "连接超时，请检查主机、端口与网络连通性"

    auth_markers = ("ora-01017", "invalid username/password", "access denied for user",
                    "password authentication failed", "login failed", "28000")
    for marker in auth_markers:
        if marker in lowered:
            return "auth", "认证失败：用户名或密码错误（或该账号未被允许远程登录）"

    permission_markers = ("ora-00942", "ora-01031", "insufficient privilege", "permission denied",
                          "access denied to", "not authorized", "1142", "1044",
                          "execute permission was denied", "permission was denied",
                          "not have permission")
    for marker in permission_markers:
        if marker in lowered:
            return "permission", "权限不足：请确认只读账号具备查询系统视图的权限"

    driver_markers = ("dpy-3010", "dpi-1047", "dpy-1047", "dpy-2019")
    for marker in driver_markers:
        if marker in lowered:
            if "instant client" in lowered and "dbops_oracle_client_lib_dir" in lowered:
                # 采集器已给出完整可操作提示（含实际驱动/客户端错误），保留细节
                return "driver", message
            return "driver", (
                "该 Oracle 版本不支持 thin 模式（DPY-3010），需启用 thick 模式："
                "安装 Oracle Instant Client 19c 并设置 DBOPS_ORACLE_CLIENT_LIB_DIR，重启服务后重试"
            )

    network_markers = ("ora-12541", "ora-12543", "ora-12514", "can't connect", "could not connect",
                       "connection refused", "2003", "server closed the connection",
                       "tcp provider", "network-related", "ssl",
                       "20009", "adaptive server is unavailable", "unable to connect:",
                       # 1.3：驱动层的连接重置/中断文本（如 asyncpg、aiomysql、pymssql）
                       "connection reset", "connection aborted", "broken pipe",
                       "connection closed", "connection was closed", "eof occurred",
                       "lost connection", "gone away")
    for marker in network_markers:
        if marker in lowered:
            return "network", "无法建立连接：请检查主机端口、监听状态与防火墙"

    # 语句错误：连接本身是通的，只是目标库不接受这条查询（如 ORA-00923 保留字做别名、
    # MySQL 1054 列名不存在、系统视图字段在低版本缺失）。这类失败不应提示「连接失败」，
    # 否则会误导排查方向。
    statement_markers = (
        "ora-009", "ora-017", "ora-018",
        "syntax error", "incorrect syntax near", "invalid column name",
        "unknown column", "error in your sql syntax", "no such column",
        "could not find stored procedure",
    )
    for marker in statement_markers:
        if marker in lowered:
            return "unsupported", f"执行日志查询失败（目标库不支持该语句）：{message[:300]}"

    return "unknown", f"连接失败（{name}）：{message[:300]}"


class BaseCollector(ABC):
    db_type: str = ""

    def __init__(self, conn: InstanceConn, timeout_s: float = 2.0) -> None:
        self.conn = conn
        self.timeout_s = timeout_s
        # 采集会话时发现的关系缺失原因（由各采集器在降级路径写入）
        self._blocking_reason: int | None = None
        # v2.4：各 SQL 阶段耗时（秒），由采集器按标签记录
        self._timings: dict[str, float] = {}
        # v2.4：采集 tick 计数与可选指标降频（默认每个周期采集）
        self._collect_ticks = 0
        self.optional_metrics_every_n = 1

    def reset_executor(self) -> None:
        """采集超时后释放挂死资源；默认无操作，由使用专用执行器的采集器覆盖。"""

    def record_timing(self, label: str | None, elapsed_s: float) -> None:
        if label:
            self._timings[label] = round(max(elapsed_s, 0.0), 4)

    def timings(self) -> dict[str, float]:
        return dict(self._timings)

    def session_perf_capabilities(self) -> dict[str, bool]:
        """按数据库返回会话性能字段能否真实采集（影响接口标注，不影响采集流程）。"""
        return {
            "cpu_ms": False,
            "logical_reads": False,
            "physical_reads": False,
            "physical_writes": False,
        }

    async def __aenter__(self) -> "BaseCollector":
        await self.open()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    @abstractmethod
    async def open(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    async def fetch_version(self) -> str: ...

    @abstractmethod
    async def fetch_sessions(self) -> list[SessionSnapshot]: ...

    @abstractmethod
    async def fetch_metrics(self) -> list[MetricSample]: ...

    async def test_connection(self) -> ConnectionInfo:
        try:
            await self.open()
            version = await asyncio.wait_for(self.fetch_version(), self.timeout_s * 2)
            return ConnectionInfo(ok=True, message="连接成功", version=version)
        except Exception as exc:  # noqa: BLE001 - 需要对驱动异常统一分类
            kind, message = classify_connection_error(self.db_type, exc)
            # 1.4.1：把驱动原文带到测试连接结果里，便于区分端口/监听/客户端库/账号问题
            return ConnectionInfo(
                ok=False,
                message=f"{message}（原始错误：{driver_detail(exc)}）"[:500],
                error_kind=kind,
            )
        finally:
            try:
                await self.close()
            except Exception:  # noqa: BLE001
                pass

    async def fetch_optional_metrics(self) -> list[MetricSample]:
        """可选指标：超时或失败不影响本次采集。"""
        return []

    def self_session_id(self) -> str | None:
        """采集连接自身的会话 ID；驱动支持时返回（如 SQL Server @@SPID）。"""
        return None

    def align_derived_metrics(
        self, metrics: list[MetricSample], sessions: Sequence[SessionSnapshot]
    ) -> list[MetricSample]:
        """按会话明细校正派生指标；默认不做额外处理，由具体采集器覆盖。"""
        return metrics

    async def collect(self) -> CollectionResult:
        self._timings.clear()
        try:
            sessions = await asyncio.wait_for(self.fetch_sessions(), self.timeout_s)
        except asyncio.TimeoutError:
            # v2.7：超时后释放专用执行器/连接，防止挂死线程继续占用资源
            self.reset_executor()
            raise
        # v2.3：统一过滤监控账号会话与非阻塞空 SQL 空闲会话，指标与落库同源；
        # v2.4：同时排除采集连接自身会话（如 SQL Server @@SPID）。
        sessions = filter_self_and_idle_sessions(
            sessions, self.conn.username, self.self_session_id()
        )
        try:
            metrics = await asyncio.wait_for(self.fetch_metrics(), self.timeout_s)
        except asyncio.TimeoutError:
            self.reset_executor()
            raise
        self._collect_ticks += 1
        every_n = max(int(self.optional_metrics_every_n), 1)
        if self._collect_ticks % every_n == 0:
            try:
                # 可选指标（如数据库容量）单独限时，避免个别慢查询拖垮整次采集
                optional = await asyncio.wait_for(
                    self.fetch_optional_metrics(), timeout=min(self.timeout_s, 1.0)
                )
                metrics = [*metrics, *optional]
            except Exception:  # noqa: BLE001 - 可选指标失败必须静默降级
                pass
        captured = count_blocked(sessions)
        reported = next(
            (float(m.value) for m in metrics if m.name == "blocking_sessions"), 0.0
        )
        reason: int | None = None
        if reported > 0 and captured == 0:
            reason = self._blocking_reason or DEFAULT_BLOCKING_REASON.get(
                self.db_type, BLOCKING_REASON_UNKNOWN
            )
        self._blocking_reason = None
        # v2.1：会话数/阻塞数与会话快照同源，保证趋势图数值 = 快照明细条数。
        # 以本次采集到的会话为准覆盖源库指标（各库 active 口径不同，直接覆盖避免偏差）。
        metrics = _align_session_metrics(metrics, sessions)
        metrics = self.align_derived_metrics(metrics, sessions)
        runtime_stats.set_last_stage_timings(self.timings())
        return CollectionResult(
            sessions=sessions,
            waits=self.derive_waits(sessions),
            metrics=metrics,
            blocking_captured=captured,
            blocking_reason=reason,
            timings=self.timings(),
        )

    async def fetch_error_logs(self, max_lines: int = LOG_DEFAULT_LINES) -> LogFetchResult:
        """读取最近错误/告警日志（手动触发）。失败返回分类原因而非抛异常。

        1.4.1：整体预算 = 建连预算（``timeout_s``）+ 读取预算（按行数 15s/30s）。
        原实现只给读取预算，Oracle thick 建连本身要数秒时，留给查询的时间被挤没。
        """
        limit = max(1, min(int(max_lines or LOG_DEFAULT_LINES), LOG_MAX_LINES))
        budget = self.timeout_s + read_timeout_for(limit)
        try:
            lines = await asyncio.wait_for(self._fetch_error_log_lines(limit), budget)
            return LogFetchResult.success(lines[-limit:])
        except Exception as exc:  # noqa: BLE001 - 需要把驱动异常转为可读提示
            kind, message = classify_log_error(self.db_type, exc)
            return LogFetchResult.failure(kind, message, detail=driver_detail(exc))
        finally:
            # 1.4.1：关闭连接单独限时；thick 模式下若执行器线程已挂死，直接丢弃该执行器
            try:
                await asyncio.wait_for(self.close(), LOG_CLOSE_TIMEOUT_S)
            except Exception:  # noqa: BLE001 - 关闭失败不影响本次采集结果
                pass
            self.reset_executor()

    @abstractmethod
    async def _fetch_error_log_lines(self, max_lines: int) -> list[str]: ...

    @staticmethod
    def derive_waits(sessions: Sequence[SessionSnapshot]) -> list[WaitSample]:
        """由快照生成等待事件样本（仅记录有等待事件的会话）。"""
        samples: list[WaitSample] = []
        for s in sessions:
            if s.wait_event and s.wait_event.upper() not in ("", "NONE", "UNKNOWN"):
                samples.append(
                    WaitSample(
                        session_id=s.session_id,
                        event_name=s.wait_event,
                        wait_class=s.wait_class or classify("", s.wait_event).wait_class,
                        wait_resource=s.wait_resource or "other",
                        wait_ms=max(int(s.wait_ms or 0), 0),
                    )
                )
        return samples
