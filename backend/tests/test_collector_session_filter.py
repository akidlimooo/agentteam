"""v2.3 采集层统一过滤：监控账号会话、非阻塞空 SQL 会话（四库共用）。"""

from __future__ import annotations

import pytest

from app.collectors.base import SessionSnapshot, filter_self_and_idle_sessions

DB_TYPES = ["oracle", "mysql", "postgresql", "sqlserver"]


@pytest.mark.parametrize("db_type", DB_TYPES)
def test_monitor_user_sessions_removed(db_type):
    sessions = [
        SessionSnapshot(session_id="1", db_user="dbops_mon", sql_text="SELECT 1"),
        SessionSnapshot(session_id="2", db_user="biz_user", sql_text="SELECT 2"),
    ]

    result = filter_self_and_idle_sessions(sessions, "dbops_mon")

    assert [s.session_id for s in result] == ["2"]


def test_monitor_user_compare_is_case_insensitive():
    sessions = [
        SessionSnapshot(session_id="1", db_user="DBOPS_MON", sql_text="SELECT 1"),
        SessionSnapshot(session_id="2", db_user="biz_user", sql_text="SELECT 2"),
    ]

    result = filter_self_and_idle_sessions(sessions, "dbops_mon")

    assert [s.session_id for s in result] == ["2"]


def test_other_user_sessions_kept():
    sessions = [SessionSnapshot(session_id="1", db_user="biz_user", sql_text="SELECT 1")]

    assert len(filter_self_and_idle_sessions(sessions, "dbops_mon")) == 1


def test_empty_sql_idle_session_removed():
    sessions = [
        SessionSnapshot(session_id="1", db_user="biz_user", sql_text=None),
        SessionSnapshot(session_id="2", db_user="biz_user", sql_text="   "),
        SessionSnapshot(session_id="3", db_user="biz_user", sql_text="SELECT 3"),
    ]

    result = filter_self_and_idle_sessions(sessions, "dbops_mon")

    assert [s.session_id for s in result] == ["3"]


def test_empty_sql_blocked_session_kept():
    sessions = [
        SessionSnapshot(session_id="1", db_user="biz_user", sql_text="SELECT 1"),
        SessionSnapshot(
            session_id="2", db_user="biz_user", sql_text=None, blocking_session_id="1"
        ),
    ]

    result = filter_self_and_idle_sessions(sessions, "dbops_mon")

    assert [s.session_id for s in result] == ["1", "2"]


def test_empty_sql_blocker_session_kept():
    sessions = [
        SessionSnapshot(session_id="1", db_user="biz_user", sql_text=None),
        SessionSnapshot(
            session_id="2", db_user="biz_user", sql_text="UPDATE t", blocking_session_id="1"
        ),
    ]

    result = filter_self_and_idle_sessions(sessions, "dbops_mon")

    assert [s.session_id for s in result] == ["1", "2"]


def test_whitespace_only_sql_treated_as_empty():
    sessions = [
        SessionSnapshot(session_id="1", db_user="biz_user", sql_text="\n\t  \n"),
        SessionSnapshot(session_id="2", db_user="biz_user", sql_text="  \r\n "),
    ]

    result = filter_self_and_idle_sessions(sessions, "dbops_mon")

    assert result == []


@pytest.mark.parametrize("probe_sql", ["select 1", "use master"])
def test_monitor_probe_statements_removed(probe_sql):
    """SQL Server 平台连接初始化的探测语句随监控账号一并剔除。"""
    sessions = [
        SessionSnapshot(session_id="51", db_user="sa_monitor", sql_text=probe_sql),
        SessionSnapshot(session_id="52", db_user="biz_user", sql_text="SELECT 2"),
    ]

    result = filter_self_and_idle_sessions(sessions, "sa_monitor")

    assert [s.session_id for s in result] == ["52"]


def test_other_user_probe_statements_kept():
    """不做全局 SQL 黑名单：非监控账号的 select 1 仍保留。"""
    sessions = [SessionSnapshot(session_id="1", db_user="biz_user", sql_text="select 1")]

    result = filter_self_and_idle_sessions(sessions, "dbops_mon")

    assert [s.session_id for s in result] == ["1"]


def test_empty_monitor_user_does_not_filter_accounts():
    sessions = [
        SessionSnapshot(session_id="1", db_user=None, sql_text="SELECT 1"),
        SessionSnapshot(session_id="2", db_user="biz_user", sql_text="SELECT 2"),
    ]

    result = filter_self_and_idle_sessions(sessions, None)

    assert [s.session_id for s in result] == ["1", "2"]


def test_self_session_id_removed_even_when_db_user_differs():
    """v2.4：采集连接自身 SPID 始终剔除，即使登录名与配置账号不一致。"""
    sessions = [
        SessionSnapshot(session_id="77", db_user="DOMAIN\\monitor", sql_text="select 1"),
        SessionSnapshot(session_id="78", db_user="biz_user", sql_text="SELECT 2"),
    ]

    result = filter_self_and_idle_sessions(sessions, "monitor", self_session_id="77")

    assert [s.session_id for s in result] == ["78"]


def test_self_session_id_none_keeps_behavior():
    sessions = [SessionSnapshot(session_id="1", db_user="biz_user", sql_text="SELECT 1")]

    assert len(filter_self_and_idle_sessions(sessions, "dbops_mon", None)) == 1


def test_self_session_blocked_relation_removed_but_peer_kept():
    """自身连接即使参与阻塞关系也被剔除，其他会话保持原有阻塞保留规则。"""
    sessions = [
        SessionSnapshot(session_id="10", db_user="DOMAIN\\monitor", sql_text="select 1"),
        SessionSnapshot(
            session_id="11", db_user="biz_user", sql_text="SELECT 2", blocking_session_id="10"
        ),
    ]

    result = filter_self_and_idle_sessions(sessions, "monitor", self_session_id="10")

    assert [s.session_id for s in result] == ["11"]
