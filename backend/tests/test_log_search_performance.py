"""1.2 T7：日志检索 1 万行规模性能（P95 < 300ms）。"""

from __future__ import annotations

import statistics
import time
from datetime import datetime, timedelta, timezone

import pytest

from app.services import partitions

pytestmark = pytest.mark.perf

ROWS = 10_000
ROUNDS = 5
P95_LIMIT_MS = 300.0


def _p95(samples: list[float]) -> float:
    ordered = sorted(samples)
    index = max(int(round(0.95 * len(ordered))) - 1, 0)
    return ordered[index]


async def test_log_search_ten_thousand_rows_p95(client, auth_headers):
    created = await client.post(
        "/api/instances",
        json={
            "name": "perf-logs",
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

    base = datetime.now(timezone.utc).replace(microsecond=0)
    # 用例自备日分区：跨零点运行时 ROWS 范围会落到前一天
    await partitions.ensure_partitions_for_days(
        pool,
        "log_entries",
        {(base - timedelta(seconds=ROWS)).date(), base.date()},
    )
    payload = []
    for index in range(ROWS):
        ts = base - timedelta(seconds=index)
        code = "ORA-00600" if index % 10 == 0 else None
        message = f"日志行 {index:05d} ORA-00600 内部错误" if code else f"日志行 {index:05d} 正常运行"
        payload.append((instance_id, ts, "ERROR" if code else "INFO", code, message, f"fp-{index}"))
    for chunk_start in range(0, ROWS, 2000):
        await pool.executemany(
            "INSERT INTO log_entries (instance_id, ts, level, error_code, source, message, raw, fingerprint) "
            "VALUES ($1, $2, $3, $4, 'alert', $5, $5, $6) ON CONFLICT DO NOTHING",
            payload[chunk_start : chunk_start + 2000],
        )

    params = {
        "instance_id": instance_id,
        "start": (base - timedelta(seconds=ROWS + 60)).isoformat(),
        "end": (base + timedelta(seconds=60)).isoformat(),
        "q": "ORA-00600",
        "limit": 100,
    }
    samples: list[float] = []
    for _ in range(ROUNDS):
        started = time.perf_counter()
        response = await client.get("/api/logs", params=params, headers=auth_headers)
        samples.append((time.perf_counter() - started) * 1000)
        assert response.status_code == 200, response.text
        assert response.json()["items"]

    p95 = _p95(samples)
    print(
        f"日志检索 1 万行耗时: p95={p95:.1f}ms 均值={statistics.mean(samples):.1f}ms "
        f"上限={P95_LIMIT_MS}ms"
    )
    assert p95 < P95_LIMIT_MS, f"日志检索 P95={p95:.1f}ms 超过 {P95_LIMIT_MS}ms（样本 {statistics.mean(samples):.1f}ms 均值）"
