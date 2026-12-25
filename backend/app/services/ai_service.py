"""AI 诊断编排：数据组装 → 脱敏 → 调用模型 → 结构化报告落库。"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

import asyncpg

from app.collectors.base import InstanceConn
from app.collectors.registry import build_collector
from app.core.timeutil import iso
from app.services import analytics, log_window
from app.services.ai_provider import (
    build_log_messages,
    build_messages,
    build_provider,
    parse_report,
)
from app.services.config_repo import SettingsRepository
from app.services.masking import mask_log_payload, mask_payload, truncate_payload
from app.services.storage import StorageService

logger = logging.getLogger(__name__)


async def assemble_payload(
    pool: asyncpg.Pool, instance_id: int, start: datetime, end: datetime, limit: int = 20
) -> dict[str, Any]:
    """组装诊断输入：指标摘要 + Top 等待 + 异常会话 + 阻塞记录。"""
    metrics = await pool.fetch(
        """
        SELECT metric_name, avg(value) AS avg_v, max(value) AS max_v, min(value) AS min_v,
               count(*)::bigint AS samples
        FROM metrics WHERE instance_id = $1 AND ts >= $2 AND ts <= $3
        GROUP BY metric_name ORDER BY metric_name
        """,
        instance_id,
        start,
        end,
    )
    top_waits = await analytics.top_waits(pool, start, end, limit=10, instance_id=instance_id)
    long_running = await pool.fetch(
        """
        SELECT DISTINCT ON (session_id) session_id, db_user, status, wait_event, wait_class,
               run_time_s, t.text AS sql_text, ts
        FROM session_snapshots s LEFT JOIN sql_text t ON t.hash = s.sql_hash
        WHERE s.instance_id = $1 AND s.ts >= $2 AND s.ts <= $3 AND s.run_time_s IS NOT NULL
        ORDER BY session_id, s.run_time_s DESC
        """,
        instance_id,
        start,
        end,
    )
    long_running = sorted(
        [dict(r) for r in long_running], key=lambda r: r["run_time_s"] or 0, reverse=True
    )[:limit]
    blocking = await pool.fetch(
        """
        SELECT ts, session_id, blocking_session_id, wait_event, wait_class, wait_ms, run_time_s
        FROM session_snapshots
        WHERE instance_id = $1 AND ts >= $2 AND ts <= $3
          AND blocking_session_id IS NOT NULL AND blocking_session_id <> session_id
        ORDER BY wait_ms DESC LIMIT $4
        """,
        instance_id,
        start,
        end,
        limit,
    )
    instance = await pool.fetchrow(
        "SELECT name, db_type, host, port, database_name FROM instances WHERE id = $1", instance_id
    )
    return {
        "instance": dict(instance) if instance else {"id": instance_id},
        "range": {"start": iso(start), "end": iso(end)},
        "metrics": [
            {
                "name": r["metric_name"],
                "avg": float(r["avg_v"]),
                "max": float(r["max_v"]),
                "min": float(r["min_v"]),
                "samples": int(r["samples"]),
            }
            for r in metrics
        ],
        "top_waits": [dict(r) for r in top_waits],
        "long_running": [
            {
                "ts": iso(r["ts"]),
                "session_id": r["session_id"],
                "db_user": r["db_user"],
                "status": r["status"],
                "wait_event": r["wait_event"],
                "wait_class": r["wait_class"],
                "run_time_s": r["run_time_s"],
                "sql_text": r["sql_text"],
            }
            for r in long_running
        ],
        "blocked_sessions": [
            {
                "ts": iso(r["ts"]),
                "session_id": r["session_id"],
                "blocking_session_id": r["blocking_session_id"],
                "wait_event": r["wait_event"],
                "wait_class": r["wait_class"],
                "wait_ms": int(r["wait_ms"] or 0),
                "run_time_s": r["run_time_s"],
            }
            for r in blocking
        ],
    }


async def assemble_log_payload(
    pool: asyncpg.Pool, collect_id: int, max_chars: int = 60000
) -> dict[str, Any]:
    """组装日志分析输入：实例信息 + 采集日志（保留原始行号，按预算取尾部）。"""
    row = await pool.fetchrow(
        """
        SELECT c.id, c.instance_id, c.status, c.lines, c.content, c.error_kind,
               c.error_message, c.created_at,
               i.name, i.db_type, i.host, i.port, i.database_name
        FROM log_collects c JOIN instances i ON i.id = c.instance_id
        WHERE c.id = $1
        """,
        collect_id,
    )
    if row is None:
        raise KeyError(f"日志采集记录不存在: {collect_id}")
    raw_lines = (row["content"] or "").splitlines()
    selected: list[dict[str, Any]] = []
    used = 0
    for no in range(len(raw_lines), 0, -1):
        text = raw_lines[no - 1]
        cost = len(text) + 24
        if selected and used + cost > max_chars:
            break
        used += cost
        selected.append({"no": no, "text": text})
    selected.reverse()
    return {
        "instance": {
            "id": row["instance_id"],
            "name": row["name"],
            "db_type": row["db_type"],
            "host": row["host"],
            "port": row["port"],
            "database": row["database_name"],
        },
        "log": {
            "collect_id": row["id"],
            "status": row["status"],
            "created_at": iso(row["created_at"]),
            "error_kind": row["error_kind"],
            "error_message": row["error_message"],
            "collected_lines": int(row["lines"] or 0),
            "total_lines": len(raw_lines),
            "content_lines": selected,
        },
    }


async def create_log_report(pool: asyncpg.Pool, collect_id: int) -> int:
    row = await pool.fetchrow(
        """
        SELECT c.id, c.instance_id, c.created_at, i.name
        FROM log_collects c JOIN instances i ON i.id = c.instance_id
        WHERE c.id = $1
        """,
        collect_id,
    )
    if row is None:
        raise KeyError(f"日志采集记录不存在: {collect_id}")
    return int(
        await pool.fetchval(
            """
            INSERT INTO ai_reports
                (instance_id, instance_name, start_ts, end_ts, status, progress, kind, log_collect_id)
            VALUES ($1, $2, $3, $3, 'pending', 0, 'log_analysis', $4) RETURNING id
            """,
            row["instance_id"],
            row["name"],
            row["created_at"],
            collect_id,
        )
    )


async def create_report(
    pool: asyncpg.Pool,
    instance_id: int,
    start: datetime,
    end: datetime,
    *,
    include_logs: bool = False,
) -> int:
    instance = await pool.fetchrow("SELECT name FROM instances WHERE id = $1", instance_id)
    if instance is None:
        raise KeyError(f"实例不存在: {instance_id}")
    log_meta = (
        json.dumps({"enabled": True, "start": iso(start), "end": iso(end)}, ensure_ascii=False)
        if include_logs
        else None
    )
    return int(
        await pool.fetchval(
            """
            INSERT INTO ai_reports
                (instance_id, instance_name, start_ts, end_ts, status, progress, log_meta)
            VALUES ($1, $2, $3, $4, 'pending', 0, $5::jsonb) RETURNING id
            """,
            instance_id,
            instance["name"],
            start,
            end,
            log_meta,
        )
    )


async def update_report(pool: asyncpg.Pool, report_id: int, **fields: Any) -> None:
    if not fields:
        return
    assignments: list[str] = []
    values: list[Any] = []
    for index, (key, value) in enumerate(fields.items()):
        placeholder = f"${index + 2}"
        if key in ("result", "log_meta"):
            assignments.append(f"{key} = {placeholder}::jsonb")
            values.append(
                None if value is None else json.dumps(value, ensure_ascii=False, default=str)
            )
        else:
            assignments.append(f"{key} = {placeholder}")
            values.append(value)
    await pool.execute(
        f"UPDATE ai_reports SET {', '.join(assignments)} WHERE id = $1",
        report_id,
        *values,
    )


def _decode_result(value: Any) -> Any:
    """asyncpg 未注册 jsonb 编解码器时返回字符串，这里统一解码为对象。"""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return None
    return value


async def fetch_report(pool: asyncpg.Pool, report_id: int) -> dict[str, Any] | None:
    row = await pool.fetchrow("SELECT * FROM ai_reports WHERE id = $1", report_id)
    if row is None:
        return None
    data = dict(row)
    data["result"] = _decode_result(data.get("result"))
    data["log_meta"] = _decode_result(data.get("log_meta"))
    return data


async def list_reports(
    pool: asyncpg.Pool, limit: int = 50, offset: int = 0, kind: str | None = None
) -> list[dict[str, Any]]:
    # kind 为空时不带该谓词，避免 `$n IS NULL OR kind = $n` 导致索引失效与整表扫描
    kind_filter = "WHERE kind = $3" if kind else ""
    params: list[Any] = [limit, offset]
    if kind:
        params.append(kind)
    rows = await pool.fetch(
        f"""
        SELECT id, instance_id, instance_name, start_ts, end_ts, status, provider, model,
               progress, error, created_at, finished_at, kind, log_collect_id, log_meta,
               CASE WHEN result IS NULL THEN NULL ELSE result - 'input' END AS result
        FROM ai_reports
        {kind_filter}
        ORDER BY created_at DESC LIMIT $1 OFFSET $2
        """,
        *params,
    )
    return [
        {**dict(row), "result": _decode_result(row["result"]), "log_meta": _decode_result(row["log_meta"])}
        for row in rows
    ]


async def _collect_logs_for_diagnosis(
    pool: asyncpg.Pool,
    instance_id: int,
    start: datetime,
    end: datetime,
    collector_factory: Any,
    settings_map: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """拉取并预处理本次诊断时间窗内的日志；返回 (payload_logs, log_meta 增量)。

    任何失败都降级为 ``{"error": 原因}``，诊断继续。
    """
    instance = await pool.fetchrow(
        "SELECT id, db_type, host, port, database_name, username, password_enc "
        "FROM instances WHERE id = $1",
        instance_id,
    )
    if instance is None:
        return {"error": "实例不存在，无法拉取日志"}, {"error": "实例不存在"}
    if collector_factory is None:
        return {"error": "未配置日志采集器，已跳过关联日志"}, {"error": "未配置日志采集器"}
    try:
        collector = collector_factory(dict(instance))
    except Exception as exc:  # noqa: BLE001 - 采集器构造失败不阻断诊断
        logger.warning("AI 诊断构造采集器失败 instance=%s: %s", instance_id, exc)
        return {"error": f"构造采集器失败：{exc}"[:300]}, {"error": f"构造采集器失败：{exc}"[:300]}

    window = await log_window.fetch_log_window(
        pool,
        {"id": instance_id, "db_type": instance["db_type"]},
        collector,
        start=start,
        end=end,
        max_lines=int(settings_map.get("ai_log_max_lines", 10000) or 10000),
    )
    if not window.get("ok"):
        reason = window.get("error_message") or "日志拉取失败"
        return {"error": reason}, {"error": reason}
    payload_logs = {
        "range": window["range"],
        "total": window["total"],
        "matched": window["matched"],
        "levels": window["levels"],
        "top_codes": window["top_codes"],
        "samples": window["samples"],
    }
    meta = {
        "lines": window["matched"],
        "levels": window["levels"],
        "top_codes": window["top_codes"],
    }
    return payload_logs, meta


async def run_diagnosis(
    pool: asyncpg.Pool,
    storage: StorageService,
    settings_map: dict[str, Any],
    report_id: int,
    instance_id: int,
    start: datetime,
    end: datetime,
    *,
    include_logs: bool = False,
    collector_factory: Any = None,
) -> None:
    """异步执行诊断（后台任务），任何失败都写入 error 字段而非抛出。"""
    try:
        await update_report(pool, report_id, status="running", progress=10)
        provider = build_provider(settings_map)
        log_meta: dict[str, Any] | None = (
            {"enabled": True, "start": iso(start), "end": iso(end), "lines": 0}
            if include_logs
            else None
        )
        payload = await assemble_payload(pool, instance_id, start, end)
        await update_report(pool, report_id, progress=30)

        if include_logs and log_meta is not None:
            # 1.3：实时拉取日志作为参考证据（不落库），失败只降级不阻断
            payload_logs, meta = await _collect_logs_for_diagnosis(
                pool, instance_id, start, end, collector_factory, settings_map
            )
            payload["logs"] = payload_logs
            log_meta.update({key: value for key, value in meta.items() if key != "error"})
            if meta.get("error"):
                log_meta["error"] = meta["error"]
            await update_report(pool, report_id, progress=40, log_meta=log_meta)
        else:
            await update_report(pool, report_id, progress=40)

        if settings_map.get("ai_mask_sql", True):
            payload = mask_payload(payload, int(settings_map.get("ai_max_sql_chars", 3000)))
        payload = truncate_payload(payload, int(settings_map.get("ai_max_input_chars", 60000)))
        await update_report(pool, report_id, progress=55)

        messages = build_messages(payload)
        content = await provider.chat(messages)
        await update_report(pool, report_id, progress=80)

        report = parse_report(content)
        result = {
            "conclusion": report.get("conclusion", ""),
            "severity": report.get("severity", "medium"),
            "evidence": report.get("evidence", []),
            "suggestions": report.get("suggestions", []),
            "provider": provider.name,
            "model": settings_map.get("ai_model")
            if provider.name == "cloud"
            else settings_map.get("ai_local_model"),
            "input": payload,
        }
        await update_report(
            pool,
            report_id,
            status="done",
            progress=100,
            result=result,
            provider=provider.name,
            model=result["model"],
            finished_at=datetime.now(timezone.utc),
            error=None,
        )
    except Exception as exc:  # noqa: BLE001 - 后台任务必须落库失败原因
        logger.warning("AI 诊断失败 report=%s: %s", report_id, exc)
        await update_report(
            pool,
            report_id,
            status="failed",
            progress=100,
            error=str(exc)[:1000],
            finished_at=datetime.now(timezone.utc),
        )


async def run_log_analysis(
    pool: asyncpg.Pool,
    settings_map: dict[str, Any],
    report_id: int,
    collect_id: int,
) -> None:
    """异步执行日志分析，失败时把原因写入 error 字段。"""
    try:
        await update_report(pool, report_id, status="running", progress=10)
        provider = build_provider(settings_map)
        payload = await assemble_log_payload(
            pool, collect_id, int(settings_map.get("ai_max_input_chars", 60000))
        )
        await update_report(pool, report_id, progress=35)

        if settings_map.get("ai_mask_sql", True):
            payload = mask_log_payload(
                payload, int(settings_map.get("ai_max_input_chars", 60000))
            )
        await update_report(pool, report_id, progress=50)

        content = await provider.chat(build_log_messages(payload))
        await update_report(pool, report_id, progress=80)

        report = parse_report(content)
        model = (
            settings_map.get("ai_model")
            if provider.name == "cloud"
            else settings_map.get("ai_local_model")
        )
        result = {
            "conclusion": report.get("conclusion", ""),
            "severity": report.get("severity", "medium"),
            "evidence": report.get("evidence", []),
            "suggestions": report.get("suggestions", []),
            "provider": provider.name,
            "model": model,
            "log_collect_id": collect_id,
            "input": payload,
        }
        await update_report(
            pool,
            report_id,
            status="done",
            progress=100,
            result=result,
            provider=provider.name,
            model=model,
            finished_at=datetime.now(timezone.utc),
            error=None,
        )
    except Exception as exc:  # noqa: BLE001 - 后台任务必须落库失败原因
        logger.warning("AI 日志分析失败 report=%s: %s", report_id, exc)
        await update_report(
            pool,
            report_id,
            status="failed",
            progress=100,
            error=str(exc)[:1000],
            finished_at=datetime.now(timezone.utc),
        )


async def load_settings_map(session_factory) -> dict[str, Any]:
    async with session_factory() as session:
        return await SettingsRepository(session).all()


def collector_factory_for(app_state) -> Any:
    """基于应用状态构造「实例行 → 采集器」工厂（密码解密 + 驱动构建）。"""

    def build(instance_row: dict[str, Any]) -> Any:
        password = app_state.cipher.decrypt(instance_row["password_enc"])
        return build_collector(
            instance_row["db_type"],
            InstanceConn(
                host=instance_row["host"],
                port=instance_row["port"],
                database=instance_row.get("database_name"),
                username=instance_row["username"],
                password=password,
            ),
            timeout_s=10.0,
            query_timeout_s=30.0,
        )

    return build


def schedule_diagnosis(
    app_state,
    report_id: int,
    instance_id: int,
    start: datetime,
    end: datetime,
    *,
    include_logs: bool = False,
):
    """把诊断任务注册到应用后台任务集合，便于测试等待。"""

    async def job() -> None:
        settings_map = await load_settings_map(app_state.session_factory)
        await run_diagnosis(
            app_state.storage.pool,
            app_state.storage,
            settings_map,
            report_id,
            instance_id,
            start,
            end,
            include_logs=include_logs,
            collector_factory=collector_factory_for(app_state) if include_logs else None,
        )

    task = asyncio.create_task(job())
    app_state.ai_tasks.add(task)
    task.add_done_callback(app_state.ai_tasks.discard)
    return task


def schedule_log_analysis(app_state, report_id: int, collect_id: int):
    """把日志分析任务注册到应用后台任务集合。"""

    async def job() -> None:
        settings_map = await load_settings_map(app_state.session_factory)
        await run_log_analysis(
            app_state.storage.pool, settings_map, report_id, collect_id
        )

    task = asyncio.create_task(job())
    app_state.ai_tasks.add(task)
    task.add_done_callback(app_state.ai_tasks.discard)
    return task
