"""1.2 T7：日志检索接口（过滤、keyset 分页、参数校验、兼容性）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services import partitions

pytestmark = pytest.mark.asyncio


async def _instance(pool, name: str) -> int:
    return int(
        await pool.fetchval(
            "INSERT INTO instances (name, db_type, host, port, username, password_enc) "
            "VALUES ($1, 'postgresql', '127.0.0.1', 5432, 'postgres', 'enc') RETURNING id",
            name,
        )
    )


async def _insert_rows(pool, instance_id: int, rows: list[tuple[datetime, str, str, str]]) -> None:
    # 用例自备日分区，避免跨零点时依赖“今天/昨天”分区的残留状态
    await partitions.ensure_partitions_for_days(
        pool, "log_entries", {ts.astimezone(timezone.utc).date() for ts, *_ in rows}
    )
    await pool.executemany(
        "INSERT INTO log_entries (instance_id, ts, level, error_code, source, message, raw, fingerprint) "
        "VALUES ($1, $2, $3, $4, 'alert', $5, $5, $6) ON CONFLICT DO NOTHING",
        [
            (instance_id, ts, level, code, message, f"{ts.isoformat()}-{index}")
            for index, (ts, level, code, message) in enumerate(rows)
        ],
    )


async def test_filter_by_level_and_instance(client, auth_headers):
    pool = client.app.state.storage.pool
    first = await _instance(pool, "search-a")
    second = await _instance(pool, "search-b")
    base = datetime.now(timezone.utc).replace(microsecond=0)
    await _insert_rows(
        pool,
        first,
        [
            (base - timedelta(seconds=30), "ERROR", "ORA-00600", "内部错误"),
            (base - timedelta(seconds=20), "WARN", None, "慢查询"),
            (base - timedelta(seconds=10), "ERROR", "ORA-04031", "内存不足"),
        ],
    )
    await _insert_rows(pool, second, [(base - timedelta(seconds=5), "ERROR", None, "另一实例错误")])

    response = await client.get(
        "/api/logs",
        params={"instance_id": first, "level": "ERROR", "limit": 50},
        headers=auth_headers,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert [item["message"] for item in body["items"]] == ["内存不足", "内部错误"]
    assert body["total_estimate"] == 2


async def test_keyword_search_matches_message_and_code(client, auth_headers):
    pool = client.app.state.storage.pool
    instance_id = await _instance(pool, "search-kw")
    base = datetime.now(timezone.utc).replace(microsecond=0)
    await _insert_rows(
        pool,
        instance_id,
        [
            (base - timedelta(seconds=30), "ERROR", "ORA-00600", "内部错误"),
            (base - timedelta(seconds=20), "INFO", None, "正常运行"),
            (base - timedelta(seconds=10), "ERROR", None, "出现 ORA-00600 错误"),
        ],
    )

    response = await client.get(
        "/api/logs",
        params={"instance_id": instance_id, "q": "ORA-00600", "limit": 50},
        headers=auth_headers,
    )

    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) == 2
    assert all("ORA-00600" in (item["message"] + (item["error_code"] or "")) for item in body["items"])


async def test_keyset_pagination_no_duplicates(client, auth_headers):
    pool = client.app.state.storage.pool
    instance_id = await _instance(pool, "search-page")
    base = datetime.now(timezone.utc).replace(microsecond=0)
    rows = [
        (base - timedelta(seconds=index), "ERROR", None, f"日志行 {index:03d}")
        for index in range(120)
    ]
    await _insert_rows(pool, instance_id, rows)

    seen: list[int] = []
    cursor = None
    for _ in range(5):
        params = {"instance_id": instance_id, "limit": 50}
        if cursor:
            params["cursor"] = cursor
        response = await client.get("/api/logs", params=params, headers=auth_headers)
        assert response.status_code == 200, response.text
        body = response.json()
        seen.extend(item["id"] for item in body["items"])
        cursor = body["next_cursor"]
        if not cursor:
            break

    assert len(seen) == 120
    assert len(set(seen)) == 120, "翻页出现重复记录"
    messages = [item["message"] for item in (await client.get(
        "/api/logs", params={"instance_id": instance_id, "limit": 200}, headers=auth_headers
    )).json()["items"]]
    assert messages[0] == "日志行 000"
    assert messages[-1] == "日志行 119"


async def test_unknown_params_rejected(client, auth_headers):
    pool = client.app.state.storage.pool
    instance_id = await _instance(pool, "search-bad")
    base = datetime.now(timezone.utc)

    bad_level = await client.get(
        "/api/logs",
        params={"instance_id": instance_id, "level": "TRACE"},
        headers=auth_headers,
    )
    too_many = await client.get(
        "/api/logs", params={"instance_id": instance_id, "limit": 1000}, headers=auth_headers
    )
    reversed_range = await client.get(
        "/api/logs",
        params={
            "instance_id": instance_id,
            "start": (base + timedelta(hours=1)).isoformat(),
            "end": base.isoformat(),
        },
        headers=auth_headers,
    )
    missing_instance = await client.get("/api/logs", headers=auth_headers)
    not_found = await client.get("/api/logs", params={"instance_id": 999999}, headers=auth_headers)

    assert bad_level.status_code == 422
    assert too_many.status_code == 422
    assert reversed_range.status_code == 422
    assert missing_instance.status_code == 422
    assert not_found.status_code == 404


async def test_old_endpoint_compatible(client, auth_headers):
    pool = client.app.state.storage.pool
    instance_id = await _instance(pool, "search-old")

    response = await client.get(f"/api/instances/{instance_id}/logs", headers=auth_headers)

    assert response.status_code == 200
    assert response.json() == []
