"""1.2 T4：日志增量采集服务。

要点：
- 位点（last_ts/last_offset）+ 行指纹双重判重，轮转/截断后重复读取不会重复入库；
- 无法解析时间的行沿用上一次位点时间，保证重复采集时指纹稳定；
- 入库前按日志行的实际时间补建日分区：告警日志常包含数天甚至数十天前的行，
  缺少对应日分区时 INSERT 会抛 CheckViolationError（生产采集接口 500 的根因）；
- 入库失败（分区异常、磁盘/权限等）只把本次采集标记为 failed，不再把异常抛给接口；
- 失败只写采集记录并保留原值点，不影响其它实例。
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

import asyncpg

from app.collectors.base import (
    LOG_MAX_LINES,
    classify_log_error,
    driver_detail,
    sanitize_log_text,
)
from app.services import masking, partitions, retention

logger = logging.getLogger(__name__)

_SPACE_RE = re.compile(r"\s+")

# 1.3：大日志量分批入库（每批 500 行），避免上万次数据库往返
INSERT_BATCH_SIZE = 500

# 1.4：采集筛选只剩「行数」一种口径（500/1000/5000 三档，默认 500）
FILTER_LINES_DEFAULT = 500
FILTER_LINE_OPTIONS = (500, 1000, 5000)

# 进程内已确认存在的 log_entries 日分区；分区被保留策略删除后由写入失败重试自动修正
_covered_days: set[date] = set()

Parser = Callable[[str, str, datetime], dict[str, Any]]


def normalize_message(text: str) -> str:
    """归一化日志文本：去首尾空白、压缩连续空白，避免同一行因排版差异重复入库。"""
    return _SPACE_RE.sub(" ", (text or "").strip())


def line_fingerprint(instance_id: int, ts: datetime, message: str) -> str:
    """行指纹：实例 + 时间 + 归一化文本，截断为 32 位十六进制。"""
    material = f"{instance_id}|{ts.astimezone(timezone.utc).isoformat()}|{normalize_message(message)}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def _default_parser() -> Parser:
    from app.services import log_parser

    return log_parser.parse_line


async def _load_state(pool: Any, instance_id: int) -> dict[str, Any]:
    """读取位点；不存在时按默认值（关闭采集）创建。"""
    await pool.execute(
        "INSERT INTO log_collect_state (instance_id) VALUES ($1) ON CONFLICT DO NOTHING",
        instance_id,
    )
    return dict(
        await pool.fetchrow(
            "SELECT enabled, interval_seconds, last_ts, last_offset, last_fingerprint "
            "FROM log_collect_state WHERE instance_id = $1",
            instance_id,
        )
    )


def _utc(ts: datetime) -> datetime:
    """统一为 UTC 时区的 datetime；无时区信息按 UTC 解释（避免按本机时区换算）。"""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


async def log_retention_days(pool: Any) -> int:
    """读取日志保留天数配置（默认 7 天，限制 1~30 天）。"""
    raw = await pool.fetchval(
        "SELECT value FROM app_settings WHERE key = 'log_retention_days'"
    )
    if raw is None:
        return retention.LOG_RETENTION_DEFAULT_DAYS
    try:
        return retention.clamp_log_days(int(raw))
    except (TypeError, ValueError):
        return retention.LOG_RETENTION_DEFAULT_DAYS


def clamp_filter_lines(value: Any) -> int:
    """行数只允许 500/1000/5000 三档；其它值（含 1.3 的 100 与自定义）回落默认 500。"""
    try:
        lines = int(value)
    except (TypeError, ValueError):
        return FILTER_LINES_DEFAULT
    return lines if lines in FILTER_LINE_OPTIONS else FILTER_LINES_DEFAULT


async def load_filter_config(pool: Any, instance_id: int) -> dict[str, Any]:
    """读取实例采集行数配置；未配置时按默认 500 行返回（升级兼容）。"""
    await pool.execute(
        "INSERT INTO log_collect_state (instance_id) VALUES ($1) ON CONFLICT DO NOTHING",
        instance_id,
    )
    raw_lines = await pool.fetchval(
        "SELECT filter_lines FROM log_collect_state WHERE instance_id = $1",
        instance_id,
    )
    lines = clamp_filter_lines(raw_lines)
    if raw_lines is not None and lines != raw_lines:
        logger.warning(
            "实例 %s 采集行数 %s 不在 500/1000/5000 三档内，本次按 %s 执行",
            instance_id,
            raw_lines,
            lines,
        )
    return {"lines": lines}


async def save_filter_config(pool: Any, instance_id: int, *, lines: int | None = None) -> None:
    """保存采集行数：只接受 500/1000/5000，其它值回落默认 500。"""
    await pool.execute(
        "INSERT INTO log_collect_state (instance_id) VALUES ($1) ON CONFLICT DO NOTHING",
        instance_id,
    )
    await pool.execute(
        "UPDATE log_collect_state SET filter_lines = $2, updated_at = now() "
        "WHERE instance_id = $1",
        instance_id,
        clamp_filter_lines(lines),
    )


async def reset_filter_config(pool: Any, instance_id: int) -> None:
    """恢复默认：采集行数回到 500。"""
    await pool.execute(
        "INSERT INTO log_collect_state (instance_id) VALUES ($1) ON CONFLICT DO NOTHING",
        instance_id,
    )
    await pool.execute(
        "UPDATE log_collect_state SET filter_lines = $2, updated_at = now() "
        "WHERE instance_id = $1",
        instance_id,
        FILTER_LINES_DEFAULT,
    )


async def _ensure_entry_partitions(pool: Any, entries: list[dict[str, Any]]) -> None:
    """按本批日志行的时间补建 log_entries 日分区（进程内缓存已确认的日期）。

    入库前已过滤超过保留期的行，因此这里的天数天然被 `log_retention_days`（1~30）限定。
    """
    days = {_utc(entry["ts"]).date() for entry in entries}
    missing = days - _covered_days
    if not missing:
        return
    await partitions.ensure_partitions_for_days(pool, "log_entries", missing)
    _covered_days.update(missing)


async def _insert_entries(
    pool: Any, instance_id: int, entries: list[dict[str, Any]], collect_id: int
) -> int:
    """分批多值插入（每批 500 行），用 RETURNING 精确统计真正新增的行数。

    逐行插入在 10000 行时会产生 1 万次往返；多值插入把往返压到 20 次，
    并保持 ``ON CONFLICT DO NOTHING`` 的去重语义。每行写入本次采集批次 ``log_collect_id``。
    """
    inserted = 0
    for start in range(0, len(entries), INSERT_BATCH_SIZE):
        batch = entries[start : start + INSERT_BATCH_SIZE]
        placeholders: list[str] = []
        args: list[Any] = []
        for index, entry in enumerate(batch):
            base = index * 9
            placeholders.append(
                "(" + ", ".join(f"${base + offset}" for offset in range(1, 10)) + ")"
            )
            args.extend(
                [
                    instance_id,
                    collect_id,
                    entry["ts"],
                    entry["level"],
                    entry["error_code"],
                    entry["source"],
                    entry["message"],
                    entry["raw"],
                    entry["fingerprint"],
                ]
            )
        rows = await pool.fetch(
            "INSERT INTO log_entries "
            "(instance_id, log_collect_id, ts, level, error_code, source, message, raw, fingerprint) "
            f"VALUES {', '.join(placeholders)} "
            "ON CONFLICT (instance_id, ts, fingerprint) DO NOTHING RETURNING 1",
            *args,
        )
        inserted += len(rows)
    return inserted


async def _insert_with_partitions(
    pool: Any, instance_id: int, entries: list[dict[str, Any]], collect_id: int
) -> int:
    """补建分区后写入；分区恰好被保留策略删除时清空缓存补建并重试一次。"""
    await _ensure_entry_partitions(pool, entries)
    try:
        return await _insert_entries(pool, instance_id, entries, collect_id)
    except asyncpg.exceptions.CheckViolationError:
        _covered_days.clear()
        await _ensure_entry_partitions(pool, entries)
        return await _insert_entries(pool, instance_id, entries, collect_id)


async def _fail_run(
    pool: Any,
    run_id: Any,
    instance_id: int,
    error_kind: str | None,
    error_message: str | None,
    *,
    fetched: int = 0,
    content: str = "",
    collect_id: Any = None,
    detail: str = "",
) -> dict[str, Any]:
    """把本次采集标记为失败并返回结构化结果（异常不冒泡到接口）。"""
    message = (error_message or "采集失败")[:300]
    # 1.4.1：分类文案后追加驱动原始错误（ORA-/DPI- 编号），便于定位「连接超时」的真实原因
    if detail:
        message = f"{message}（原始错误：{detail}）"
    message = message[:500]
    await pool.execute(
        "UPDATE log_collect_runs SET finished_at = now(), status = 'failed', lines = 0, "
        "error_kind = $2, error_message = $3 WHERE id = $1",
        run_id,
        error_kind,
        message,
    )
    if collect_id is not None:
        # 1.4：采集记录先落库（status=running），失败时同步改为 failed，页面能看到失败原因
        await pool.execute(
            "UPDATE log_collects SET status = 'failed', lines = $2, content = $3, "
            "error_kind = $4, error_message = $5 WHERE id = $1",
            collect_id,
            fetched,
            sanitize_log_text(content),
            error_kind,
            message,
        )
    logger.warning("实例 %s 采集失败(%s): %s", instance_id, error_kind, message)
    return {
        "status": "failed",
        "inserted": 0,
        "fetched": fetched,
        "error_kind": error_kind,
        "error_message": message,
        "content": sanitize_log_text(content),
        "collect_id": int(collect_id) if collect_id is not None else None,
        "run_id": int(run_id) if run_id is not None else None,
    }


def build_failure_result(
    error_kind: str | None, error_message: str | None, *, content: str = ""
) -> dict[str, Any]:
    """接口层兜底用：把任意异常转成与 `collect_instance` 一致的结构化失败。"""
    return {
        "status": "failed",
        "inserted": 0,
        "fetched": 0,
        "error_kind": error_kind or "unknown",
        "error_message": (error_message or "采集失败")[:500],
        "content": sanitize_log_text(content),
        "collect_id": None,
        "run_id": None,
    }


async def _storage_failure(
    pool: Any,
    run_id: Any,
    instance_id: int,
    *,
    fetched: int,
    content: str,
    exc: BaseException,
    collect_id: Any = None,
) -> dict[str, Any]:
    """入库失败：标记本次采集失败并返回结构化结果，异常不再冒泡到接口。"""
    message = f"日志入库失败（{type(exc).__name__}）：{exc}"[:500]
    logger.warning("日志入库失败 instance=%s: %s", instance_id, message)
    return await _fail_run(
        pool,
        run_id,
        instance_id,
        "storage",
        message,
        fetched=fetched,
        content=content,
        collect_id=collect_id,
    )


def _build_entries(
    parse: Parser,
    db_type: str,
    lines: list[str],
    fallback_ts: datetime,
    instance_id: int,
    cutoff: datetime,
) -> tuple[list[dict[str, Any]], int]:
    """逐行解析 → 脱敏 → 指纹；单行异常只降级该行，不中断整批采集。

    返回 (入库条目, 超保留期跳过数)。
    """
    entries: list[dict[str, Any]] = []
    seen: set[tuple[datetime, str]] = set()
    skipped_expired = 0
    for raw_line in lines:
        line = sanitize_log_text(raw_line)
        try:
            parsed = parse(db_type, line, fallback_ts) or {}
        except Exception as exc:  # noqa: BLE001 - 单行解析失败按原文入库，不丢数据
            logger.warning("日志行解析失败 instance=%s: %s（按原文入库）", instance_id, exc)
            parsed = {"level": "UNKNOWN", "message": line, "raw": line}
        try:
            ts = _utc(parsed.get("ts") or fallback_ts)
        except Exception:  # noqa: BLE001 - 非法时间（如字符串）按上一次位点时间兜底
            ts = _utc(fallback_ts)
        if ts < cutoff:
            # 超过保留期的历史日志不再入库：避免补建马上会被清理策略删除的分区
            skipped_expired += 1
            continue
        try:
            message = masking.mask_text(str(parsed.get("message") or line))
            raw_text = masking.mask_text(str(parsed.get("raw") or line))
        except Exception:  # noqa: BLE001 - 脱敏异常时保留原文，不中断采集
            message, raw_text = line, line
        message = sanitize_log_text(message)
        raw_text = sanitize_log_text(raw_text)
        fingerprint = line_fingerprint(instance_id, ts, message)
        if (ts, fingerprint) in seen:
            continue
        seen.add((ts, fingerprint))
        entries.append(
            {
                "ts": ts,
                "level": parsed.get("level") or "UNKNOWN",
                "error_code": parsed.get("error_code"),
                "source": parsed.get("source") or "log",
                "message": message,
                "raw": raw_text,
                "fingerprint": fingerprint,
            }
        )
    return entries, skipped_expired


async def collect_instance(
    pool: Any,
    instance: dict[str, Any],
    collector: Any,
    *,
    max_lines: int | None = None,
    now: datetime | None = None,
    parser: Parser | None = None,
) -> dict[str, Any]:
    """采集单个实例的 alert/error 日志并增量入库，返回本次采集摘要。

    取数口径（1.4）：显式传 ``max_lines``（手动接口）以请求为准，
    否则按实例配置的行数拉取（默认 500）。

    除平台库整体不可用外，本函数不向上抛异常：采集器异常、单行解析异常、
    入库异常都转换为结构化失败（status=failed + error_kind）。
    """
    instance_id = int(instance["id"])
    db_type = str(instance.get("db_type") or "")
    parse = parser or _default_parser()
    started = now or datetime.now(timezone.utc)

    state = await _load_state(pool, instance_id)
    fallback_ts = _utc(state["last_ts"]) if state["last_ts"] else _utc(started)
    config = await load_filter_config(pool, instance_id)

    if max_lines is not None:
        limit = max(1, min(int(max_lines), LOG_MAX_LINES))
    else:
        limit = clamp_filter_lines(config["lines"])

    run_id = await pool.fetchval(
        "INSERT INTO log_collect_runs (instance_id, started_at, status) "
        "VALUES ($1, $2, 'running') RETURNING id",
        instance_id,
        started,
    )
    # 1.4：采集记录先落库（running），日志行写入时带上该批次 ID，便于删除记录时联动删除
    try:
        collect_row = await pool.fetchrow(
            "INSERT INTO log_collects (instance_id, status, lines, content) "
            "VALUES ($1, 'running', 0, '') RETURNING id",
            instance_id,
        )
    except Exception as exc:  # noqa: BLE001 - 记录写入失败同样返回结构化失败
        logger.exception("实例 %s 采集记录写入失败: %s", instance_id, exc)
        await _fail_run(
            pool,
            run_id,
            instance_id,
            "storage",
            f"采集记录写入失败（{type(exc).__name__}）：{exc}",
        )
        return build_failure_result(
            "storage", f"采集记录写入失败（{type(exc).__name__}）：{exc}"
        )
    collect_id = int(collect_row["id"])

    try:
        result = await collector.fetch_error_logs(limit)
    except Exception as exc:  # noqa: BLE001 - 采集器未捕获异常必须转成可读失败
        kind, message = classify_log_error(db_type, exc)
        logger.warning(
            "实例 %s 采集器异常(%s): %s", instance_id, type(exc).__name__, exc
        )
        return await _fail_run(
            pool,
            run_id,
            instance_id,
            kind,
            message,
            collect_id=collect_id,
            detail=driver_detail(exc),
        )

    if not result.ok:
        return await _fail_run(
            pool,
            run_id,
            instance_id,
            result.error_kind,
            result.message,
            fetched=0,
            content="",
            collect_id=collect_id,
            detail=getattr(result, "detail", ""),
        )

    lines = [line for line in (result.content or "").splitlines() if line.strip()]
    if len(lines) > limit:
        # 采集器返回超过请求上限时只保留尾部，保证「实际拉取行数」与配置一致
        lines = lines[-limit:]
    retention_days = await log_retention_days(pool)
    cutoff = _utc(started) - timedelta(days=retention_days)
    try:
        entries, skipped_expired = _build_entries(
            parse, db_type, lines, fallback_ts, instance_id, cutoff
        )
    except Exception as exc:  # noqa: BLE001 - 预处理整体异常同样转结构化失败
        return await _fail_run(
            pool,
            run_id,
            instance_id,
            "unknown",
            f"日志预处理失败（{type(exc).__name__}）：{exc}",
            fetched=len(lines),
            content=result.content or "",
            collect_id=collect_id,
        )

    try:
        inserted = await _insert_with_partitions(pool, instance_id, entries, collect_id)
    except Exception as exc:  # noqa: BLE001 - 入库失败要转成结构化失败，不能 500
        return await _storage_failure(
            pool,
            run_id,
            instance_id,
            fetched=len(lines),
            content=result.content or "",
            exc=exc,
            collect_id=collect_id,
        )

    last_ts = max((entry["ts"] for entry in entries), default=state["last_ts"])
    last_offset = len(lines) if lines else state["last_offset"]
    last_fingerprint = entries[-1]["fingerprint"] if entries else state["last_fingerprint"]
    await pool.execute(
        "UPDATE log_collect_state SET last_ts = $2, last_offset = $3, last_fingerprint = $4, "
        "last_collected_at = now(), updated_at = now() WHERE instance_id = $1",
        instance_id,
        last_ts,
        last_offset,
        last_fingerprint,
    )
    await pool.execute(
        "UPDATE log_collect_runs SET finished_at = now(), status = 'done', lines = $2 WHERE id = $1",
        run_id,
        inserted,
    )
    await pool.execute(
        "UPDATE log_collects SET status = 'done', lines = $2, content = $3, "
        "error_kind = NULL, error_message = NULL WHERE id = $1",
        collect_id,
        inserted,
        sanitize_log_text(result.content or ""),
    )
    return {
        "status": "done",
        "inserted": inserted,
        "fetched": len(lines),
        "skipped_expired": skipped_expired,
        "error_kind": None,
        "error_message": None,
        "content": sanitize_log_text(result.content or ""),
        "collect_id": collect_id,
        "run_id": int(run_id),
    }


async def list_enabled_instances(pool: Any) -> list[dict[str, Any]]:
    """返回开启日志采集的实例（含连接信息、采集间隔与上次采集时间）。"""
    rows = await pool.fetch(
        "SELECT i.id, i.db_type, i.host, i.port, i.database_name, i.username, i.password_enc, "
        "s.interval_seconds, s.last_collected_at "
        "FROM log_collect_state s JOIN instances i ON i.id = s.instance_id "
        "WHERE s.enabled = TRUE AND i.enabled = TRUE ORDER BY i.id"
    )
    return [dict(row) for row in rows]
