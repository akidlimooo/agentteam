"""1.4.1：会话快照只存「活跃 + 阻塞相关」会话（容量治理）。"""

from __future__ import annotations

from datetime import datetime, timezone

from app.collectors.base import CollectionResult, SessionSnapshot
from app.core.config import Settings
from app.services.storage import StorageService, select_storable_sessions


def _session(session_id: str, status: str | None, **kwargs) -> SessionSnapshot:
    return SessionSnapshot(session_id=session_id, db_user="app", status=status, **kwargs)


def test_keeps_active_sessions():
    sessions = [_session("1", "ACTIVE"), _session("2", "active"), _session("3", "Query")]

    kept = select_storable_sessions(sessions)

    assert [s.session_id for s in kept] == ["1", "2", "3"]


def test_drops_idle_sessions():
    sessions = [
        _session("1", "ACTIVE"),
        _session("2", "INACTIVE"),
        _session("3", "Sleep"),
        _session("4", "idle"),
        _session("5", "idle in transaction"),
    ]

    kept = select_storable_sessions(sessions)

    assert [s.session_id for s in kept] == ["1"]


def test_keeps_blocked_and_blocker_sessions():
    """空闲会话参与阻塞链时必须保留（被阻塞者与阻塞者都要留）。"""
    sessions = [
        _session("10", "INACTIVE"),  # 阻塞者：自身空闲，但阻塞了 11
        _session("11", "ACTIVE", blocking_session_id="10", wait_event="enq: TX"),
        _session("12", "INACTIVE"),  # 纯空闲，丢弃
    ]

    kept = select_storable_sessions(sessions)

    assert {s.session_id for s in kept} == {"10", "11"}


def test_keeps_waiting_session_even_when_status_idle():
    sessions = [_session("21", "INACTIVE", wait_event="ClientRead", wait_class="NETWORK")]

    kept = select_storable_sessions(sessions)

    assert [s.session_id for s in kept] == ["21"]


def test_keeps_session_with_unknown_status():
    sessions = [_session("31", None), _session("32", "")]

    kept = select_storable_sessions(sessions)

    assert {s.session_id for s in kept} == {"31", "32"}


def test_enqueue_active_only_filters_idle_sessions():
    service = StorageService("postgresql://postgres@127.0.0.1:55432/dbops_test")
    ts = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    result = CollectionResult(
        sessions=[
            _session("1", "ACTIVE"),
            _session("2", "INACTIVE"),
            _session("3", "INACTIVE"),  # 阻塞者
            _session("4", "ACTIVE", blocking_session_id="3"),
        ]
    )

    service.enqueue(1, ts, result, active_only=True)

    stored = [row[2] for row in service._snapshots]
    assert stored == ["1", "3", "4"]


def test_enqueue_without_active_only_keeps_all_sessions():
    service = StorageService("postgresql://postgres@127.0.0.1:55432/dbops_test")
    ts = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    result = CollectionResult(sessions=[_session("1", "ACTIVE"), _session("2", "INACTIVE")])

    service.enqueue(1, ts, result)

    assert [row[2] for row in service._snapshots] == ["1", "2"]


def test_setting_enables_active_only_by_default():
    assert Settings().session_store_active_only is True
