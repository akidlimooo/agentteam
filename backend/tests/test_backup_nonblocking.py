"""v2.6：备份移出事件循环、单飞与失败隔离。"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.services.maintenance import auto_backup as _auto_backup
from app.services import backup as backup_service
from app.services.backup import build_backup


async def _seed_wait_summary(pool, rows: int = 2000) -> None:
    bucket = datetime.now(timezone.utc)
    records = [
        (bucket, 1, "IO", f"event-{index}", 1, 10, 10) for index in range(rows)
    ]
    async with pool.acquire() as conn:
        await conn.executemany(
            "INSERT INTO wait_summary (bucket_ts, instance_id, wait_class, event_name, "
            "sample_count, total_ms, max_ms) VALUES ($1, $2, $3, $4, $5, $6, $7)",
            records,
        )


async def test_backup_serialization_does_not_block_event_loop(pool, settings, monkeypatch):
    """备份的 JSON 序列化/打包必须在线程中执行，事件循环延迟保持可控。"""
    await _seed_wait_summary(pool, 1200)

    original = backup_service._dump_batch
    calls = {"count": 0}

    def slow_dump(rows):  # 模拟大表序列化耗时
        calls["count"] += 1
        time.sleep(0.35)
        return original(rows)

    monkeypatch.setattr(backup_service, "_dump_batch", slow_dump)

    lags: list[float] = []
    done = asyncio.Event()

    async def sampler() -> None:
        loop = asyncio.get_running_loop()
        while not done.is_set():
            started = loop.time()
            await asyncio.sleep(0.01)
            lags.append(max((loop.time() - started - 0.01) * 1000, 0.0))

    sampler_task = asyncio.create_task(sampler())
    try:
        result = await build_backup(pool, settings.backup_path)
    finally:
        done.set()
        await sampler_task

    assert calls["count"] >= 1
    assert result["size_bytes"] > 0
    assert result["manifest"]["tables"]["wait_summary"] == 1200
    assert lags, "未采集到事件循环延迟样本"
    assert max(lags) < 200, f"备份期间事件循环最大延迟 {max(lags):.0f}ms，超出 200ms"


async def test_backup_reads_tables_in_batches(pool, settings, monkeypatch):
    """单表数据量大时必须分批读取，结果仍完整。"""
    monkeypatch.setattr(backup_service, "BATCH_ROWS", 1)
    await _seed_wait_summary(pool, 3)
    result = await build_backup(pool, settings.backup_path)
    assert result["manifest"]["tables"]["wait_summary"] == 3


def _state(settings, pool, session_factory) -> SimpleNamespace:
    return SimpleNamespace(
        settings=settings,
        storage=SimpleNamespace(pool=pool),
        session_factory=session_factory,
        backup_lock=asyncio.Lock(),
    )


async def test_auto_backup_is_single_flight(settings, pool, session_factory, monkeypatch):
    """并发触发自动备份时只执行一次（单飞）。"""
    calls: list[str] = []

    async def fake_build(pool_arg, target_dir, include_detail=False, filename=None):
        calls.append(filename or "")
        await asyncio.sleep(0.2)
        path = target_dir / (filename or "auto.tar.gz")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"backup")
        return {
            "filename": filename,
            "path": str(path),
            "size_bytes": 6,
            "manifest": {"tables": {}},
        }

    monkeypatch.setattr(backup_service, "build_backup", fake_build)
    state = _state(settings, pool, session_factory)

    await asyncio.gather(_auto_backup(state), _auto_backup(state))

    assert len(calls) == 1


async def test_auto_backup_failure_does_not_propagate(settings, pool, session_factory, monkeypatch):
    """备份失败只记录日志，不能把异常抛给维护循环。"""

    async def boom(*args, **kwargs):
        raise RuntimeError("backup failed")

    monkeypatch.setattr(backup_service, "build_backup", boom)
    state = _state(settings, pool, session_factory)

    await _auto_backup(state)  # 不应抛异常
