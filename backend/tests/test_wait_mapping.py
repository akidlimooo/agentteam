"""等待事件统一映射测试（四库 + 未知事件）。"""

from __future__ import annotations

import pytest

from app.collectors.waits import CLASS_RESOURCE, WAIT_CLASSES, classify


def test_oracle_events():
    cases = {
        "db file sequential read": ("IO", "disk"),
        "log file sync": ("COMMIT", "redo"),
        "enq: TX - row lock contention": ("LOCK", "lock"),
        "SQL*Net message from client": ("NETWORK", "network"),
        "PGA memory operation": ("MEMORY", "memory"),
    }
    for event, expected in cases.items():
        result = classify("oracle", event)
        assert (result.wait_class, result.wait_resource) == expected, event


def test_oracle_wait_class_fallback():
    # 未知事件，但 v$session 自带 wait_class
    result = classify("oracle", "some new event", "User I/O")
    assert result.wait_class == "IO"
    assert result.wait_resource == "disk"


def test_postgresql_wait_types():
    assert classify("postgresql", "ClientRead", "Client").wait_class == "NETWORK"
    assert classify("postgresql", "relation", "Lock").wait_class == "LOCK"
    assert classify("postgresql", "DataFileWrite", "IO").wait_class == "IO"
    assert classify("postgresql", "BufferPin", "BufferPin").wait_class == "LOCK"


def test_sqlserver_wait_types():
    assert classify("sqlserver", "PAGEIOLATCH_SH").wait_class == "IO"
    assert classify("sqlserver", "LCK_M_X").wait_class == "LOCK"
    assert classify("sqlserver", "ASYNC_NETWORK_IO").wait_class == "NETWORK"
    assert classify("sqlserver", "SOS_SCHEDULER_YIELD").wait_class == "CPU"
    assert classify("sqlserver", "RESOURCE_SEMAPHORE").wait_class == "MEMORY"
    # 前缀规则
    assert classify("sqlserver", "LCK_M_U").wait_class == "LOCK"
    assert classify("sqlserver", "PAGEIOLATCH_EX").wait_class == "IO"


def test_mysql_prefix_rules():
    assert classify("mysql", "wait/io/file/innodb/innodb_data_file").wait_class == "IO"
    assert classify("mysql", "wait/lock/metadata/sql/mdl").wait_class == "LOCK"
    assert classify("mysql", "wait/synch/mutex/innodb/buf_pool_mutex").wait_class == "LOCK"
    assert classify("mysql", "wait/io/socket/sql/client_connection").wait_class == "NETWORK"


@pytest.mark.parametrize("db_type", ["oracle", "mysql", "postgresql", "sqlserver", "unknown-db"])
def test_unknown_event_falls_back_to_other(db_type):
    result = classify(db_type, "completely-unknown-event-xyz")
    assert result.wait_class == "OTHER"
    assert result.wait_resource == "other"
    assert result.event_name == "completely-unknown-event-xyz"


def test_empty_event():
    result = classify("mysql", None)
    assert result.event_name == "UNKNOWN"
    assert result.wait_class == "OTHER"


def test_class_resource_consistency():
    for cls in WAIT_CLASSES:
        assert cls in CLASS_RESOURCE
