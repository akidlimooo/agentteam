"""实例详情接口：概览 / 会话 / 阻塞 / 等待事件 / 历史回放。"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.dashboard import resolve_range
from app.api.deps import current_user, get_pool, get_settings
from app.api.schemas import SessionRow
from app.core.config import Settings
from app.core.timeutil import bucket_size_for_range, iso
from app.services import analytics, query_cache
from app.services.aggregation import summary_wait_events, summary_waits

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/instances", tags=["instance-detail"])

# v2.5：查询结果短期缓存 TTL（秒）
QUERY_CACHE_TTL_S = 5.0
# 1.1：已闭合历史窗口（结束时间早于当前 60 秒）数据不再变化，延长缓存减少重复查询
HISTORICAL_CACHE_TTL_S = 60.0
HISTORICAL_WINDOW_SECONDS = 60


def _overview_ttl(end_ts: datetime) -> float:
    """历史窗口用长缓存，实时窗口保持短缓存；`refresh` 语义不受影响。"""
    now = datetime.now(timezone.utc)
    if end_ts <= now - timedelta(seconds=HISTORICAL_WINDOW_SECONDS):
        return HISTORICAL_CACHE_TTL_S
    return QUERY_CACHE_TTL_S


def _log_slow_query(
    settings: Settings,
    endpoint: str,
    *,
    started: float,
    db_ms: float,
    **fields: object,
) -> None:
    """慢查询分段耗时日志：total_ms 为接口内耗时，db_ms 为数据库查询耗时。"""
    total_ms = (time.perf_counter() - started) * 1000
    if total_ms < settings.slow_request_ms:
        return
    detail = " ".join(f"{key}={value}" for key, value in fields.items())
    logger.warning(
        "%s 慢查询 total_ms=%.0f db_ms=%.0f %s", endpoint, total_ms, db_ms, detail
    )


def _log_timeout(
    endpoint: str,
    *,
    started: float,
    db_ms: float,
    **fields: object,
) -> None:
    """超时路径必记上下文：范围、页码、阻塞开关、筛选数量与数据库耗时，便于现场定位。"""
    total_ms = (time.perf_counter() - started) * 1000
    detail = " ".join(f"{key}={value}" for key, value in fields.items())
    logger.warning(
        "%s 查询超时 total_ms=%.0f db_ms=%.0f %s", endpoint, total_ms, db_ms, detail
    )


def _session_filter_count(*values: object, extra: int = 0) -> int:
    """统计实际生效的筛选维度数量（仅用于日志）。"""
    return sum(1 for value in values if value) + extra


def _cache_key(instance_id: int, endpoint: str, **params: object) -> str:
    """缓存键：实例 + 端点 + 全部查询参数，避免跨实例/跨条件串数据。"""
    tail = "|".join(f"{key}={value}" for key, value in params.items())
    return f"instance:{instance_id}:{endpoint}:{tail}"


def _resolve_window(
    start: datetime | None, end: datetime | None, default_minutes: int = 60
) -> tuple[datetime, datetime]:
    """时间窗口：缺省 end=当前，缺省 start=end-default_minutes；非法窗口返回 422。"""
    end_ts = end or datetime.now(timezone.utc)
    start_ts = start or (end_ts - timedelta(minutes=default_minutes))
    if start_ts > end_ts:
        raise HTTPException(status_code=422, detail="开始时间不能晚于结束时间")
    return start_ts, end_ts

OVERVIEW_METRICS = [
    "connections_total",
    "sessions_active",
    "blocking_sessions",
    "qps",
    "tps",
    "cache_hit_ratio",
    "slow_queries",
    "connections_used_pct",
    "capacity_used_pct",
    "database_size_bytes",
]


@router.get("/{instance_id}/overview")
async def overview(
    instance_id: int,
    range_key: str | None = Query(default="1h", alias="range"),
    start: datetime | None = None,
    end: datetime | None = None,
    points: str = Query(default="bucket", pattern="^(bucket|raw)$"),
    refresh: bool = False,
    pool=Depends(get_pool),
    settings: Settings = Depends(get_settings),
    _: str = Depends(current_user),
) -> dict[str, object]:
    started = time.perf_counter()
    end_ts = end or datetime.now(timezone.utc)
    start_ts, end_ts = resolve_range(range_key, start, end_ts)
    key = _cache_key(
        instance_id,
        "overview",
        start=iso(start_ts),
        end=iso(end_ts),
        points=points,
    )
    if refresh:
        query_cache.invalidate(key)
    db_ms = 0.0

    async def load() -> dict[str, object]:
        nonlocal db_ms
        db_started = time.perf_counter()
        try:
            return await _load_overview(pool, instance_id, start_ts, end_ts, points)
        finally:
            db_ms = (time.perf_counter() - db_started) * 1000

    result = await query_cache.get_or_load(key, load, _overview_ttl(end_ts))
    _log_slow_query(
        settings,
        "overview",
        started=started,
        db_ms=db_ms,
        range=range_key or "",
        points=points,
        start=iso(start_ts),
        end=iso(end_ts),
    )
    return result


async def _load_overview(
    pool, instance_id: int, start_ts: datetime, end_ts: datetime, points: str
) -> dict[str, object]:
    bucket = bucket_size_for_range(int((end_ts - start_ts).total_seconds()))
    # 1.1：latest 与 series 相互独立，并发执行缩短首屏等待；对齐依赖 series，保持其后
    if points == "raw":
        # v2.1：原始快照点（不取桶平均），图点与采集快照一一对应
        latest, series = await asyncio.gather(
            analytics.latest_metrics(pool, instance_id, OVERVIEW_METRICS),
            analytics.metric_series_raw(pool, instance_id, OVERVIEW_METRICS, start_ts, end_ts),
        )
        # v2.3：活跃/阻塞会话按同一时刻快照行数覆盖，保证图上数值 = 下钻明细条数
        series = await analytics.align_raw_session_series(pool, instance_id, series)
        bucket_out = 0
    else:
        latest, series = await asyncio.gather(
            analytics.latest_metrics(pool, instance_id, OVERVIEW_METRICS),
            analytics.metric_series(
                pool, instance_id, OVERVIEW_METRICS, start_ts, end_ts, bucket
            ),
        )
        bucket_out = bucket
    return {
        "instance_id": instance_id,
        "latest": latest,
        "series": {
            name: [{"ts": iso(p["ts"]), "value": p["value"]} for p in points_list]
            for name, points_list in series.items()
        },
        "bucket_seconds": bucket_out,
        "start": iso(start_ts),
        "end": iso(end_ts),
    }


@router.get("/{instance_id}/sessions")
async def sessions(
    instance_id: int,
    db_user: str | None = None,
    client_addr: str | None = None,
    wait_class: str | None = None,
    wait_event: str | None = None,
    session_status: str | None = Query(default=None, alias="status"),
    search: str | None = None,
    at: datetime | None = None,
    exact: bool = False,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = Query(default=500, ge=1, le=5000),
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> dict[str, object]:
    snapshot_missing = False
    if at is not None:
        ts = (
            await analytics.exact_snapshot_ts(pool, instance_id, at)
            if exact
            else await analytics.snapshot_at_or_before(pool, instance_id, at)
        )
        if ts is None:
            if exact:
                # v2.1：精确快照缺失返回 200 + 标记，前端统一提示「该时刻暂无会话快照」
                return {
                    "ts": iso(at),
                    "count": 0,
                    "blocking_total": 0,
                    "snapshot_missing": True,
                    "sql_source_limit": await analytics.sql_source_limit(pool, instance_id),
                    "items": [],
                }
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该时刻没有快照数据")
        rows = await analytics.fetch_sessions_at(pool, instance_id, ts)
        rows = _filter_sessions(
            rows, db_user, client_addr, wait_class, wait_event, session_status, search, limit
        )
    elif start is not None or end is not None:
        # 时间窗口：取窗口内最近一个采集快照，再按其余条件过滤
        start_ts, end_ts = _resolve_window(start, end)
        ts = await analytics.latest_snapshot_ts_in(pool, instance_id, start_ts, end_ts)
        rows = await analytics.fetch_sessions_at(pool, instance_id, ts) if ts else []
        rows = _filter_sessions(
            rows, db_user, client_addr, wait_class, wait_event, session_status, search, limit
        )
    else:
        ts, rows = await analytics.sessions_at_latest(
            pool, instance_id, db_user, client_addr, wait_class, wait_event,
            session_status, search, limit,
        )
    return {
        "ts": iso(ts),
        "count": len(rows),
        "blocking_total": await analytics.snapshot_blocking_total(pool, instance_id, ts),
        "snapshot_missing": snapshot_missing,
        "sql_source_limit": await analytics.sql_source_limit(pool, instance_id),
        "items": [SessionRow(**row).model_dump() for row in rows],
    }


def _filter_sessions(
    rows: list[dict],
    db_user: str | None,
    client_addr: str | None,
    wait_class: str | None,
    wait_event: str | None,
    session_status: str | None,
    search: str | None,
    limit: int,
) -> list[dict]:
    result = []
    for row in rows:
        if db_user and row["db_user"] != db_user:
            continue
        if client_addr and client_addr not in (row["client_addr"] or ""):
            continue
        if wait_class and (row["wait_class"] or "") != wait_class:
            continue
        if wait_event and (row["wait_event"] or "") != wait_event:
            continue
        if session_status and (row["status"] or "").upper() != session_status.upper():
            continue
        if search:
            needle = search.lower()
            haystack = f"{row['session_id']} {row['sql_text'] or ''} {row['db_user'] or ''}".lower()
            if needle not in haystack:
                continue
        result.append(row)
        if len(result) >= limit:
            break
    return result


@router.get("/{instance_id}/waits")
async def waits(
    instance_id: int,
    range_key: str | None = Query(default="1h", alias="range"),
    start: datetime | None = None,
    end: datetime | None = None,
    event: str | None = None,
    limit: int = Query(default=10, ge=1, le=50),
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> dict[str, object]:
    end_ts = end or datetime.now(timezone.utc)
    start_ts, end_ts = resolve_range(range_key, start, end_ts)
    if start_ts > end_ts:
        raise HTTPException(status_code=422, detail="开始时间不能晚于结束时间")
    use_summary = (end_ts - start_ts) > timedelta(hours=6)
    if use_summary:
        top = await summary_waits(pool, instance_id, start_ts, end_ts, limit, event)
        for row in top:
            row["sessions"] = None
    else:
        top = await analytics.top_waits(pool, start_ts, end_ts, limit, instance_id, event)
    by_class = await analytics.wait_class_summary(pool, instance_id, start_ts, end_ts, event)
    bucket = bucket_size_for_range(int((end_ts - start_ts).total_seconds()))
    trend = await analytics.wait_trend(pool, instance_id, start_ts, end_ts, bucket, event)
    return {
        "start": iso(start_ts),
        "end": iso(end_ts),
        "source": "summary" if use_summary else "detail",
        "sql_source_limit": await analytics.sql_source_limit(pool, instance_id),
        "top": top,
        "by_class": by_class,
        "trend": [
            {"ts": iso(row["bucket"]), "wait_class": row["wait_class"], "total_ms": row["total_ms"]}
            for row in trend
        ],
    }


@router.get("/{instance_id}/wait-events")
async def wait_events(
    instance_id: int,
    range_key: str | None = Query(default="1h", alias="range"),
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = Query(default=200, ge=1, le=500),
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> dict[str, object]:
    """等待事件下拉选项：窗口内出现过的去重事件名，按样本数降序。"""
    end_ts = end or datetime.now(timezone.utc)
    start_ts, end_ts = resolve_range(range_key, start, end_ts)
    if start_ts > end_ts:
        raise HTTPException(status_code=422, detail="开始时间不能晚于结束时间")
    use_summary = (end_ts - start_ts) > timedelta(hours=6)
    if use_summary:
        items = await summary_wait_events(pool, instance_id, start_ts, end_ts, limit)
    else:
        items = await analytics.wait_event_options(pool, instance_id, start_ts, end_ts, limit)
    return {
        "start": iso(start_ts),
        "end": iso(end_ts),
        "source": "summary" if use_summary else "detail",
        "items": items,
    }


@router.get("/{instance_id}/wait-sessions")
async def wait_sessions(
    instance_id: int,
    start: datetime | None = None,
    end: datetime | None = None,
    event: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    sort_by: str = Query(default="wait_ms"),
    sort_order: str = Query(default="desc"),
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> dict[str, object]:
    """等待事件页的会话明细：时间窗口 + 事件筛选，服务端分页与排序。"""
    if sort_by not in ("wait_ms", "ts"):
        raise HTTPException(status_code=422, detail="sort_by 仅支持 wait_ms 或 ts")
    if sort_order not in ("asc", "desc"):
        raise HTTPException(status_code=422, detail="sort_order 仅支持 asc 或 desc")
    start_ts, end_ts = _resolve_window(start, end)
    result = await analytics.wait_sessions_page(
        pool,
        instance_id,
        start_ts,
        end_ts,
        event=event,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    sql_text_limit = await analytics.sql_source_limit(pool, instance_id)
    return {
        "start": iso(start_ts),
        "end": iso(end_ts),
        "total": result["total"],
        "page": page,
        "page_size": page_size,
        "sql_source_limit": sql_text_limit,
        "items": [
            {
                **row,
                "ts": iso(row["ts"]),
                "sql_source_limit": sql_text_limit,
            }
            for row in result["items"]
        ],
    }


@router.get("/{instance_id}/session-summary")
async def session_summary(
    instance_id: int,
    start: datetime | None = None,
    end: datetime | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=200),
    sort_by: str = Query(default="avg_wait_ms"),
    sort_order: str = Query(default="desc"),
    db_user: str | None = Query(default=None, max_length=200),
    client_addr: str | None = Query(default=None, max_length=200),
    database_name: str | None = Query(default=None, max_length=200),
    session_status: str | None = Query(default=None, alias="status", max_length=200),
    wait_event: str | None = Query(default=None, max_length=200),
    wait_class: str | None = Query(default=None, max_length=200),
    sql_keyword: str | None = Query(default=None, max_length=200),
    active_only: bool = False,
    # 1.2：汇总页「仅显示阻塞会话」，与原始页开关共用状态
    blocking_only: bool = False,
    # v2.4：默认关闭，按原样 SQL 文本汇总；开启后按参数化模板归并
    parameterize_sql: bool = False,
    refresh: bool = False,
    pool=Depends(get_pool),
    settings: Settings = Depends(get_settings),
    _: str = Depends(current_user),
) -> dict[str, object]:
    """会话汇总数据：默认按当前 SQL 原样分组，可开启参数化 SQL 合并。"""
    started = time.perf_counter()
    if sort_by not in analytics.SESSION_SUMMARY_SORT_COLUMNS:
        raise HTTPException(status_code=422, detail="sort_by 不支持该字段")
    if sort_order not in ("asc", "desc"):
        raise HTTPException(status_code=422, detail="sort_order 仅支持 asc 或 desc")
    start_ts, end_ts = _resolve_window(start, end, default_minutes=15)
    key = _cache_key(
        instance_id,
        "session-summary",
        start=iso(start_ts),
        end=iso(end_ts),
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
        db_user=db_user or "",
        client_addr=client_addr or "",
        database_name=database_name or "",
        status=session_status or "",
        wait_event=wait_event or "",
        wait_class=wait_class or "",
        sql_keyword=sql_keyword or "",
        active_only=active_only,
        blocking_only=blocking_only,
        parameterize_sql=parameterize_sql,
    )
    if refresh:
        query_cache.invalidate(key)

    db_ms = 0.0

    async def load() -> dict[str, object]:
        nonlocal db_ms
        db_started = time.perf_counter()
        db_type = await analytics.instance_db_type(pool, instance_id)
        try:
            # 1.2：SQL 文本上限与主查询相互独立，并行执行减少一次串行往返
            result, sql_source_limit = await asyncio.gather(
                analytics.session_summary_page(
                    pool,
                    instance_id,
                    start_ts,
                    end_ts,
                    page=page,
                    page_size=page_size,
                    sort_by=sort_by,
                    sort_order=sort_order,
                    db_user=db_user,
                    client_addr=client_addr,
                    database_name=database_name,
                    status=session_status,
                    wait_event=wait_event,
                    wait_class=wait_class,
                    sql_keyword=sql_keyword,
                    active_only=active_only,
                    db_type=db_type,
                    parameterize_sql=parameterize_sql,
                    blocking_only=blocking_only,
                ),
                analytics.sql_source_limit(pool, instance_id),
            )
        except asyncio.TimeoutError as exc:
            db_ms = (time.perf_counter() - db_started) * 1000
            _log_timeout(
                "session-summary",
                started=started,
                db_ms=db_ms,
                range=f"{iso(start_ts)}~{iso(end_ts)}",
                page=page,
                page_size=page_size,
                sort=f"{sort_by}:{sort_order}",
                filters=_session_filter_count(
                    db_user,
                    client_addr,
                    database_name,
                    session_status,
                    wait_event,
                    wait_class,
                    sql_keyword,
                    extra=int(active_only),
                ),
                keyword=bool(sql_keyword),
            )
            raise HTTPException(
                status_code=504, detail="查询超时，请缩小时间范围或稍后重试"
            ) from exc
        db_ms = (time.perf_counter() - db_started) * 1000
        return {
            "start": iso(start_ts),
            "end": iso(end_ts),
            "total": result["total"],
            "page": page,
            "page_size": page_size,
            "unsupported_fields": analytics.unsupported_session_fields(db_type),
            "sql_source_limit": sql_source_limit,
            # 1.2：first_ts/last_ts 统一转 ISO，避免前端处理时区差异
            "items": [
                {
                    **item,
                    "first_ts": iso(item["first_ts"]) if item.get("first_ts") else None,
                    "last_ts": iso(item["last_ts"]) if item.get("last_ts") else None,
                }
                for item in result["items"]
            ],
        }

    payload = await query_cache.get_or_load(key, load, QUERY_CACHE_TTL_S)
    _log_slow_query(
        settings,
        "session-summary",
        started=started,
        db_ms=db_ms,
        range=f"{iso(start_ts)}~{iso(end_ts)}",
        page=page,
        page_size=page_size,
        sort=f"{sort_by}:{sort_order}",
        filters=sum(
            1
            for value in (
                db_user,
                client_addr,
                database_name,
                session_status,
                wait_event,
                wait_class,
                sql_keyword,
            )
            if value
        )
        + int(active_only),
    )
    return payload


@router.get("/{instance_id}/session-raw")
async def session_raw(
    instance_id: int,
    start: datetime | None = None,
    end: datetime | None = None,
    at: datetime | None = None,
    exact: bool = False,
    blocking_only: bool = False,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=200),
    sort_by: str = Query(default="ts"),
    sort_order: str = Query(default="desc"),
    db_user: str | None = Query(default=None, max_length=200),
    client_addr: str | None = Query(default=None, max_length=200),
    database_name: str | None = Query(default=None, max_length=200),
    session_status: str | None = Query(default=None, alias="status", max_length=200),
    wait_event: str | None = Query(default=None, max_length=200),
    wait_class: str | None = Query(default=None, max_length=200),
    sql_keyword: str | None = Query(default=None, max_length=200),
    # 1.2：汇总行下钻的精确 SQL 指纹（内部使用，不新增页面输入框）
    sql_hash: int | None = None,
    active_only: bool = False,
    refresh: bool = False,
    pool=Depends(get_pool),
    settings: Settings = Depends(get_settings),
    _: str = Depends(current_user),
) -> dict[str, object]:
    """会话原始明细：全部会话 / 仅阻塞会话，默认近 15 分钟。"""
    started = time.perf_counter()
    if sort_by not in analytics.SESSION_RAW_SORT_COLUMNS:
        raise HTTPException(status_code=422, detail="sort_by 仅支持 ts 或 wait_ms")
    if sort_order not in ("asc", "desc"):
        raise HTTPException(status_code=422, detail="sort_order 仅支持 asc 或 desc")

    snapshot_missing = False
    if at is not None:
        # v2.1：趋势图跳转按快照时刻定位（exact=true 精确命中图上的点）
        ts = (
            await analytics.exact_snapshot_ts(pool, instance_id, at)
            if exact
            else await analytics.snapshot_at_or_before(pool, instance_id, at)
        )
        if ts is None:
            snapshot_missing = True
            start_ts, end_ts = at, at
        else:
            start_ts = end_ts = ts
    else:
        start_ts, end_ts = _resolve_window(start, end, default_minutes=15)

    key = _cache_key(
        instance_id,
        "session-raw",
        start=iso(start_ts),
        end=iso(end_ts),
        at=iso(at) if at else "",
        exact=exact,
        blocking_only=blocking_only,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
        db_user=db_user or "",
        client_addr=client_addr or "",
        database_name=database_name or "",
        status=session_status or "",
        wait_event=wait_event or "",
        wait_class=wait_class or "",
        sql_keyword=sql_keyword or "",
        sql_hash=sql_hash if sql_hash is not None else "",
        active_only=active_only,
    )
    # 1.2：计数键不含页码/每页条数，翻页在 TTL 内复用同一次全量计数
    count_key = _cache_key(
        instance_id,
        "session-raw-count",
        start=iso(start_ts),
        end=iso(end_ts),
        at=iso(at) if at else "",
        exact=exact,
        blocking_only=blocking_only,
        db_user=db_user or "",
        client_addr=client_addr or "",
        database_name=database_name or "",
        status=session_status or "",
        wait_event=wait_event or "",
        wait_class=wait_class or "",
        sql_keyword=sql_keyword or "",
        sql_hash=sql_hash if sql_hash is not None else "",
        active_only=active_only,
    )
    if refresh:
        query_cache.invalidate(key)
        query_cache.invalidate(count_key)

    db_ms = 0.0

    async def load() -> dict[str, object]:
        nonlocal db_ms
        db_started = time.perf_counter()
        db_type = await analytics.instance_db_type(pool, instance_id)
        exact_snapshot = bool(at is not None and exact)

        async def load_total() -> int:
            return await analytics.session_raw_total(
                pool,
                instance_id,
                start_ts,
                end_ts,
                blocking_only=blocking_only,
                db_user=db_user,
                client_addr=client_addr,
                database_name=database_name,
                status=session_status,
                wait_event=wait_event,
                wait_class=wait_class,
                sql_keyword=sql_keyword,
                sql_hash=sql_hash,
                exact_snapshot=exact_snapshot,
                active_only=active_only,
                db_type=db_type,
            )

        async def load_blocking_total() -> int:
            # 1.2：区间查询没有消费方，只有快照下钻（at 非空）才执行对照计数
            if at is None or snapshot_missing:
                return 0
            return await analytics.snapshot_blocking_total(pool, instance_id, start_ts)

        try:
            total = await query_cache.get_or_load(count_key, load_total, QUERY_CACHE_TTL_S)
            result, sql_text_limit, blocking_total = await asyncio.gather(
                analytics.session_raw_page(
                    pool,
                    instance_id,
                    start_ts,
                    end_ts,
                    blocking_only=blocking_only,
                    page=page,
                    page_size=page_size,
                    sort_by=sort_by,
                    sort_order=sort_order,
                    db_user=db_user,
                    client_addr=client_addr,
                    database_name=database_name,
                    status=session_status,
                    wait_event=wait_event,
                    wait_class=wait_class,
                    sql_keyword=sql_keyword,
                    # v2.4：at + exact 快照下钻也过滤监控账号，避免平台自身语句出现在记录中
                    exact_snapshot=exact_snapshot,
                    active_only=active_only,
                    db_type=db_type,
                    known_total=total,
                    sql_hash=sql_hash,
                ),
                analytics.sql_source_limit(pool, instance_id),
                load_blocking_total(),
            )
        except asyncio.TimeoutError as exc:
            db_ms = (time.perf_counter() - db_started) * 1000
            _log_timeout(
                "session-raw",
                started=started,
                db_ms=db_ms,
                range=f"{iso(start_ts)}~{iso(end_ts)}",
                page=page,
                page_size=page_size,
                sort=f"{sort_by}:{sort_order}",
                blocking_only=blocking_only,
                active_only=active_only,
                filters=_session_filter_count(
                    db_user,
                    client_addr,
                    database_name,
                    session_status,
                    wait_event,
                    wait_class,
                    sql_keyword,
                    extra=int(active_only),
                ),
                keyword=bool(sql_keyword),
            )
            raise HTTPException(
                status_code=504, detail="查询超时，请缩小时间范围或稍后重试"
            ) from exc
        db_ms = (time.perf_counter() - db_started) * 1000
        return {
            "start": iso(start_ts),
            "end": iso(end_ts),
            "total": result["total"],
            "blocking_total": blocking_total,
            "snapshot_missing": snapshot_missing,
            "page": page,
            "page_size": page_size,
            "unsupported_fields": analytics.unsupported_session_fields(db_type),
            "sql_source_limit": sql_text_limit,
            "items": [{**row, "ts": iso(row["ts"])} for row in result["items"]],
        }

    payload = await query_cache.get_or_load(key, load, QUERY_CACHE_TTL_S)
    _log_slow_query(
        settings,
        "session-raw",
        started=started,
        db_ms=db_ms,
        range=f"{iso(start_ts)}~{iso(end_ts)}",
        page=page,
        page_size=page_size,
        blocking_only=blocking_only,
        active_only=active_only,
        keyword=bool(sql_keyword),
    )
    return payload
