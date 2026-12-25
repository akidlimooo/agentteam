"""1.4 P6：删除采集记录（联动删除 1 万行结构化日志）性能 ≤3s。"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest

from app.services import partitions

pytestmark = pytest.mark.perf

ROWS = 10_000
LIMIT_S = 3.0


async def test_delete_collect_with_ten_thousand_entries(client, auth_headers):
    """删除一条关联 1 万行日志的采集记录：接口耗时 ≤3s 且日志行全被删除。"""
    created = await client.post(
        "/api/instances",
        json={
            "name": "perf-log-delete",
            "db_type": "postgresql",
            "host": "127.0.0.1",
            "port": 5432,
            "database_name": "dbops_test",
            "username": "postgres",
            "password": "postgres",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    instance_id = int(created.json()["id"])
    pool = client.app.state.storage.pool

    collect_id = int(
        await pool.fetchval(
            "INSERT INTO log_collects (instance_id, status, lines, content) "
            "VALUES ($1, 'done', $2, '') RETURNING id",
            instance_id,
            ROWS,
        )
    )
    base = datetime.now(timezone.utc).replace(microsecond=0)
    await partitions.ensure_partitions_for_days(
        pool,
        "log_entries",
        {(base - timedelta(seconds=ROWS)).date(), base.date()},
    )
    rows = [
        (
            instance_id,
            collect_id,
            base - timedelta(seconds=index),
            "ERROR",
            f"日志行 {index:05d} ORA-00600 内部错误",
            f"fp-delete-{index}",
        )
        for index in range(ROWS)
    ]
    for chunk_start in range(0, ROWS, 2000):
        await pool.executemany(
            "INSERT INTO log_entries "
            "(instance_id, log_collect_id, ts, level, source, message, raw, fingerprint) "
            "VALUES ($1, $2, $3, $4, 'alert', $5, $5, $6) ON CONFLICT DO NOTHING",
            rows[chunk_start : chunk_start + 2000],
        )
    assert int(await pool.fetchval("SELECT count(*) FROM log_entries")) == ROWS

    started = time.perf_counter()
    response = await client.delete(
        f"/api/instances/{instance_id}/logs/{collect_id}", headers=auth_headers
    )
    elapsed = time.perf_counter() - started

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["deleted_entries"] == ROWS
    assert body["had_entries"] is True
    assert elapsed <= LIMIT_S, f"删除 1 万行耗时 {elapsed:.2f}s，超过阈值 {LIMIT_S}s"
    assert int(await pool.fetchval("SELECT count(*) FROM log_entries")) == 0
    assert await pool.fetchval("SELECT count(*) FROM log_collects") == 0
