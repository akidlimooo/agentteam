"""T1：心跳周期与看门狗超时的契约测试。

背景：v2.7 维护循环 60 秒才报一次心跳，看门狗 30 秒即判超时，导致必然循环重启。
这里锁定“超时 >= 2 倍最长心跳周期”的契约，防止再次出现周期不匹配。
"""

from __future__ import annotations

import pytest

from app.core.config import Settings
from app.services.watchdog import HEARTBEAT_TIMEOUT_S, validate_heartbeat_periods

# 各组件上报心跳的周期（秒）
DEFAULT_PERIODS = {
    "maintenance": 60.0,
    "health_watch": 30.0,
    "scheduler": 5.0,
    "storage": 2.0,
}


def test_default_timeout_covers_all_heartbeat_periods() -> None:
    """默认超时阈值必须 >= 2 倍最长心跳周期，且校验通过。"""
    assert HEARTBEAT_TIMEOUT_S >= 2 * max(DEFAULT_PERIODS.values())
    validate_heartbeat_periods(DEFAULT_PERIODS, HEARTBEAT_TIMEOUT_S)  # 不抛错即通过


def test_contract_rejects_short_timeout() -> None:
    """周期与超时不满足 2 倍关系时，启动校验必须抛 ValueError。"""
    with pytest.raises(ValueError):
        validate_heartbeat_periods({"maintenance": 60.0}, 100.0)
    # 边界：恰好 2 倍允许
    validate_heartbeat_periods({"maintenance": 60.0}, 120.0)


def test_contract_ignores_empty_periods() -> None:
    """没有注册心跳时不做校验（例如关闭全部维护任务）。"""
    validate_heartbeat_periods({}, 1.0)


def test_settings_expose_watchdog_thresholds() -> None:
    """看门狗超时与连续缺失阈值可通过配置调整（默认值与原行为兼容）。"""
    settings = Settings(_env_file=None)
    assert settings.watchdog_heartbeat_timeout_s == HEARTBEAT_TIMEOUT_S
    assert settings.watchdog_heartbeat_timeout_s >= 2 * max(DEFAULT_PERIODS.values())
    assert settings.watchdog_miss_threshold == 2
