"""v2.0 会话汇总七维筛选测试（真实 PostgreSQL）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.collectors.base import CollectionResult, SessionSnapshot, stable_sql_hash
from app.services import analytics

BASE = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)


async def _insert(
    pool,
    *,
    session_id: str,
    ts: datetime = BASE,
    sql_text: str | None = None,
    sql_hash: int | None = None,
    template_hash: int | None = None,
    db_user: str = "alice",
    client_addr: str = "10.0.0.1",
    database_name: str = "db1",
    status: str = "active",
    wait_event: str | None = "Lock",
    wait_class: str | None = "LOCK",
    wait_ms: int = 100,
) -> None:
    if sql_text is not None:
        sql_hash = stable_sql_hash(sql_text)
        if template_hash is None:
            template_hash = sql_hash
        async with pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO sql_text (hash, text) VALUES ($1,$2) ON CONFLICT DO NOTHING",
                sql_hash,
                sql_text,
            )
            if template_hash == sql_hash:
                await conn.execute(
                    "INSERT INTO sql_templates (hash, text) VALUES ($1,$2) ON CONFLICT DO NOTHING",
                    sql_hash,
                    sql_text,
                )
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO session_snapshots (ts, instance_id, session_id, db_user, client_addr, "
            "database_name, status, wait_event, wait_class, wait_ms, sql_hash, sql_template_hash) "
            "VALUES ($1,1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
            ts,
            session_id,
            db_user,
            client_addr,
            database_name,
            status,
            wait_event,
            wait_class,
            wait_ms,
            sql_hash,
            template_hash,
        )


async def _summary(pool, **filters):
    return await analytics.session_summary_page(
        pool,
        1,
        BASE - timedelta(minutes=1),
        BASE + timedelta(minutes=1),
        **filters,
    )


async def _insert_template(pool, template_hash: int, text: str) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO sql_templates (hash, text) VALUES ($1,$2) ON CONFLICT DO NOTHING",
            template_hash,
            text,
        )


async def test_filter_by_user_before_aggregation(pool):
    await _insert(pool, session_id="1", sql_hash=101, template_hash=101, db_user="alice", wait_ms=100)
    await _insert(pool, session_id="2", sql_hash=101, template_hash=101, db_user="bob", wait_ms=300)

    unfiltered = await _summary(pool)
    assert unfiltered["total"] == 1
    assert unfiltered["items"][0]["wait_count"] == 2
    assert unfiltered["items"][0]["avg_wait_ms"] == 200

    filtered = await _summary(pool, db_user="ALI")
    assert filtered["total"] == 1
    item = filtered["items"][0]
    assert item["wait_count"] == 1
    assert item["avg_wait_ms"] == 100


async def test_filter_client_addr_database_and_status(pool):
    await _insert(pool, session_id="1", sql_hash=201, template_hash=201, client_addr="10.1.1.1",
                  database_name="sales", status="active")
    await _insert(pool, session_id="2", sql_hash=202, template_hash=202, client_addr="10.2.2.2",
                  database_name="report", status="idle")

    assert (await _summary(pool, client_addr="10.2."))["total"] == 1
    assert (await _summary(pool, client_addr="10.2."))["items"][0]["database_name"] == "report"
    assert (await _summary(pool, database_name="SALES"))["total"] == 1
    assert (await _summary(pool, status="idle"))["total"] == 1


async def test_filter_wait_event_exact_and_wait_class(pool):
    await _insert(pool, session_id="1", sql_hash=301, template_hash=301, wait_event="Lock",
                  wait_class="LOCK")
    await _insert(pool, session_id="2", sql_hash=302, template_hash=302, wait_event="Lock:temp",
                  wait_class="LOCK")
    await _insert(pool, session_id="3", sql_hash=303, template_hash=303, wait_event="ClientRead",
                  wait_class="NETWORK")

    assert (await _summary(pool, wait_event="Lock"))["total"] == 1
    assert (await _summary(pool, wait_class="LOCK"))["total"] == 2
    assert (await _summary(pool, wait_class="NETWORK"))["total"] == 1


async def test_filter_sql_keyword_matches_template_not_original(pool):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO sql_text (hash, text) VALUES (401, $1)",
            "SELECT * FROM t WHERE id = 1",
        )
        await conn.execute(
            "INSERT INTO sql_templates (hash, text) VALUES (402, $1)",
            "SELECT * FROM t WHERE id = ?",
        )
    await _insert(pool, session_id="1", sql_hash=401, template_hash=402)

    by_template = await _summary(pool, sql_keyword="id = ?", parameterize_sql=True)
    assert by_template["total"] == 1
    # 开启参数化时匹配模板，不匹配原始常量值
    assert (
        await _summary(pool, sql_keyword="= 1", parameterize_sql=True)
    )["total"] == 0
    # 默认关闭参数化时匹配原始 SQL 文本
    assert (await _summary(pool, sql_keyword="= 1"))["total"] == 1


async def test_filter_sql_keyword_falls_back_to_sql_text_for_old_rows(pool):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO sql_text (hash, text) VALUES (501, $1)",
            "SELECT * FROM legacy WHERE id = 9",
        )
    await _insert(pool, session_id="1", sql_hash=501, template_hash=None)

    result = await _summary(pool, sql_keyword="id = 9")
    assert result["total"] == 1


async def test_blank_filters_ignored(pool):
    await _insert(pool, session_id="1", sql_hash=601, template_hash=601,
                  db_user="alice", wait_event="Lock")

    baseline = await _summary(pool)
    blank = await _summary(
        pool,
        db_user="  ",
        client_addr="",
        database_name="",
        status="",
        wait_event="",
        wait_class="",
        sql_keyword="   ",
    )
    assert blank["total"] == baseline["total"]
    assert blank["items"] == baseline["items"]


async def test_multiple_filters_are_and_conditions(pool):
    await _insert(pool, session_id="1", sql_text="SELECT * FROM t WHERE id = ?",
                  db_user="alice", wait_event="Lock", wait_ms=50)
    await _insert(pool, session_id="2", sql_hash=702, template_hash=702, db_user="alice",
                  wait_event="ClientRead", wait_ms=60)
    await _insert(pool, session_id="3", sql_hash=703, template_hash=703, db_user="bob",
                  wait_event="Lock", wait_ms=70)

    result = await _summary(pool, db_user="alice", wait_event="Lock")
    assert result["total"] == 1
    assert result["items"][0]["wait_count"] == 1
    assert result["items"][0]["sql_text"] == "SELECT * FROM t WHERE id = ?"


async def test_filter_endpoint_passes_params_and_validates_length(client, auth_headers):
    created = await client.post(
        "/api/instances",
        json={
            "name": "pg-summary-filter",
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
    instance_id = created.json()["id"]

    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        BASE,
        CollectionResult(
            sessions=[
                SessionSnapshot(
                    session_id="1",
                    db_user="alice",
                    client_addr="10.0.0.1",
                    database_name="db1",
                    status="active",
                    wait_event="Lock",
                    wait_class="LOCK",
                    wait_ms=100,
                    sql_text="SELECT * FROM t WHERE id = 1",
                )
            ]
        ),
    )
    await storage.flush()

    window = {
        "start": (BASE - timedelta(minutes=1)).isoformat(),
        "end": (BASE + timedelta(minutes=1)).isoformat(),
    }
    response = await client.get(
        f"/api/instances/{instance_id}/session-summary",
        headers=auth_headers,
        params={
            **window,
            "db_user": "ali",
            "client_addr": "10.0.",
            "database_name": "db1",
            "status": "active",
            "wait_event": "Lock",
            "wait_class": "LOCK",
            "sql_keyword": "t WHERE",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1

    too_long = await client.get(
        f"/api/instances/{instance_id}/session-summary",
        headers=auth_headers,
        params={**window, "db_user": "x" * 201},
    )
    assert too_long.status_code == 422


async def test_active_only_filters_by_db_type_status(pool):
    await _insert(pool, session_id="1", sql_hash=301, template_hash=301,
                  status="active", wait_ms=10)
    await _insert(pool, session_id="2", sql_hash=301, template_hash=301,
                  status="idle", wait_ms=30)

    unfiltered = await _summary(pool)
    assert unfiltered["total"] == 1
    assert unfiltered["items"][0]["wait_count"] == 2

    filtered = await _summary(pool, active_only=True, db_type="postgresql")
    assert filtered["total"] == 1
    item = filtered["items"][0]
    assert item["wait_count"] == 1
    assert item["avg_wait_ms"] == 10


async def test_summary_endpoint_accepts_active_only(client, auth_headers):
    created = await client.post(
        "/api/instances",
        json={
            "name": "pg-summary-active",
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
    instance_id = created.json()["id"]

    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        BASE,
        CollectionResult(
            sessions=[
                SessionSnapshot(session_id="1", db_user="a", status="active",
                                wait_event="Lock", wait_class="LOCK", wait_ms=100,
                                sql_text="SELECT * FROM t WHERE id = 1"),
                SessionSnapshot(session_id="2", db_user="a", status="idle",
                                wait_event="Lock", wait_class="LOCK", wait_ms=300,
                                sql_text="SELECT * FROM t WHERE id = 1"),
            ]
        ),
    )
    await storage.flush()

    response = await client.get(
        f"/api/instances/{instance_id}/session-summary",
        headers=auth_headers,
        params={
            "start": (BASE - timedelta(minutes=1)).isoformat(),
            "end": (BASE + timedelta(minutes=1)).isoformat(),
            "active_only": "true",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["wait_count"] == 1


async def test_summary_returns_most_frequent_wait_event(pool):
    """v2.2：分组返回出现次数最多的等待事件。"""
    for index in range(3):
        await _insert(
            pool,
            session_id=f"a{index}",
            sql_hash=401,
            template_hash=401,
            wait_event="enq: TX - row lock contention",
            wait_class="LOCK",
        )
    await _insert(
        pool,
        session_id="b1",
        sql_hash=401,
        template_hash=401,
        wait_event="db file sequential read",
        wait_class="IO",
    )

    result = await _summary(pool)
    assert result["total"] == 1
    item = result["items"][0]
    assert item["wait_count"] == 4
    assert item["wait_event"] == "enq: TX - row lock contention"


async def test_summary_wait_event_uses_filtered_rows(pool):
    """先筛选再取众数：筛选后组内事件分布变化，结果应随筛选变化。"""
    await _insert(
        pool,
        session_id="a1",
        sql_hash=402,
        template_hash=402,
        db_user="alice",
        wait_event="Lock",
    )
    await _insert(
        pool,
        session_id="a2",
        sql_hash=402,
        template_hash=402,
        db_user="alice",
        wait_event="Lock",
    )
    await _insert(
        pool,
        session_id="b1",
        sql_hash=402,
        template_hash=402,
        db_user="bob",
        wait_event="IO",
    )
    await _insert(
        pool,
        session_id="b2",
        sql_hash=402,
        template_hash=402,
        db_user="bob",
        wait_event="IO",
    )
    await _insert(
        pool,
        session_id="b3",
        sql_hash=402,
        template_hash=402,
        db_user="bob",
        wait_event="IO",
    )

    alice = await _summary(pool, db_user="alice")
    assert alice["total"] == 1
    assert alice["items"][0]["wait_count"] == 2
    assert alice["items"][0]["wait_event"] == "Lock"

    bob = await _summary(pool, db_user="bob")
    assert bob["total"] == 1
    assert bob["items"][0]["wait_count"] == 3
    assert bob["items"][0]["wait_event"] == "IO"


async def test_summary_endpoint_includes_wait_event(client, auth_headers):
    created = await client.post(
        "/api/instances",
        json={
            "name": "pg-summary-wait-event",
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
    instance_id = created.json()["id"]

    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        BASE,
        CollectionResult(
            sessions=[
                SessionSnapshot(session_id="1", db_user="a", status="active",
                                wait_event="Lock", wait_class="LOCK", wait_ms=10,
                                sql_text="SELECT * FROM t WHERE id = 1"),
                SessionSnapshot(session_id="2", db_user="a", status="active",
                                wait_event="Lock", wait_class="LOCK", wait_ms=20,
                                sql_text="SELECT * FROM t WHERE id = 1"),
                SessionSnapshot(session_id="3", db_user="a", status="active",
                                wait_event="IO", wait_class="IO", wait_ms=30,
                                sql_text="SELECT * FROM t WHERE id = 1"),
            ]
        ),
    )
    await storage.flush()

    response = await client.get(
        f"/api/instances/{instance_id}/session-summary",
        headers=auth_headers,
        params={
            "start": (BASE - timedelta(minutes=1)).isoformat(),
            "end": (BASE + timedelta(minutes=1)).isoformat(),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["wait_event"] == "Lock"


async def test_summary_and_raw_filter_monitor_and_idle_sessions(client, auth_headers):
    """v2.3：汇总与原始普通查询固定过滤监控账号与非阻塞空 SQL 会话。"""
    created = await client.post(
        "/api/instances",
        json={
            "name": "pg-summary-fixed-filter",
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
    instance_id = created.json()["id"]

    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        BASE,
        CollectionResult(
            sessions=[
                SessionSnapshot(session_id="1", db_user="a", status="active",
                                wait_event="Lock", wait_class="LOCK",
                                sql_text="SELECT * FROM t WHERE id = 1"),
                # 空 SQL 空闲会话：普通查询不展示
                SessionSnapshot(session_id="2", db_user="a", status="idle",
                                wait_event="Lock", wait_class="LOCK"),
                # 监控账号会话：普通查询不展示
                SessionSnapshot(session_id="3", db_user="postgres", status="active",
                                wait_event="Lock", wait_class="LOCK", sql_text="select 1"),
                # 空 SQL 但被阻塞：阻塞相关，保留
                SessionSnapshot(session_id="4", db_user="a", status="active",
                                wait_event="Lock", wait_class="LOCK",
                                blocking_session_id="1"),
            ]
        ),
    )
    await storage.flush()

    window = {
        "start": (BASE - timedelta(minutes=1)).isoformat(),
        "end": (BASE + timedelta(minutes=1)).isoformat(),
    }

    summary = await client.get(
        f"/api/instances/{instance_id}/session-summary",
        headers=auth_headers,
        params=window,
    )
    assert summary.status_code == 200, summary.text
    # 有 SQL 的会话 1 一组 + 空 SQL 阻塞会话 4 一组
    assert summary.json()["total"] == 2

    raw = await client.get(
        f"/api/instances/{instance_id}/session-raw",
        headers=auth_headers,
        params=window,
    )
    assert raw.status_code == 200, raw.text
    assert raw.json()["total"] == 2
    session_ids = {item["session_id"] for item in raw.json()["items"]}
    assert session_ids == {"1", "4"}


TEMPLATE_HASH = 9001
TEMPLATE_TEXT = "SELECT * FROM t WHERE id = ?"


async def _seed_template_pair(pool) -> None:
    """两条原样 SQL 不同、但属于同一参数化模板的等待采样。"""
    await _insert(
        pool,
        session_id="1",
        sql_text="SELECT * FROM t WHERE id = 1",
        template_hash=TEMPLATE_HASH,
    )
    await _insert(
        pool,
        session_id="2",
        sql_text="SELECT * FROM t WHERE id = 2",
        template_hash=TEMPLATE_HASH,
    )
    await _insert_template(pool, TEMPLATE_HASH, TEMPLATE_TEXT)


async def test_parameterize_off_groups_by_exact_sql(pool):
    """v2.4：默认按快照原样 SQL 文本分组，不做模板归并。"""
    await _seed_template_pair(pool)

    off = await _summary(pool)
    assert off["total"] == 2
    assert {item["sql_text"] for item in off["items"]} == {
        "SELECT * FROM t WHERE id = 1",
        "SELECT * FROM t WHERE id = 2",
    }
    assert all(item["wait_count"] == 1 for item in off["items"])


async def test_parameterize_on_merges_same_template(pool):
    """开启参数化后，同模板不同字面量的 SQL 合并为一组。"""
    await _seed_template_pair(pool)

    on = await _summary(pool, parameterize_sql=True)
    assert on["total"] == 1
    assert on["items"][0]["wait_count"] == 2
    assert on["items"][0]["sql_text"] == TEMPLATE_TEXT


async def test_parameterize_toggle_changes_keyword_matching(pool):
    """关键词随口径匹配：关闭匹配原样文本，开启匹配参数化模板。"""
    await _seed_template_pair(pool)

    exact_hit = await _summary(pool, sql_keyword="id = 1")
    assert exact_hit["total"] == 1
    assert exact_hit["items"][0]["sql_text"] == "SELECT * FROM t WHERE id = 1"

    # 原样文本中不存在 "id = ?"，关闭参数化时不应命中
    assert (await _summary(pool, sql_keyword="id = ?"))["total"] == 0

    template_hit = await _summary(pool, sql_keyword="id = ?", parameterize_sql=True)
    assert template_hit["total"] == 1
    assert template_hit["items"][0]["sql_text"] == TEMPLATE_TEXT


async def test_summary_endpoint_parameterize_sql_toggle(client, auth_headers):
    """接口默认关闭参数化，显式开启后归并同模板 SQL。"""
    created = await client.post(
        "/api/instances",
        json={
            "name": "pg-summary-parameterize",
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
    instance_id = created.json()["id"]

    storage = client.app.state.storage  # type: ignore[attr-defined]
    storage.enqueue(
        instance_id,
        BASE,
        CollectionResult(
            sessions=[
                SessionSnapshot(session_id="1", db_user="a", status="active",
                                wait_event="Lock", wait_class="LOCK",
                                sql_text="SELECT * FROM t WHERE id = 1"),
                SessionSnapshot(session_id="2", db_user="a", status="active",
                                wait_event="Lock", wait_class="LOCK",
                                sql_text="SELECT * FROM t WHERE id = 2"),
            ]
        ),
    )
    await storage.flush()

    url = f"/api/instances/{instance_id}/session-summary"
    window = {
        "start": (BASE - timedelta(minutes=1)).isoformat(),
        "end": (BASE + timedelta(minutes=1)).isoformat(),
    }

    default = await client.get(url, headers=auth_headers, params=window)
    assert default.status_code == 200, default.text
    assert default.json()["total"] == 2
    assert {item["sql_text"] for item in default.json()["items"]} == {
        "SELECT * FROM t WHERE id = 1",
        "SELECT * FROM t WHERE id = 2",
    }

    merged = await client.get(
        url, headers=auth_headers, params={**window, "parameterize_sql": "true"}
    )
    assert merged.status_code == 200, merged.text
    assert merged.json()["total"] == 1
    assert merged.json()["items"][0]["sql_text"] == "SELECT * FROM t WHERE id = ?"
    assert merged.json()["items"][0]["wait_count"] == 2
