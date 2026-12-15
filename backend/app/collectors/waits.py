"""四库等待事件统一映射。

统一三层模型：
- 等待类别 wait_class（IO / LOCK / CPU / MEMORY / NETWORK / COMMIT / APPLICATION / OTHER）
- 等待时长 wait_ms（由采集器按各库视图换算）
- 等待资源 wait_resource（disk / lock / cpu / memory / network / redo / application / other）
"""

from __future__ import annotations

from dataclasses import dataclass

WAIT_CLASSES = ("IO", "LOCK", "CPU", "MEMORY", "NETWORK", "COMMIT", "APPLICATION", "OTHER")

CLASS_RESOURCE = {
    "IO": "disk",
    "LOCK": "lock",
    "CPU": "cpu",
    "MEMORY": "memory",
    "NETWORK": "network",
    "COMMIT": "redo",
    "APPLICATION": "application",
    "OTHER": "other",
}

# Oracle v$session.wait_class -> 统一类别
ORACLE_WAIT_CLASS = {
    "application": "APPLICATION",
    "commit": "COMMIT",
    "concurrency": "LOCK",
    "cluster": "NETWORK",
    "configuration": "OTHER",
    "network": "NETWORK",
    "queueing": "LOCK",
    "scheduler": "CPU",
    "system i/o": "IO",
    "user i/o": "IO",
    "administrative": "OTHER",
    "other": "OTHER",
    "idle": "OTHER",
}

# 常见 Oracle 事件精确归类（优先于 wait_class）
ORACLE_EVENTS = {
    "db file sequential read": "IO",
    "db file scattered read": "IO",
    "db file parallel read": "IO",
    "direct path read": "IO",
    "direct path write": "IO",
    "log file sync": "COMMIT",
    "log file parallel write": "IO",
    "log buffer space": "IO",
    "enq: tx - row lock contention": "LOCK",
    "enq: tx - allocate itl entry": "LOCK",
    "enq: tx - index contention": "LOCK",
    "enq: tm - contention": "LOCK",
    "library cache lock": "LOCK",
    "library cache pin": "LOCK",
    "row cache lock": "LOCK",
    "buffer busy waits": "LOCK",
    "latch: cache buffers chains": "LOCK",
    "latch free": "LOCK",
    "cursor: pin s wait on x": "LOCK",
    "gc cr block 2-way": "NETWORK",
    "gc current block 2-way": "NETWORK",
    "sql*net message from client": "NETWORK",
    "sql*net message to client": "NETWORK",
    "sql*net more data to client": "NETWORK",
    "sql*net more data from client": "NETWORK",
    "pga memory operation": "MEMORY",
    "resmgr: cpu quantum": "CPU",
    "resmgr:cpu quantum": "CPU",
    "smon timer": "OTHER",
    "rdbms ipc message": "OTHER",
}

# PostgreSQL wait_event_type（PG 12+）
PG_WAIT_TYPES = {
    "io": "IO",
    "lwlock": "LOCK",
    "lock": "LOCK",
    "bufferpin": "LOCK",
    "client": "NETWORK",
    "ipc": "NETWORK",
    "timeout": "OTHER",
    "activity": "OTHER",
    "extension": "OTHER",
    "injectionpoint": "OTHER",
    "cpu": "CPU",
}

# SQL Server 常见 wait_type
SQLSERVER_WAITS = {
    "async_network_io": "NETWORK",
    "network_io": "NETWORK",
    "sos_scheduler_yield": "CPU",
    "cxpacket": "CPU",
    "cxconsumer": "CPU",
    "cxproducer": "CPU",
    "threadpool": "CPU",
    "resource_semaphore": "MEMORY",
    "resource_semaphore_query_compile": "MEMORY",
    "cmemthread": "MEMORY",
    "writelog": "IO",
    "backupio": "IO",
    "io_completion": "IO",
    "diskio": "IO",
    "log_write_wait": "IO",
    "preemptive_os_diskio": "IO",
    "pageiolatch_sh": "IO",
    "pageiolatch_ex": "IO",
    "pageiolatch_up": "IO",
    "lck_m_s": "LOCK",
    "lck_m_x": "LOCK",
    "lck_m_u": "LOCK",
    "lck_m_is": "LOCK",
    "lck_m_ix": "LOCK",
    "lck_m_six": "LOCK",
    "lck_m_sch_s": "LOCK",
    "lck_m_sch_m": "LOCK",
    "pagelatch_sh": "LOCK",
    "pagelatch_ex": "LOCK",
    "pagelatch_up": "LOCK",
    "latch_ex": "LOCK",
    "latch_sh": "LOCK",
    "latch_up": "LOCK",
    "hadr_sync_commit": "NETWORK",
    "hadr_fabric": "NETWORK",
    "msql_xp": "NETWORK",
    "oledb": "NETWORK",
    "trace_write": "OTHER",
    "sql_trace_auto_position": "OTHER",
    "broker_connection": "NETWORK",
    "broker_receive": "NETWORK",
    "server_side_cursor": "OTHER",
    "sleep_forever": "OTHER",
}

# MySQL performance_schema 事件名前缀规则（按顺序匹配）
MYSQL_PREFIX_RULES: tuple[tuple[str, str], ...] = (
    ("wait/io/file/", "IO"),
    ("wait/io/table/", "IO"),
    ("wait/io/socket/", "NETWORK"),
    ("wait/io/", "IO"),
    ("wait/lock/", "LOCK"),
    ("wait/synch/rwlock/", "LOCK"),
    ("wait/synch/mutex/", "LOCK"),
    ("wait/synch/cond/", "LOCK"),
    ("wait/synch/", "LOCK"),
    ("wait/", "OTHER"),
)


@dataclass(frozen=True, slots=True)
class WaitClassification:
    event_name: str
    wait_class: str
    wait_resource: str


def _split_class_resource(wait_class: str) -> tuple[str, str]:
    if wait_class not in CLASS_RESOURCE:
        return "OTHER", CLASS_RESOURCE["OTHER"]
    return wait_class, CLASS_RESOURCE[wait_class]


def classify(
    db_type: str, event_name: str | None, fallback_class: str | None = None
) -> WaitClassification:
    """把各库原始等待事件归一到统一模型。未识别事件归入 OTHER。"""
    raw = (event_name or "").strip()
    lowered = raw.lower()
    wait_class = ""

    if db_type == "oracle":
        wait_class = ORACLE_EVENTS.get(lowered, "")
        if not wait_class and fallback_class:
            wait_class = ORACLE_WAIT_CLASS.get(fallback_class.strip().lower(), "")
    elif db_type == "postgresql":
        # PG 的 wait_event_type（如 Client / Lock / IO）比事件名更稳定，优先使用
        if fallback_class:
            wait_class = PG_WAIT_TYPES.get(fallback_class.strip().lower(), "")
        if not wait_class:
            wait_class = PG_WAIT_TYPES.get(lowered, "")
        if not wait_class and lowered.startswith("lwlock"):
            wait_class = "LOCK"
    elif db_type == "sqlserver":
        wait_class = SQLSERVER_WAITS.get(lowered, "")
        if not wait_class:
            if lowered.startswith(("lck_m_", "latch_", "pagelatch_")):
                wait_class = "LOCK"
            elif lowered.startswith(("pageiolatch_", "io_")):
                wait_class = "IO"
            elif lowered.startswith(("async_network_io", "network_io")):
                wait_class = "NETWORK"
            elif lowered.startswith(("resource_semaphore", "cmemthread")):
                wait_class = "MEMORY"
    elif db_type == "mysql":
        for prefix, cls in MYSQL_PREFIX_RULES:
            if lowered.startswith(prefix):
                wait_class = cls
                break

    wait_class, resource = _split_class_resource(wait_class)
    return WaitClassification(event_name=raw or "UNKNOWN", wait_class=wait_class, wait_resource=resource)
