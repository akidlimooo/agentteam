"""总览仪表盘接口。"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query

from app.api.deps import current_user, get_pool, get_settings
from app.api.schemas import DashboardKpi
from app.core.config import Settings
from app.core.timeutil import bucket_size_for_range
from app.services import analytics

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


def resolve_range(range_key: str | None, start: datetime | None, end: datetime) -> tuple[datetime, datetime]:
    if start is not None:
        return start, end
    key = (range_key or "1h").strip()
    mapping = {"15m": 900, "1h": 3600, "6h": 21600, "24h": 86400, "7d": 604800}
    seconds = mapping.get(key, 3600)
    return datetime.fromtimestamp(end.timestamp() - seconds, tz=timezone.utc), end


@router.get("/kpi", response_model=DashboardKpi)
async def kpi(
    pool=Depends(get_pool),
    settings: Settings = Depends(get_settings),
    _: str = Depends(current_user),
) -> DashboardKpi:
    now = datetime.now(timezone.utc)
    health = await analytics.instance_health(pool, settings.abnormal_interval_factor, now)
    enabled = [h for h in health if h["enabled"]]
    return DashboardKpi(
        instances_total=len(health),
        instances_normal=len([h for h in enabled if not h["abnormal"]]),
        sessions_active=int(sum(h["sessions_active"] for h in enabled)),
        blocking_total=int(sum(h["blocking_sessions"] for h in enabled)),
        abnormal_instances=len([h for h in health if h["abnormal"]]),
    )


@router.get("/session-trend")
async def session_trend(
    range_key: str | None = Query(default="1h", alias="range"),
    start: datetime | None = None,
    end: datetime | None = None,
    group_by_type: bool = False,
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> dict[str, object]:
    end_ts = end or datetime.now(timezone.utc)
    start_ts, end_ts = resolve_range(range_key, start, end_ts)
    bucket = bucket_size_for_range(int((end_ts - start_ts).total_seconds()))
    if group_by_type:
        series = await analytics.instance_trend_by_type(pool, start_ts, end_ts, bucket)
        from app.core.timeutil import iso

        return {
            "start": iso(start_ts),
            "end": iso(end_ts),
            "bucket_seconds": bucket,
            "series": [
                {"ts": iso(row["ts"]), "db_type": row["db_type"], "value": row["value"]}
                for row in series
            ],
        }
    series = await analytics.session_trend(pool, start_ts, end_ts, bucket)
    from app.core.timeutil import iso

    return {
        "start": iso(start_ts),
        "end": iso(end_ts),
        "bucket_seconds": bucket,
        "points": [{"ts": iso(row["ts"]), "value": row["value"]} for row in series],
    }


@router.get("/top-waits")
async def top_waits(
    range_key: str | None = Query(default="1h", alias="range"),
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = Query(default=10, ge=1, le=50),
    pool=Depends(get_pool),
    _: str = Depends(current_user),
) -> dict[str, object]:
    end_ts = end or datetime.now(timezone.utc)
    start_ts, end_ts = resolve_range(range_key, start, end_ts)
    rows = await analytics.top_waits(pool, start_ts, end_ts, limit=limit)
    return {"items": rows}


@router.get("/instance-health")
async def instance_health(
    pool=Depends(get_pool),
    settings: Settings = Depends(get_settings),
    _: str = Depends(current_user),
) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    health = await analytics.instance_health(pool, settings.abnormal_interval_factor, now)
    health.sort(key=lambda h: (not h["abnormal"], -h["blocking_sessions"], -h["sessions_active"]))
    from app.core.timeutil import iso

    return {
        "items": [
            {
                "id": int(h["id"]),
                "name": h["name"],
                "db_type": h["db_type"],
                "host": h["host"],
                "port": int(h["port"]),
                "environment": h["environment"],
                "enabled": h["enabled"],
                "abnormal": h["abnormal"],
                "sessions_active": h["sessions_active"],
                "blocking_sessions": h["blocking_sessions"],
                "last_collect_at": iso(h["last_collect_at"]),
                "last_error": h["last_error"],
            }
            for h in health
        ]
    }
