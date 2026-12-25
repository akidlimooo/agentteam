"""1.2 P4：阻塞汇总 + 分页 + 下钻明细（真实 PostgreSQL）。

覆盖：
- 汇总页「仅阻塞会话」：被阻塞者与阻塞者都进入汇总，无等待事件的阻塞者不被丢弃；
- 汇总行返回可下钻的 sql_hash、first_ts/last_ts；参数化归并时 sql_hash 置空；
- 原始明细 sql_hash 精确筛选（含与阻塞开关、关键字组合）；
- 接口层参数透传、ISO 时间序列化与缓存键区分。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.services import analytics, partitions

BASE = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
START = BASE - timedelta(minutes=1)
END = BASE + timedelta(minutes=1)


async def _ensure_partitions(pool) -> None:
    """1.2：session_snapshots 已按天分区，直接插入历史时刻样本前先补建对应分区。"""
    await partitions.ensure_partitions_for_range(
        pool, "session_snapshots", BASE - timedelta(days=1), BASE + timedelta(days=1)
    )


async def _insert(
    pool,
    *,
    session_id: str,
    ts: datetime = BASE,
    sql_hash: int | None = 1,
    template_hash: int | None = None,
    sql_text: str | None = None,
    wait_event: str | None = "Lock",
    wait_ms: int | None = 100,
    blocking: str | None = None,
    database_name: str = "db1",
) -> None:
    async with pool.acquire() as conn:
        if sql_text is not None and sql_hash is not None:
            await conn.execute(
                "INSERT INTO sql_text (hash, text) VALUES ($1,$2) ON CONFLICT DO NOTHING",
                sql_hash,
                sql_text,
            )
        await conn.execute(
            "INSERT INTO session_snapshots (ts, instance_id, session_id, database_name, "
            "wait_event, wait_ms, sql_hash, sql_template_hash, blocking_session_id) "
            "VALUES ($1, 1, $2, $3, $4, $5, $6, $7, $8)",
            ts,
            session_id,
            database_name,
            wait_event,
            wait_ms,
            sql_hash,
            template_hash,
            blocking,
        )


async def _seed(pool) -> None:
    await _ensure_partitions(pool)
    # 阻塞者：没有等待事件，也必须出现在「仅阻塞会话」汇总里
    await _insert(pool, session_id="s1", sql_hash=11, sql_text="UPDATE t SET a = 1",
                  wait_event=None, wait_ms=0)
    # 被阻塞者：同一 SQL 指纹两个采样，其中一个没有等待事件
    await _insert(pool, session_id="s2", sql_hash=12, sql_text="SELECT * FROM orders",
                  wait_ms=5000, blocking="s1")
    await _insert(pool, session_id="s3", sql_hash=12, sql_text="SELECT * FROM orders",
                  wait_event=None, wait_ms=0, blocking="s1")
    # 与阻塞无关的普通等待
    await _insert(pool, session_id="s4", sql_hash=13, sql_text="SELECT * FROM pay",
                  wait_ms=800)
    # 阻塞者不存在：被阻塞行仍要出现
    await _insert(pool, session_id="s5", sql_hash=14, sql_text="SELECT * FROM risk",
                  wait_ms=1200, blocking="999")
    # 无 SQL 指纹（历史数据）：可汇总但无法按指纹下钻
    await _insert(pool, session_id="s6", sql_hash=None, wait_event=None, wait_ms=0,
                  blocking="s1")


async def test_summary_blocking_only_includes_blockers(pool):
    await _seed(pool)

    result = await analytics.session_summary_page(
        pool, 1, START, END, blocking_only=True, sort_by="wait_count", sort_order="desc"
    )
    by_hash = {item["sql_hash"]: item for item in result["items"]}
    assert result["total"] == 4
    assert set(by_hash) == {11, 12, 14, None}
    assert by_hash[11]["wait_count"] == 1  # 阻塞者（无等待事件）
    assert by_hash[12]["wait_count"] == 2
    assert by_hash[14]["wait_count"] == 1
    assert by_hash[None]["wait_count"] == 1


async def test_summary_without_blocking_only_skips_idle_blockers(pool):
    await _seed(pool)

    result = await analytics.session_summary_page(pool, 1, START, END)
    by_hash = {item["sql_hash"]: item for item in result["items"]}
    assert set(by_hash) == {12, 13, 14}
    assert by_hash[12]["wait_count"] == 1


async def test_summary_blocking_only_respects_filters(pool):
    await _seed(pool)

    result = await analytics.session_summary_page(
        pool,
        1,
        START,
        END,
        blocking_only=True,
        db_user=None,
    )
    assert result["total"] == 4

    filtered = await analytics.session_summary_page(
        pool, 1, START, END, blocking_only=True, sql_keyword="orders"
    )
    assert filtered["total"] == 1
    assert filtered["items"][0]["sql_hash"] == 12


async def test_summary_exposes_drill_fields(pool):
    await _seed(pool)
    later = BASE + timedelta(seconds=30)
    await _insert(pool, session_id="s7", ts=later, sql_hash=12,
                  sql_text="SELECT * FROM orders", wait_ms=700, blocking="s1")

    result = await analytics.session_summary_page(pool, 1, START, END, blocking_only=True)
    item = next(row for row in result["items"] if row["sql_hash"] == 12)
    assert item["first_ts"] == BASE
    assert item["last_ts"] == later
    assert item["wait_count"] == 3


async def test_summary_parameterized_disables_drill_hash(pool):
    await _ensure_partitions(pool)
    await _insert(pool, session_id="a", sql_hash=21, template_hash=200,
                  sql_text="SELECT * FROM t WHERE id = 1", blocking="z")
    await _insert(pool, session_id="b", sql_hash=22, template_hash=200,
                  sql_text="SELECT * FROM t WHERE id = 2", blocking="z")

    result = await analytics.session_summary_page(
        pool, 1, START, END, blocking_only=True, parameterize_sql=True
    )
    assert result["total"] == 1
    assert result["items"][0]["sql_hash"] is None


async def test_raw_sql_hash_narrows_group(pool):
    await _seed(pool)

    blocked = await analytics.session_raw_page(
        pool, 1, START, END, blocking_only=True, sql_hash=12
    )
    assert blocked["total"] == 2
    assert {item["session_id"] for item in blocked["items"]} == {"s2", "s3"}

    blocker = await analytics.session_raw_page(
        pool, 1, START, END, blocking_only=True, sql_hash=11
    )
    assert blocker["total"] == 1
    assert blocker["items"][0]["session_id"] == "s1"

    plain = await analytics.session_raw_page(pool, 1, START, END, sql_hash=13)
    assert plain["total"] == 1


async def test_raw_sql_hash_with_keyword_and_count_match(pool):
    await _seed(pool)

    result = await analytics.session_raw_page(
        pool, 1, START, END, blocking_only=True, sql_hash=12, sql_keyword="orders"
    )
    assert result["total"] == len(result["items"]) == 2

    miss = await analytics.session_raw_page(
        pool, 1, START, END, blocking_only=True, sql_hash=12, sql_keyword="pay"
    )
    assert miss == {"total": 0, "items": []}


async def test_drill_window_from_summary_returns_rows(pool):
    await _seed(pool)
    summary = await analytics.session_summary_page(pool, 1, START, END, blocking_only=True)
    item = next(row for row in summary["items"] if row["sql_hash"] == 12)

    drilled = await analytics.session_raw_page(
        pool,
        1,
        item["first_ts"] - timedelta(seconds=1),
        item["last_ts"] + timedelta(seconds=1),
        blocking_only=True,
        sql_hash=item["sql_hash"],
    )
    assert drilled["total"] == 2


async def test_summary_endpoint_blocking_only(client, auth_headers):
    from app.collectors.base import CollectionResult, SessionSnapshot

    created = await client.post(
        "/api/instances",
        json={
            "name": "p4-summary",
            "db_type": "postgresql",
            "host": "127.0.0.1",
            "port": 55432,
            "database_name": "dbops_test",
            "username": "postgres",
            "password": "postgres",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    instance_id = int(created.json()["id"])

    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        BASE,
        CollectionResult(
            sessions=[
                SessionSnapshot(session_id="1", sql_text="UPDATE t SET a = 1", wait_event=None),
                SessionSnapshot(
                    session_id="2", sql_text="SELECT * FROM orders", wait_event="Lock",
                    wait_ms=5000, blocking_session_id="1",
                ),
                SessionSnapshot(session_id="3", sql_text="SELECT * FROM pay", wait_event="Lock",
                                wait_ms=800),
            ]
        ),
    )
    await storage.flush()

    window = {"start": START.isoformat(), "end": END.isoformat(), "refresh": "true"}
    blocking = await client.get(
        f"/api/instances/{instance_id}/session-summary",
        headers=auth_headers,
        params={**window, "blocking_only": "true"},
    )
    assert blocking.status_code == 200, blocking.text
    body = blocking.json()
    assert body["total"] == 2
    hashes = {item["sql_hash"] for item in body["items"]}
    assert len(hashes) == 2
    assert all(item["first_ts"].endswith("Z") or "+00:00" in item["first_ts"] for item in body["items"])

    plain = await client.get(
        f"/api/instances/{instance_id}/session-summary",
        headers=auth_headers,
        params={**window, "refresh": "true"},
    )
    assert plain.status_code == 200
    assert plain.json()["total"] == 2  # 普通汇总里阻塞者被隐藏，只剩两条有等待事件的 SQL

    raw = await client.get(
        f"/api/instances/{instance_id}/session-raw",
        headers=auth_headers,
        params={
            **window,
            "blocking_only": "true",
            "sql_hash": str(next(h for h in hashes if h is not None)),
        },
    )
    assert raw.status_code == 200, raw.text
    assert raw.json()["total"] == 1


async def test_four_ranges_blocking_queries_return_200(client, auth_headers):
    """PRD A1/A4：今天 / 昨天 / 前天 / 近七天 四个范围均返回 200 且只含窗口内数据。"""
    from app.collectors.base import CollectionResult, SessionSnapshot

    created = await client.post(
        "/api/instances",
        json={
            "name": "p4-four-ranges",
            "db_type": "postgresql",
            "host": "127.0.0.1",
            "port": 55432,
            "database_name": "dbops_test",
            "username": "postgres",
            "password": "postgres",
        },
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    instance_id = int(created.json()["id"])

    now = datetime.now(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    windows = {
        "today": (today, now),
        "yesterday": (today - timedelta(days=1), today),
        "beforeYesterday": (today - timedelta(days=2), today - timedelta(days=1)),
        "7d": (today - timedelta(days=6), now),
    }
    seeds = {
        "today": today + timedelta(minutes=1),
        "yesterday": today - timedelta(days=1) + timedelta(minutes=1),
        "beforeYesterday": today - timedelta(days=2) + timedelta(minutes=1),
        "7d": today - timedelta(days=4),
        "outside": today - timedelta(days=8),
    }

    storage = client.app.state.storage  # type: ignore[attr-defined]
    for key, ts in seeds.items():
        storage.enqueue(
            instance_id,
            ts,
            CollectionResult(
                sessions=[
                    SessionSnapshot(
                        session_id="1", sql_text=f"UPDATE t SET a = 1 -- {key}", wait_event=None
                    ),
                    SessionSnapshot(
                        session_id="2",
                        sql_text=f"SELECT * FROM orders -- {key}",
                        wait_event="Lock",
                        wait_ms=5000,
                        blocking_session_id="1",
                    ),
                ]
            ),
        )
    await storage.flush()

    for key, (start, end) in windows.items():
        window = {"start": start.isoformat(), "end": end.isoformat(), "refresh": "true"}
        summary = await client.get(
            f"/api/instances/{instance_id}/session-summary",
            headers=auth_headers,
            params={**window, "blocking_only": "true"},
        )
        assert summary.status_code == 200, (key, summary.text)
        expected_groups = 2 if key != "7d" else 8  # 近七天覆盖 4 个采集时刻 × 2 个 SQL 指纹
        assert summary.json()["total"] == expected_groups, (key, summary.json())

        raw = await client.get(
            f"/api/instances/{instance_id}/session-raw",
            headers=auth_headers,
            params={**window, "blocking_only": "true"},
        )
        assert raw.status_code == 200, (key, raw.text)
        expected_rows = 2 if key != "7d" else 8
        assert raw.json()["total"] == expected_rows, (key, raw.json())
