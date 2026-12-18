"""1.2 P1：会话原始明细「仅阻塞会话」等价性测试（真实 PostgreSQL）。

参考实现直接沿用 1.1 的 SQL 形态：行比较 `(ts, session_id) IN (子查询)`，
并保留 `_hide_empty_idle_sessions` 内联的阻塞过滤（历史上被应用两次）。
改写后（阻塞键先行）必须与参考实现在 total、分页顺序、明细集合上完全一致，
覆盖七维筛选、活跃筛选、SQL 关键字、缺失阻塞者、监控账号等边界。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.collectors.base import stable_sql_hash
from app.services import analytics

BASE = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
START = BASE - timedelta(minutes=1)
END = BASE + timedelta(minutes=1)

# 1.1 既有实现的阻塞过滤（行比较 + 非相关子查询），作为等价性参考
LEGACY_BLOCKING_FILTER = """
          (
            s.blocking_session_id IS NOT NULL
            OR (s.ts, s.session_id) IN (
                SELECT bx.ts, bx.blocking_session_id
                FROM session_snapshots bx
                WHERE bx.instance_id = $1
                  AND bx.ts >= $2 AND bx.ts <= $3
                  AND bx.blocking_session_id IS NOT NULL
            )
          )
"""


async def _insert(
    pool,
    *,
    session_id: str,
    ts: datetime = BASE,
    instance_id: int = 1,
    sql_text: str | None = "SELECT 1",
    db_user: str = "alice",
    client_addr: str = "10.0.0.1",
    database_name: str = "db1",
    status: str = "active",
    wait_event: str | None = "Lock",
    wait_class: str | None = "LOCK",
    wait_ms: int = 100,
    blocking: str | None = None,
) -> None:
    sql_hash = None
    async with pool.acquire() as conn:
        if sql_text is not None:
            sql_hash = stable_sql_hash(sql_text)
            await conn.execute(
                "INSERT INTO sql_text (hash, text) VALUES ($1,$2) ON CONFLICT DO NOTHING",
                sql_hash,
                sql_text,
            )
        await conn.execute(
            "INSERT INTO session_snapshots (ts, instance_id, session_id, db_user, client_addr, "
            "database_name, status, wait_event, wait_class, wait_ms, blocking_session_id, sql_hash) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)",
            ts,
            instance_id,
            session_id,
            db_user,
            client_addr,
            database_name,
            status,
            wait_event,
            wait_class,
            wait_ms,
            blocking,
            sql_hash,
        )


async def _legacy_reference(
    pool,
    *,
    filters: dict[str, object] | None = None,
    active_only: bool = False,
    db_type: str | None = None,
    page: int = 1,
    page_size: int = 100,
    sort_by: str = "ts",
    sort_order: str = "desc",
) -> dict[str, object]:
    """按 1.1 的 SQL 形态计算结果，作为改写后的对照。"""
    filters = filters or {}
    clauses, params, next_index = analytics._session_filter_clauses("s", 4, filters)
    where = [
        "s.instance_id = $1",
        "s.ts >= $2",
        "s.ts <= $3",
        *clauses,
        analytics._exclude_monitor_user("s"),
        analytics._hide_empty_idle_sessions("s"),
        f"1 = 1 AND {LEGACY_BLOCKING_FILTER}",
    ]
    if active_only:
        where.append(analytics.active_status_clause("s", db_type))
    where_sql = " AND ".join(where)

    keyword = str(filters.get("sql_keyword") or "").strip()
    join = " LEFT JOIN sql_text sk ON sk.hash = s.sql_hash" if keyword else ""
    keyword_param = None
    count_where = where_sql
    if keyword:
        count_where += f" AND sk.text ILIKE ${next_index} ESCAPE '\\'"
        keyword_param = f"%{analytics._escape_like(keyword)}%"

    count_params = [1, START, END, *params]
    if keyword_param is not None:
        count_params.append(keyword_param)

    async with pool.acquire() as conn:
        total = int(
            await conn.fetchval(
                f"SELECT count(*) FROM session_snapshots s{join} WHERE {count_where}",
                *count_params,
            )
            or 0
        )
        sort_column = {"wait_ms": "s.wait_ms", "ts": "s.ts"}.get(sort_by, "s.ts")
        direction = "ASC" if str(sort_order).lower() == "asc" else "DESC"
        rows = await conn.fetch(
            f"""
            SELECT s.ts, s.session_id
            FROM session_snapshots s{join}
            WHERE {count_where}
            ORDER BY {sort_column} {direction}, s.ts DESC, s.session_id
            LIMIT ${next_index + (1 if keyword_param is not None else 0)}
            OFFSET ${next_index + (1 if keyword_param is not None else 0) + 1}
            """,
            *count_params,
            page_size,
            max(page - 1, 0) * page_size,
        )
    return {"total": total, "keys": [(row["ts"], row["session_id"]) for row in rows]}


async def _assert_equivalent(pool, **kwargs) -> None:
    filters = kwargs.pop("filters", {})
    expected = await _legacy_reference(pool, filters=filters, **kwargs)
    actual = await analytics.session_raw_page(
        pool,
        1,
        START,
        END,
        blocking_only=True,
        db_user=filters.get("db_user"),  # type: ignore[arg-type]
        client_addr=filters.get("client_addr"),  # type: ignore[arg-type]
        database_name=filters.get("database_name"),  # type: ignore[arg-type]
        status=filters.get("status"),  # type: ignore[arg-type]
        wait_event=filters.get("wait_event"),  # type: ignore[arg-type]
        wait_class=filters.get("wait_class"),  # type: ignore[arg-type]
        sql_keyword=filters.get("sql_keyword"),  # type: ignore[arg-type]
        active_only=bool(kwargs.get("active_only", False)),
        db_type=kwargs.get("db_type"),
        page=kwargs.get("page", 1),
        page_size=kwargs.get("page_size", 100),
        sort_by=kwargs.get("sort_by", "ts"),
        sort_order=kwargs.get("sort_order", "desc"),
    )
    assert actual["total"] == expected["total"]
    assert [(item["ts"], item["session_id"]) for item in actual["items"]] == expected["keys"]


async def _seed_mixed(pool) -> None:
    """覆盖被阻塞者/阻塞者/空 SQL/缺失阻塞者/监控账号/跨库/跨实例/窗口外。"""
    await _insert(pool, session_id="1", sql_text="UPDATE t SET a = 1", wait_event=None, wait_ms=0)
    await _insert(pool, session_id="2", blocking="1", wait_ms=5000, wait_class="LOCK")
    await _insert(pool, session_id="3", blocking="1", sql_text="SELECT * FROM orders WHERE id = 3")
    await _insert(pool, session_id="4", sql_text=None, blocking="1")  # 空 SQL 被阻塞
    await _insert(pool, session_id="5", sql_text=None, wait_event=None)  # 空 SQL 非阻塞：隐藏
    await _insert(pool, session_id="6", blocking="999")  # 缺失阻塞者
    await _insert(pool, session_id="7", blocking="1", database_name="db2", status="idle")
    await _insert(pool, session_id="8", sql_text="SELECT * FROM orders WHERE id = 8",
                  client_addr="10.0.0.9", wait_event="ClientRead", wait_class="NETWORK")
    # 监控账号会话（实例 1 的采集账号为 monitor）：应被固定过滤
    await _insert(pool, session_id="9", db_user="monitor", blocking="1")
    # 第二个采集时刻：同一会话再次阻塞，验证多快照下 total/分页
    await _insert(pool, session_id="2", ts=BASE + timedelta(seconds=10), wait_ms=900)
    # 窗口外数据：不参与统计
    await _insert(pool, session_id="20", ts=BASE + timedelta(hours=1), blocking="1")
    # 其它实例的数据：不参与统计
    await _insert(pool, session_id="2", instance_id=2, blocking="1")

    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO instances (id, name, db_type, host, port, database_name, username, "
            "password_enc) VALUES (1, 'eq-1', 'postgresql', '127.0.0.1', 5432, 'db1', "
            "'monitor', 'x') ON CONFLICT (id) DO NOTHING"
        )


@pytest.mark.parametrize(
    "filters",
    [
        {},
        {"db_user": "ali"},
        {"database_name": "db2"},
        {"wait_event": "Lock"},
        {"wait_class": "NETWORK"},
        {"status": "idle"},
        {"client_addr": "10.0.0.9"},
        {"sql_keyword": "orders"},
        {"db_user": "alice", "database_name": "db1", "wait_event": "Lock"},
    ],
)
async def test_blocking_only_matches_legacy_reference(pool, filters):
    await _seed_mixed(pool)
    await _assert_equivalent(pool, filters=filters)


@pytest.mark.parametrize("sort_by,sort_order", [("ts", "asc"), ("ts", "desc"), ("wait_ms", "desc")])
@pytest.mark.parametrize("page,page_size", [(1, 3), (2, 3), (3, 3)])
async def test_blocking_only_pagination_and_sort_match_reference(pool, sort_by, sort_order, page, page_size):
    await _seed_mixed(pool)
    await _assert_equivalent(
        pool, sort_by=sort_by, sort_order=sort_order, page=page, page_size=page_size
    )


@pytest.mark.parametrize(
    "db_type,active_status",
    [("postgresql", "active"), ("sqlserver", "running"), ("oracle", "ACTIVE")],
)
async def test_blocking_only_active_only_matches_reference(pool, db_type, active_status):
    await _insert(pool, session_id="1", sql_text="UPDATE 1", wait_event=None, status=active_status)
    await _insert(pool, session_id="2", blocking="1", status=active_status)
    await _insert(pool, session_id="3", blocking="1", status="idle")
    await _assert_equivalent(pool, active_only=True, db_type=db_type)


async def test_blocking_only_includes_blocker_without_wait_event(pool):
    await _insert(pool, session_id="1", wait_event=None, wait_ms=None, sql_text="UPDATE t SET a=1")
    await _insert(pool, session_id="2", blocking="1")

    result = await analytics.session_raw_page(pool, 1, START, END, blocking_only=True)
    assert result["total"] == 2
    assert {item["session_id"] for item in result["items"]} == {"1", "2"}


async def test_blocking_only_ignores_missing_blocker_key(pool):
    """阻塞者不存在时只返回被阻塞行，与 1.1 行比较语义一致。"""
    await _insert(pool, session_id="2", blocking="999")

    result = await analytics.session_raw_page(pool, 1, START, END, blocking_only=True)
    assert result["total"] == 1
    assert result["items"][0]["session_id"] == "2"
    await _assert_equivalent(pool)


async def test_blocking_only_empty_window(pool):
    result = await analytics.session_raw_page(pool, 1, START, END, blocking_only=True)
    assert result == {"total": 0, "items": []}
