"""采集器注册表与工厂。"""

from __future__ import annotations

from app.collectors.base import BaseCollector, InstanceConn
from app.collectors.mysql import MySQLCollector
from app.collectors.oracle import OracleCollector
from app.collectors.postgresql import PostgreSQLCollector
from app.collectors.sqlserver import SQLServerCollector

DB_TYPES = ("oracle", "mysql", "postgresql", "sqlserver")

_COLLECTORS: dict[str, type[BaseCollector]] = {
    "oracle": OracleCollector,
    "mysql": MySQLCollector,
    "postgresql": PostgreSQLCollector,
    "sqlserver": SQLServerCollector,
}


def build_collector(
    db_type: str,
    conn: InstanceConn,
    timeout_s: float = 2.0,
    query_timeout_s: float | None = None,
) -> BaseCollector:
    """构造采集器。

    - ``timeout_s``：建连与单次采集的整体预算；
    - ``query_timeout_s``：单条 SQL 允许的最长时间（目前仅 Oracle 支持，用于 ADR 告警日志
      这类慢查询）；为空时与 ``timeout_s`` 一致。
    """
    if db_type not in _COLLECTORS:
        raise ValueError(f"不支持的数据库类型: {db_type}")
    if db_type == "oracle" and query_timeout_s is not None:
        return OracleCollector(conn, timeout_s, query_timeout_s=query_timeout_s)
    return _COLLECTORS[db_type](conn, timeout_s)
