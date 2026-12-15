"""T7：概览接口 7 天原始点性能（P95 < 500ms）。

数据口径与 test_perf_2_5 一致：1 实例 × 7 天 × 每 5 秒一个采集点。
"""

from __future__ import annotations

import statistics
import time
from datetime import datetime, timedelta
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.seed_perf_data import seed_dataset  # noqa: E402

pytestmark = pytest.mark.perf

DAYS = 7
SESSIONS_PER_TICK = 2
ROUNDS = 5
P95_LIMIT_MS = 500.0


def _q(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def _p95(samples: list[float]) -> float:
    ordered = sorted(samples)
    index = max(int(round(0.95 * len(ordered))) - 1, 0)
    return ordered[index]


async def test_overview_raw_seven_days_p95(client, auth_headers):
    created = await client.post(
        "/api/instances",
        json={
            "name": "perf-overview",
            "db_type": "sqlserver",
            "host": "127.0.0.1",
            "port": 1433,
            "database_name": "dbops_test",
            "username": "sa",
            "password": "postgres",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    instance_id = created.json()["id"]
    pool = client.app.state.storage.pool
    seeded = await seed_dataset(
        pool, [instance_id], days=DAYS, sessions_per_tick=SESSIONS_PER_TICK
    )
    end: datetime = seeded["end"]
    window = f"start={_q(end - timedelta(days=DAYS))}&end={_q(end)}"
    url = f"/api/instances/{instance_id}/overview?{window}&points=raw&refresh=true"

    samples: list[float] = []
    for _ in range(ROUNDS):
        started = time.perf_counter()
        response = await client.get(url, headers=auth_headers)
        samples.append((time.perf_counter() - started) * 1000)
        assert response.status_code == 200, response.text

    body = response.json()
    assert 0 < len(body["series"]["connections_total"]) <= 500
    p95 = _p95(samples)
    print(
        f"overview raw 7d 耗时: p50={statistics.median(samples):.0f}ms "
        f"p95={p95:.0f}ms max={max(samples):.0f}ms"
    )
    assert p95 < P95_LIMIT_MS, f"概览 7 天原始点 P95={p95:.0f}ms 超过 {P95_LIMIT_MS:.0f}ms"
