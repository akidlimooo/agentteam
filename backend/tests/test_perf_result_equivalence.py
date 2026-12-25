"""v2.5：优化前后结果一致性回归（逐点/逐行）。

对照实现使用优化前的 SQL 文本内联在本文件中（不依赖 git 历史），
在相同造数快照上分别执行，要求结果完全一致。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services import analytics, partitions, query_cache

BASE = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
METRICS = ["qps", "sessions_active", "blocking_sessions"]

LEGACY_RAW_SERIES = """
        WITH timestamps AS (
            SELECT DISTINCT ts FROM metrics
            WHERE instance_id = $1 AND metric_name = ANY($2::text[])
              AND ts >= $3 AND ts <= $4
        ),
        counted AS (SELECT count(*) AS total FROM timestamps),
        targets AS (
            SELECT DISTINCT
                   round(i * (counted.total - 1)::numeric / GREATEST($5 - 1, 1))::bigint AS idx
            FROM counted CROSS JOIN generate_series(0, $5 - 1) AS i
        ),
        ranked AS (
            SELECT ts, row_number() OVER (ORDER BY ts) - 1 AS rn FROM timestamps
        ),
        picked AS (
            SELECT ranked.ts FROM ranked JOIN targets ON targets.idx = ranked.rn
        )
        SELECT m.ts, m.metric_name, m.value
        FROM metrics m
        JOIN picked p ON p.ts = m.ts
        WHERE m.instance_id = $1 AND m.metric_name = ANY($2::text[])
          AND m.ts >= $3 AND m.ts <= $4
        ORDER BY m.ts
"""

LEGACY_GROUPED = """
        SELECT s.sql_hash AS template_key, s.database_name,
               count(*) AS wait_count,
               mode() WITHIN GROUP (ORDER BY s.wait_event) AS wait_event,
               avg(s.wait_ms)::float8 AS avg_wait_ms,
               max(s.wait_ms) AS max_wait_ms,
               min(s.wait_ms) AS min_wait_ms,
               avg(s.cpu_delta_ms)::float8 AS avg_cpu_ms,
               max(s.cpu_delta_ms) AS max_cpu_ms,
               min(s.cpu_delta_ms) AS min_cpu_ms,
               avg(s.logical_reads_delta)::float8 AS avg_logical_reads,
               max(s.logical_reads_delta) AS max_logical_reads,
               min(s.logical_reads_delta) AS min_logical_reads,
               avg(s.physical_reads_delta)::float8 AS avg_physical_reads,
               max(s.physical_reads_delta) AS max_physical_reads,
               min(s.physical_reads_delta) AS min_physical_reads,
               avg(s.physical_writes_delta)::float8 AS avg_physical_writes,
               max(s.physical_writes_delta) AS max_physical_writes,
               min(s.physical_writes_delta) AS min_physical_writes,
               -- 1.2：与线上实现同步新增下钻字段（min/max 采样时刻）
               min(s.ts) AS first_ts,
               max(s.ts) AS last_ts
        FROM session_snapshots s
        WHERE s.instance_id = $1 AND s.ts >= $2 AND s.ts <= $3
          AND s.wait_event IS NOT NULL AND s.wait_event <> ''
          AND (s.db_user IS NULL OR lower(s.db_user) <> COALESCE(lower((
              SELECT username FROM instances WHERE id = $1)), ''))
          AND (s.sql_hash IS NOT NULL OR 1 = 1 AND (
                s.blocking_session_id IS NOT NULL
                OR (s.ts, s.session_id) IN (
                    SELECT bx.ts, bx.blocking_session_id
                    FROM session_snapshots bx
                    WHERE bx.instance_id = $1 AND bx.ts >= $2 AND bx.ts <= $3
                      AND bx.blocking_session_id IS NOT NULL
                )
              ))
        GROUP BY 1, 2
"""


async def _seed(pool) -> int:
    # 1.2：session_snapshots 按天分区，固定历史时刻造数前先补建对应分区
    await partitions.ensure_partitions_for_range(
        pool, "session_snapshots", BASE - timedelta(days=1), BASE + timedelta(days=1)
    )
    await pool.execute(
        "INSERT INTO instances (id, name, db_type, host, port, database_name, username, password_enc) "
        "VALUES (1, 'equiv', 'sqlserver', '127.0.0.1', 1433, 'dbops_test', 'sa', 'x')"
    )
    await pool.execute(
        "INSERT INTO sql_templates (hash, text) VALUES (1, 'SELECT * FROM t1'), (2, 'SELECT * FROM t2')"
    )
    await pool.execute(
        "INSERT INTO sql_text (hash, text) VALUES (1, 'SELECT * FROM t1'), (2, 'SELECT * FROM t2')"
    )
    for tick in range(24):
        ts = BASE + timedelta(seconds=tick * 5)
        for name in METRICS:
            await pool.execute(
                "INSERT INTO metrics (ts, instance_id, metric_name, value) VALUES ($1,1,$2,$3)",
                ts,
                name,
                100.0 + tick if name == "qps" else (5.0 if name == "sessions_active" else 1.0),
            )
        await pool.execute(
            "INSERT INTO session_snapshots (ts, instance_id, session_id, db_user, status, "
            "wait_event, wait_class, wait_ms, blocking_session_id, sql_hash, "
            "database_name, cpu_delta_ms, logical_reads_delta, physical_reads_delta, physical_writes_delta) "
            "VALUES ($1,1,'s1','app','running','CXPACKET','OTHER',$2,NULL,1,'dbops_test',10,100,1,2),"
            "       ($1,1,'s2','app','running','CXPACKET','OTHER',$3,'s1',1,'dbops_test',20,200,3,4),"
            "       ($1,1,'s3',NULL,'idle',NULL,NULL,NULL,NULL,NULL,'dbops_test',0,0,0,0),"
            "       ($1,1,'s4','sa','running','CXPACKET','OTHER',50,NULL,2,'dbops_test',1,1,1,1)",
            ts,
            100 + tick,
            200 + tick,
        )
    await pool.execute("ANALYZE metrics")
    await pool.execute("ANALYZE session_snapshots")
    return 1


@pytest.mark.asyncio
async def test_overview_series_matches_legacy(pool):
    await _seed(pool)
    start, end = BASE, BASE + timedelta(minutes=2)

    optimized = await analytics.metric_series_raw(pool, 1, METRICS, start, end, 10)
    rows = await pool.fetch(LEGACY_RAW_SERIES, 1, METRICS, start, end, 10)
    legacy: dict[str, list[dict]] = {name: [] for name in METRICS}
    for row in rows:
        legacy[row["metric_name"]].append({"ts": row["ts"], "value": float(row["value"])})

    for name in METRICS:
        assert optimized[name] == legacy[name], name
        assert len(optimized[name]) == 10

    optimized = await analytics.align_raw_session_series(pool, 1, optimized)
    # 每个采集时刻共有 4 条快照行（含空 SQL/监控账号），活跃数按快照行数覆盖
    assert {p["value"] for p in optimized["sessions_active"]} == {4.0}
    assert {p["value"] for p in optimized["blocking_sessions"]} == {1.0}


@pytest.mark.asyncio
async def test_raw_series_fallback_matches_legacy(pool):
    """1.1：参考指标（sessions_active）缺失时走回退口径，结果与旧实现逐点一致。"""
    await _seed(pool)
    await pool.execute("DELETE FROM metrics WHERE metric_name = 'sessions_active'")
    await pool.execute("ANALYZE metrics")
    start, end = BASE, BASE + timedelta(minutes=2)

    optimized = await analytics.metric_series_raw(pool, 1, METRICS, start, end, 10)
    rows = await pool.fetch(LEGACY_RAW_SERIES, 1, METRICS, start, end, 10)
    legacy: dict[str, list[dict]] = {name: [] for name in METRICS}
    for row in rows:
        legacy[row["metric_name"]].append({"ts": row["ts"], "value": float(row["value"])})

    for name in METRICS:
        assert optimized[name] == legacy[name], name
    assert optimized["sessions_active"] == []
    assert len(optimized["qps"]) == 10


@pytest.mark.asyncio
async def test_latest_metrics_matches_legacy(pool):
    await _seed(pool)
    optimized = await analytics.latest_metrics(pool, 1, METRICS + ["not_exist"])
    legacy_rows = await pool.fetch(
        """
        SELECT DISTINCT ON (metric_name) metric_name, value
        FROM metrics WHERE instance_id = 1 AND metric_name = ANY($1::text[])
        ORDER BY metric_name, ts DESC
        """,
        METRICS + ["not_exist"],
    )
    legacy = {row["metric_name"]: float(row["value"]) for row in legacy_rows}
    assert optimized == legacy
    assert "not_exist" not in optimized


@pytest.mark.asyncio
async def test_raw_page_matches_legacy(pool):
    await _seed(pool)
    start, end = BASE, BASE + timedelta(minutes=2)

    for blocking_only in (False, True):
        for page in (1, 2):
            result = await analytics.session_raw_page(
                pool, 1, start, end, blocking_only=blocking_only, page=page, page_size=10
            )
            legacy = await _legacy_raw_page(pool, start, end, blocking_only, page, 10)
            assert result["total"] == legacy["total"], (blocking_only, page)
            assert [dict(r) for r in result["items"]] == legacy["items"], (blocking_only, page)

    # 默认首页：s1/s2（阻塞关系）与 s4（监控账号）被过滤，只剩 s1/s2
    result = await analytics.session_raw_page(pool, 1, start, end, page_size=10)
    assert result["total"] == 48


async def _legacy_raw_page(pool, start, end, blocking_only: bool, page: int, page_size: int):
    where = [
        "s.instance_id = $1",
        "s.ts >= $2",
        "s.ts <= $3",
        "(s.db_user IS NULL OR lower(s.db_user) <> COALESCE(lower(("
        "SELECT username FROM instances WHERE id = $1)), ''))",
        f"(s.sql_hash IS NOT NULL OR 1 = 1 AND {analytics._SESSION_RAW_BLOCKING_FILTER})",
    ]
    if blocking_only:
        where.append(f"1 = 1 AND {analytics._SESSION_RAW_BLOCKING_FILTER}")
    where_sql = " AND ".join(where)
    total = await pool.fetchval(
        f"SELECT count(*) FROM session_snapshots s WHERE {where_sql}", 1, start, end
    )
    rows = await pool.fetch(
        f"""
        SELECT s.ts, s.session_id, s.database_name, s.status,
               s.wait_event, s.wait_resource, s.wait_ms,
               s.cpu_delta_ms, s.logical_reads_delta,
               s.blocking_session_id AS blocker_session_id,
               bt.text AS blocker_sql,
               bl.blocked AS blocked_sessions,
               st.text AS sql_text
        FROM session_snapshots s
        LEFT JOIN sql_text st ON st.hash = s.sql_hash
        LEFT JOIN session_snapshots b
               ON b.instance_id = s.instance_id AND b.ts = s.ts
              AND b.session_id = s.blocking_session_id
        LEFT JOIN sql_text bt ON bt.hash = b.sql_hash
        LEFT JOIN LATERAL (
            SELECT string_agg(
                       w.session_id || '|' || COALESCE(left(wt.text, 120), ''),
                       '; ' ORDER BY w.session_id
                   ) AS blocked
            FROM session_snapshots w
            LEFT JOIN sql_text wt ON wt.hash = w.sql_hash
            WHERE w.instance_id = s.instance_id AND w.ts = s.ts
              AND w.blocking_session_id = s.session_id
        ) bl ON TRUE
        WHERE {where_sql}
        ORDER BY s.ts DESC, s.session_id
        LIMIT $4 OFFSET $5
        """,
        1,
        start,
        end,
        page_size,
        max(page - 1, 0) * page_size,
    )
    return {"total": int(total or 0), "items": [dict(row) for row in rows]}


@pytest.mark.asyncio
async def test_summary_page_matches_legacy(pool):
    await _seed(pool)
    start, end = BASE, BASE + timedelta(minutes=2)

    for parameterize in (False, True):
        result = await analytics.session_summary_page(
            pool,
            1,
            start,
            end,
            page=1,
            page_size=10,
            db_type="sqlserver",
            parameterize_sql=parameterize,
        )
        legacy = await _legacy_summary_page(pool, start, end, parameterize)
        assert result["total"] == legacy["total"]
        result_items = [{k: v for k, v in dict(item).items()} for item in result["items"]]
        assert result_items == legacy["items"]


async def _legacy_summary_page(pool, start, end, parameterize: bool):
    group_expr = "COALESCE(s.sql_template_hash, s.sql_hash)" if parameterize else "s.sql_hash"
    grouped = LEGACY_GROUPED.replace("s.sql_hash AS template_key", f"{group_expr} AS template_key")
    # 1.2：参数化归并时下钻指纹置空（一个分组可能覆盖多个原始 sql_hash）
    sql_hash_expr = "NULL::bigint" if parameterize else "g.template_key"
    rows = await pool.fetch(
        f"""
        SELECT g.*, count(*) OVER () AS total_groups,
               {sql_hash_expr} AS sql_hash,
               COALESCE(t.text, st.text) AS sql_text
        FROM ({grouped}) g
        LEFT JOIN sql_templates t ON t.hash = g.template_key
        LEFT JOIN sql_text st ON st.hash = g.template_key
        ORDER BY avg_wait_ms DESC NULLS LAST, g.template_key
        LIMIT 10 OFFSET 0
        """,
        1,
        start,
        end,
    )
    if rows:
        total = int(rows[0]["total_groups"])
        items = [
            {key: value for key, value in dict(row).items() if key != "total_groups"}
            for row in rows
        ]
    else:
        total = 0
        items = []
    return {"total": total, "items": items}


@pytest.mark.asyncio
async def test_cache_repeatable_and_invalidatable(client, auth_headers):
    """缓存一致性：同参数两次结果一致；失效后立即看到新数据。"""
    pool = client.app.state.storage.pool  # type: ignore[attr-defined]
    await _seed(pool)
    url = "/api/instances/1/session-summary"
    params = {
        "start": BASE.isoformat(),
        "end": (BASE + timedelta(minutes=2)).isoformat(),
        "page": 1,
        "page_size": 10,
    }
    first = (await client.get(url, params=params, headers=auth_headers)).json()
    second = (await client.get(url, params=params, headers=auth_headers)).json()
    assert first == second
    assert first["total"] == 1
    assert first["items"][0]["wait_count"] == 48

    await pool.execute(
        "INSERT INTO session_snapshots (ts, instance_id, session_id, db_user, status, "
        "wait_event, wait_class, wait_ms, sql_hash, database_name) "
        "VALUES ($1,1,'s9','app','running','CXPACKET','OTHER',999,1,'dbops_test')",
        BASE + timedelta(seconds=1),
    )
    query_cache.invalidate("instance:1:")

    third = (await client.get(url, params=params, headers=auth_headers)).json()
    assert third["total"] == 1
    assert third["items"][0]["wait_count"] == 49
