"""1.2 T4：日志增量采集服务（位点 + 指纹去重、轮转、失败隔离）。"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import pytest

from app.collectors.base import LogFetchResult
from app.services import log_collector

pytestmark = pytest.mark.asyncio

_SPACE_RE = re.compile(r"\s+")


def _ts_line(ts: datetime, message: str = "历史告警") -> str:
    """构造可被测试解析器识别的日志行（首列为 ISO 时间）。"""
    return f"{ts.isoformat()} ERROR ORA-00600 {message}"


def _day_partition(day) -> str:
    return f"log_entries_p{day.strftime('%Y%m%d')}"


class FakeCollector:
    """返回预设结果的采集器；记录每次 max_lines 调用。"""

    def __init__(self, lines: list[str] | None = None, *, failure: LogFetchResult | None = None) -> None:
        self.lines = lines or []
        self.failure = failure
        self.calls: list[int] = []

    async def fetch_error_logs(self, max_lines: int = 500) -> LogFetchResult:
        self.calls.append(max_lines)
        if self.failure is not None:
            return self.failure
        return LogFetchResult.success(self.lines)


def _parse(db_type: str, line: str, fallback_ts: datetime) -> dict[str, Any]:
    """测试解析器：行格式 `2026-12-21T10:00:00+00:00 ERROR ORA-00600 内容`。"""
    parts = line.split(" ", 3)
    return {
        "ts": datetime.fromisoformat(parts[0]),
        "level": parts[1],
        "error_code": parts[2],
        "source": "alert",
        "message": parts[3],
        "raw": line,
    }


LINE_A = "2026-12-21T10:00:00+00:00 ERROR ORA-00600 内部错误 A"
LINE_B = "2026-12-21T10:00:05+00:00 WARN 08006 写入等待 B"
LINE_C = "2026-12-21T10:00:10+00:00 ERROR ORA-12170 连接超时 C"
LINE_D = "2026-12-21T10:00:15+00:00 ERROR ORA-04031 内存不足 D"
LINE_E = "2026-12-21T10:00:20+00:00 ERROR ORA-00060 死锁 E"


async def _instance(pool, name: str = "log-inst") -> dict[str, Any]:
    instance_id = int(
        await pool.fetchval(
            "INSERT INTO instances (name, db_type, host, port, username, password_enc) "
            "VALUES ($1, 'oracle', '127.0.0.1', 1521, 'system', 'enc') RETURNING id",
            name,
        )
    )
    return {"id": instance_id, "db_type": "oracle"}


async def _collect(pool, instance, collector) -> dict[str, Any]:
    return await log_collector.collect_instance(
        pool, instance, collector, max_lines=200, parser=_parse
    )


async def test_first_collect_inserts_all_and_advances_state(client):
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    collector = FakeCollector([LINE_A, LINE_B, LINE_C])

    result = await _collect(pool, instance, collector)

    assert result["status"] == "done"
    assert result["inserted"] == 3
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 3
    state = await pool.fetchrow(
        "SELECT last_ts, last_offset, last_fingerprint FROM log_collect_state WHERE instance_id = $1",
        instance["id"],
    )
    assert state["last_ts"].isoformat() == "2026-12-21T10:00:10+00:00"
    assert state["last_offset"] == 3
    assert state["last_fingerprint"]


async def test_second_collect_skips_existing(client):
    pool = client.app.state.storage.pool
    instance = await _instance(pool)

    await _collect(pool, instance, FakeCollector([LINE_A, LINE_B]))
    result = await _collect(pool, instance, FakeCollector([LINE_A, LINE_B]))

    assert result["inserted"] == 0
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 2


async def test_new_lines_only_inserted(client):
    pool = client.app.state.storage.pool
    instance = await _instance(pool)

    await _collect(pool, instance, FakeCollector([LINE_A, LINE_B]))
    result = await _collect(pool, instance, FakeCollector([LINE_A, LINE_B, LINE_C, LINE_D]))

    assert result["inserted"] == 2
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 4


async def test_rotation_does_not_duplicate(client):
    """日志轮转后返回内容与上次重叠：靠时间 + 指纹去重，不重复入库。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)

    await _collect(pool, instance, FakeCollector([LINE_A, LINE_B, LINE_C]))
    result = await _collect(pool, instance, FakeCollector([LINE_C, LINE_D, LINE_E]))

    assert result["inserted"] == 2
    messages = [
        row["message"]
        for row in await pool.fetch("SELECT message FROM log_entries ORDER BY ts")
    ]
    assert messages == [
        "内部错误 A",
        "写入等待 B",
        "连接超时 C",
        "内存不足 D",
        "死锁 E",
    ]


async def test_fetch_failure_isolated(client):
    pool = client.app.state.storage.pool
    instance = await _instance(pool)

    await _collect(pool, instance, FakeCollector([LINE_A]))
    failure = LogFetchResult.failure("permission", "权限不足：需授予 SELECT ON V$DIAG_ALERT_EXT")
    result = await _collect(pool, instance, FakeCollector(failure=failure))

    assert result["status"] == "failed"
    assert result["inserted"] == 0
    assert result["error_kind"] == "permission"
    run = await pool.fetchrow(
        "SELECT status, error_kind, error_message FROM log_collect_runs "
        "WHERE instance_id = $1 ORDER BY id DESC LIMIT 1",
        instance["id"],
    )
    assert run["status"] == "failed"
    assert run["error_kind"] == "permission"
    assert "权限不足" in run["error_message"]
    # 失败不改位点，也不影响已有数据
    state = await pool.fetchrow(
        "SELECT last_offset FROM log_collect_state WHERE instance_id = $1", instance["id"]
    )
    assert state["last_offset"] == 1
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 1


async def test_unparsed_line_uses_stable_fallback_ts(client):
    """无法解析时间的行使用上一次位点时间，重复采集不会重复入库。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)

    def parser_without_ts(db_type: str, line: str, fallback_ts: datetime) -> dict[str, Any]:
        return {"ts": None, "level": "UNKNOWN", "error_code": None, "source": "alert",
                "message": "无时间戳行", "raw": line}

    await log_collector.collect_instance(
        pool, instance, FakeCollector([LINE_A]), max_lines=200, parser=_parse
    )
    await log_collector.collect_instance(
        pool, instance, FakeCollector(["无时间戳行"]), max_lines=200, parser=parser_without_ts
    )
    second = await log_collector.collect_instance(
        pool, instance, FakeCollector(["无时间戳行"]), max_lines=200, parser=parser_without_ts
    )

    assert second["inserted"] == 0
    total = await pool.fetchval("SELECT count(*) FROM log_entries WHERE message = '无时间戳行'")
    assert total == 1


async def test_collect_masks_sensitive_text(client):
    """入库前按约定脱敏：IP → x.x.x.x，user=xxx → user=?，错误码保留。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    ts = datetime.now(timezone.utc).replace(microsecond=0)
    line = _ts_line(ts, "connect from 10.20.30.40 user=scott ORA-00600 alive")

    result = await _collect(pool, instance, FakeCollector([line]))

    assert result["status"] == "done" and result["inserted"] == 1
    message = await pool.fetchval("SELECT message FROM log_entries")
    raw = await pool.fetchval("SELECT raw FROM log_entries")
    for text in (message, raw):
        assert "10.20.30.40" not in text
        assert "x.x.x.x" in text
        assert "scott" not in text
        assert "ORA-00600" in text

    # 同一条日志再次采集不应因为脱敏而重复入库
    again = await _collect(pool, instance, FakeCollector([line]))
    assert again["inserted"] == 0


async def test_collect_creates_partition_for_older_rows(client):
    """回归生产 CheckViolationError：日志时间在几天前时自动补建对应日分区后入库。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    day = (datetime.now(timezone.utc) - timedelta(days=3)).date()
    await pool.execute(f"DROP TABLE IF EXISTS {_day_partition(day)}")
    log_collector._covered_days.discard(day)
    ts = datetime(day.year, day.month, day.day, 6, 50, 47, tzinfo=timezone.utc)

    result = await _collect(pool, instance, FakeCollector([_ts_line(ts)]))

    assert result["status"] == "done"
    assert result["inserted"] == 1
    assert await pool.fetchval("SELECT to_regclass($1)", _day_partition(day)) is not None
    stored = await pool.fetchval("SELECT ts FROM log_entries")
    assert stored == ts


async def test_collect_recovers_after_partition_dropped(client):
    """分区被保留策略删除后（进程内缓存过期），写入失败应补建分区并重试成功。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    day = datetime.now(timezone.utc).date()
    ts = datetime(day.year, day.month, day.day, 8, 0, 0, tzinfo=timezone.utc)
    line = _ts_line(ts)

    first = await _collect(pool, instance, FakeCollector([line]))
    assert first["status"] == "done" and first["inserted"] == 1

    await pool.execute(f"DROP TABLE {_day_partition(day)}")
    second = await _collect(pool, instance, FakeCollector([line]))

    assert second["status"] == "done"
    assert second["inserted"] == 1
    assert await pool.fetchval("SELECT to_regclass($1)", _day_partition(day)) is not None


async def test_collect_storage_failure_is_isolated(client, monkeypatch):
    """分区补建失败（DDL 异常）只标记本次采集失败，不向调用方抛异常。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    day = (datetime.now(timezone.utc) + timedelta(days=5)).date()
    log_collector._covered_days.discard(day)
    ts = datetime(day.year, day.month, day.day, 1, 0, 0, tzinfo=timezone.utc)

    async def boom(*args, **kwargs):
        raise RuntimeError("模拟 DDL 失败")

    monkeypatch.setattr(log_collector.partitions, "ensure_partitions_for_days", boom)
    result = await _collect(pool, instance, FakeCollector([_ts_line(ts)]))

    assert result["status"] == "failed"
    assert result["error_kind"] == "storage"
    assert "模拟 DDL 失败" in result["error_message"]
    run = await pool.fetchrow(
        "SELECT status, error_kind FROM log_collect_runs WHERE instance_id = $1 "
        "ORDER BY id DESC LIMIT 1",
        instance["id"],
    )
    assert run["status"] == "failed" and run["error_kind"] == "storage"
    state = await pool.fetchrow(
        "SELECT last_offset FROM log_collect_state WHERE instance_id = $1", instance["id"]
    )
    assert state["last_offset"] is None
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 0


async def test_collect_batch_across_many_days_only_inserts_retained(client):
    """一批日志跨 40 天时，只入库保留期（7 天）内的行，也不为过期日期补建分区。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    base = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    lines = [
        _ts_line(base - timedelta(days=offset), f"第{offset}天") for offset in range(40)
    ]
    expired_day = (base - timedelta(days=39)).date()
    await pool.execute(f"DROP TABLE IF EXISTS {_day_partition(expired_day)}")
    log_collector._covered_days.clear()

    result = await log_collector.collect_instance(
        pool, instance, FakeCollector(lines), max_lines=200, parser=_parse, now=base
    )

    assert result["status"] == "done"
    assert result["skipped_expired"] == 32
    assert result["inserted"] == 8
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 8
    assert await pool.fetchval("SELECT to_regclass($1)", _day_partition(expired_day)) is None


async def test_collect_skips_rows_older_than_retention(client):
    """超过日志保留期的历史行不入库，也不会补建马上会被清理的分区。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    day = (datetime.now(timezone.utc) - timedelta(days=40)).date()
    await pool.execute(f"DROP TABLE IF EXISTS {_day_partition(day)}")
    log_collector._covered_days.discard(day)
    ts = datetime(day.year, day.month, day.day, 6, 0, tzinfo=timezone.utc)

    result = await _collect(pool, instance, FakeCollector([_ts_line(ts)]))

    assert result["status"] == "done"
    assert result["inserted"] == 0
    assert result["skipped_expired"] == 1
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 0
    assert await pool.fetchval("SELECT to_regclass($1)", _day_partition(day)) is None


async def test_collect_respects_configured_log_retention(client):
    """log_retention_days 配置生效：保留 1 天时 3 天前的日志行不入库。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    await pool.execute(
        "INSERT INTO app_settings (key, value) VALUES ('log_retention_days', '1'::jsonb) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
    )
    day = (datetime.now(timezone.utc) - timedelta(days=3)).date()
    ts = datetime(day.year, day.month, day.day, 6, 0, tzinfo=timezone.utc)

    result = await _collect(pool, instance, FakeCollector([_ts_line(ts)]))

    assert result["status"] == "done"
    assert result["inserted"] == 0
    assert result["skipped_expired"] == 1


async def test_collect_normalizes_naive_ts_as_utc(client):
    """解析器返回无时区时间时按 UTC 解释并入库，不随本机时区漂移。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    day = datetime.now(timezone.utc).date()
    naive = datetime(day.year, day.month, day.day, 9, 30, 0)

    def naive_parser(db_type: str, line: str, fallback_ts: datetime) -> dict[str, Any]:
        return {
            "ts": naive,
            "level": "ERROR",
            "error_code": "ORA-00600",
            "source": "alert",
            "message": "无时区时间行",
            "raw": line,
        }

    result = await log_collector.collect_instance(
        pool, instance, FakeCollector(["x"]), max_lines=200, parser=naive_parser
    )

    assert result["status"] == "done"
    stored = await pool.fetchval("SELECT ts FROM log_entries")
    assert stored == naive.replace(tzinfo=timezone.utc)


# ---- 1.3 P0：采集 500 根因复现（修复前失败，P1 修复后转绿并保留为回归）----
async def test_repro_parser_exception_does_not_abort_collection(client):
    """单行解析抛异常不能中断整批采集（否则接口 500）：该行按原文入库为 UNKNOWN。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)

    def parser(db_type: str, line: str, fallback_ts: datetime) -> dict[str, Any]:
        if "坏行" in line:
            raise ValueError("无法解析该行")
        return _parse(db_type, line, fallback_ts)

    result = await log_collector.collect_instance(
        pool, instance, FakeCollector([LINE_A, "坏行"]), max_lines=200, parser=parser
    )

    assert result["status"] == "done"
    assert result["inserted"] == 2
    assert (
        await pool.fetchval(
            "SELECT level FROM log_entries WHERE message = '坏行'"
        )
        == "UNKNOWN"
    )


async def test_repro_parser_bad_ts_value_does_not_abort_collection(client):
    """解析器返回非法 ts（字符串）时按上一次位点时间兜底，不抛异常。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)

    def bad_ts_parser(db_type: str, line: str, fallback_ts: datetime) -> dict[str, Any]:
        return {
            "ts": "不是时间",
            "level": "ERROR",
            "error_code": None,
            "source": "alert",
            "message": "非法时间行",
            "raw": line,
        }

    result = await log_collector.collect_instance(
        pool, instance, FakeCollector(["x"]), max_lines=200, parser=bad_ts_parser
    )

    assert result["status"] == "done"
    assert result["inserted"] == 1


async def test_repro_close_error_does_not_escape(client):
    """采集器 close() 抛错（驱动已断开等）不影响采集结果，也不能冒泡成 500。"""

    class CloseFailCollector:
        def __init__(self) -> None:
            self.closed = False

        async def fetch_error_logs(self, max_lines: int = 500):
            return LogFetchResult.success([LINE_A])

        async def close(self) -> None:
            self.closed = True
            raise RuntimeError("close 失败")

    pool = client.app.state.storage.pool
    instance = await _instance(pool)

    result = await log_collector.collect_instance(
        pool, instance, CloseFailCollector(), max_lines=200, parser=_parse
    )

    assert result["status"] == "done"
    assert result["inserted"] == 1


async def test_failure_result_always_has_content_key(client):
    """失败结果必须带 content 字段（接口直接取用），避免 KeyError 变成 500。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    failure = LogFetchResult.failure("auth", "认证失败：用户名或密码错误")

    result = await _collect(pool, instance, FakeCollector(failure=failure))

    assert result["status"] == "failed"
    assert result["error_kind"] == "auth"
    assert result["error_message"] == "认证失败：用户名或密码错误"
    assert result["content"] == ""


# ---- 1.3 P2：边界加固（大日志量/并发/分区并发/动态超时）----
async def test_collect_batches_large_volume(client):
    """1 万行（桩）全部入库，验证分批入库不丢行。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    base = datetime.now(timezone.utc).replace(microsecond=0)
    lines = [
        f"{(base - timedelta(seconds=10000 - i)).isoformat()} ERROR ORA-00600 第{i}行"
        for i in range(10000)
    ]

    result = await log_collector.collect_instance(
        pool, instance, FakeCollector(lines), max_lines=10000, parser=_parse
    )

    assert result["status"] == "done"
    assert result["fetched"] == 10000
    assert result["inserted"] == 10000
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 10000


async def test_collect_batches_preserve_dedup(client):
    """分批入库后重复行仍不入库（ON CONFLICT 语义不变）。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    base = datetime.now(timezone.utc).replace(microsecond=0)
    lines = [
        f"{(base - timedelta(seconds=1200 - i)).isoformat()} ERROR ORA-00600 重复行{i}"
        for i in range(1200)
    ]

    first = await log_collector.collect_instance(
        pool, instance, FakeCollector(lines), max_lines=2000, parser=_parse
    )
    second = await log_collector.collect_instance(
        pool, instance, FakeCollector(lines), max_lines=2000, parser=_parse
    )

    assert first["inserted"] == 1200
    assert second["inserted"] == 0
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 1200


async def test_collect_concurrent_instances_isolated(client):
    """10 个实例并发采集，其中 1 个失败，其余 9 个正常入库。"""
    import asyncio

    pool = client.app.state.storage.pool
    instances = [await _instance(pool, f"并发实例{i}") for i in range(10)]
    base = datetime.now(timezone.utc).replace(microsecond=0)

    async def collect(index: int, instance: dict[str, Any]) -> dict[str, Any]:
        if index == 3:
            return await _collect(
                pool, instance, FakeCollector(failure=LogFetchResult.failure("network", "连接超时"))
            )
        line = f"{(base - timedelta(seconds=10 - index)).isoformat()} ERROR ORA-00600 实例{index}"
        return await _collect(pool, instance, FakeCollector([line]))

    results = await asyncio.gather(
        *(collect(index, instance) for index, instance in enumerate(instances))
    )

    assert sum(1 for r in results if r["status"] == "done") == 9
    assert sum(1 for r in results if r["status"] == "failed") == 1
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 9


async def test_collect_partition_dropped_during_insert_retries(client, monkeypatch):
    """分区在“补建后、写入前”被保留策略删除时，写入失败应自动补建并重试成功。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    day = (datetime.now(timezone.utc) + timedelta(days=2)).date()
    ts = datetime(day.year, day.month, day.day, 3, 0, tzinfo=timezone.utc)
    partition = _day_partition(day)
    log_collector._covered_days.discard(day)
    await pool.execute(f"DROP TABLE IF EXISTS {partition}")

    original = log_collector.partitions.ensure_partitions_for_days
    state = {"dropped": False}

    async def ensure_then_drop(pool_arg, table, days):
        created = await original(pool_arg, table, days)
        if not state["dropped"] and day in set(days):
            state["dropped"] = True
            # 模拟保留策略并发删除刚补建的分区（进程内缓存仍是“已存在”）
            await pool_arg.execute(f"DROP TABLE IF EXISTS {partition}")
        return created

    monkeypatch.setattr(
        log_collector.partitions, "ensure_partitions_for_days", ensure_then_drop
    )

    result = await _collect(pool, instance, FakeCollector([_ts_line(ts)]))

    assert state["dropped"] is True
    assert result["status"] == "done"
    assert result["inserted"] == 1
    assert await pool.fetchval("SELECT to_regclass($1)", partition) is not None


# ---- 1.4：采集行数（500/1000/5000 三档）----
async def _set_filter(pool, instance_id: int, *, lines: int) -> None:
    await log_collector.save_filter_config(pool, instance_id, lines=lines)


async def test_collect_uses_lines_filter(client):
    """配置 1000 行：未显式传 max_lines 时按配置拉取，入库 1000 行。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    base = datetime.now(timezone.utc).replace(microsecond=0)
    lines = [
        f"{(base - timedelta(milliseconds=2000 - i)).isoformat()} ERROR ORA-00600 第{i}行"
        for i in range(2000)
    ]
    await _set_filter(pool, instance["id"], lines=1000)

    collector = FakeCollector(lines)
    result = await log_collector.collect_instance(pool, instance, collector, parser=_parse)

    assert result["status"] == "done"
    assert collector.calls == [1000]
    assert result["fetched"] == 1000
    assert result["inserted"] == 1000
    assert await pool.fetchval("SELECT count(*) FROM log_entries") == 1000


async def test_manual_max_lines_overrides_config(client):
    """手动请求显式传 max_lines 时优先于实例配置。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    await _set_filter(pool, instance["id"], lines=1000)

    collector = FakeCollector([LINE_A])
    await log_collector.collect_instance(
        pool, instance, collector, max_lines=500, parser=_parse
    )

    assert collector.calls == [500]


async def test_collect_uses_lines_filter_when_config_is_not_preset(client):
    """库里残留非三档值（如 2000）时按 500 执行，采集不报错。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    await pool.execute(
        "INSERT INTO log_collect_state (instance_id, filter_lines) VALUES ($1, 2000) "
        "ON CONFLICT (instance_id) DO UPDATE SET filter_lines = 2000",
        instance["id"],
    )

    collector = FakeCollector([LINE_A])
    result = await log_collector.collect_instance(pool, instance, collector, parser=_parse)

    assert result["status"] == "done"
    assert collector.calls == [500]


# ---- 1.4 P5：采集批次归属（删除记录时可联动删日志）----
async def test_collect_entries_carry_collect_id(client):
    """入库行带上本次采集批次 ID，且与响应 collect_id 一致。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)

    result = await _collect(pool, instance, FakeCollector([LINE_A, LINE_B]))

    assert result["status"] == "done"
    assert result["collect_id"] is not None
    rows = await pool.fetch("SELECT log_collect_id FROM log_entries")
    assert {int(row["log_collect_id"]) for row in rows} == {int(result["collect_id"])}


async def test_collect_creates_record_with_done_status(client):
    """采集成功后 log_collects 记录为 done，行数等于入库行数。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)

    result = await _collect(pool, instance, FakeCollector([LINE_A, LINE_B]))

    row = await pool.fetchrow(
        "SELECT status, lines FROM log_collects WHERE id = $1", result["collect_id"]
    )
    assert row["status"] == "done"
    assert int(row["lines"]) == result["inserted"] == 2


async def test_collect_failure_updates_collect_record(client):
    """采集失败时 log_collects 记录改为 failed 且带可读原因。"""
    pool = client.app.state.storage.pool
    instance = await _instance(pool)
    collector = FakeCollector(
        failure=LogFetchResult.failure("permission", "权限不足：需授予读取告警日志的权限")
    )

    result = await _collect(pool, instance, collector)

    assert result["status"] == "failed"
    row = await pool.fetchrow(
        "SELECT status, lines, error_kind, error_message FROM log_collects WHERE id = $1",
        result["collect_id"],
    )
    assert row["status"] == "failed"
    assert int(row["lines"]) == 0
    assert row["error_kind"] == "permission"
    assert "权限不足" in row["error_message"]


