"""备份与恢复：一键导出 tar.gz（配置+汇总+AI 报告+账户，明细可选）与一键导入。"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import tarfile
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import asyncpg

MANIFEST_NAME = "manifest.json"
CONFIG_TABLES = ("instances", "instance_status", "app_settings")
DATA_TABLES = ("wait_summary", "metric_summary", "ai_reports", "users")
DETAIL_TABLES = ("session_snapshots", "wait_events", "metrics", "sql_text")
# v2.6：单表分批读取行数，批间让出事件循环
BATCH_ROWS = 5000


def _json_default(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _write_tarball(path: Path, source_dir: Path) -> None:
    with tarfile.open(path, "w:gz") as tar:
        for file in sorted(source_dir.iterdir()):
            tar.add(file, arcname=file.name)


def _dump_batch(batch: list[dict[str, Any]]) -> str:
    """把一批行序列化为 JSON 数组内部的片段（行之间以逗号分隔）。"""
    return ",".join(
        json.dumps(row, ensure_ascii=False, default=_json_default) for row in batch
    )


async def iter_table_batches(
    conn: asyncpg.Connection, table: str, batch_rows: int = BATCH_ROWS
):
    """按批读取整表，批间让出事件循环；任何时刻内存中最多保留一批行。"""
    async with conn.transaction():
        cursor = await conn.cursor(f"SELECT * FROM {table}")
        while True:
            batch = await cursor.fetch(batch_rows)
            if not batch:
                break
            yield [dict(row) for row in batch]
            await asyncio.sleep(0)


async def stream_table_to_file(
    conn: asyncpg.Connection, table: str, path: Path, batch_rows: int = BATCH_ROWS
) -> int:
    """逐批把整表写成合法 JSON 数组文件，返回写入行数。"""
    handle = await asyncio.to_thread(path.open, "w", encoding="utf-8")
    count = 0
    try:
        await asyncio.to_thread(handle.write, "[")
        first = True
        async for batch in iter_table_batches(conn, table, batch_rows):
            text = await asyncio.to_thread(_dump_batch, batch)
            if not first:
                text = "," + text
            await asyncio.to_thread(handle.write, text)
            first = False
            count += len(batch)
        await asyncio.to_thread(handle.write, "]")
    finally:
        await asyncio.to_thread(handle.close)
    return count


async def build_backup(
    pool: asyncpg.Pool,
    target_dir: Path,
    include_detail: bool = False,
    filename: str | None = None,
) -> dict[str, Any]:
    target_dir.mkdir(parents=True, exist_ok=True)
    name = filename or f"dbops-backup-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.tar.gz"
    path = target_dir / name
    # 先写临时文件，成功后再原子重命名，避免中断留下半成品备份包
    part_path = target_dir / f"{name}.part"
    tables = CONFIG_TABLES + DATA_TABLES + (DETAIL_TABLES if include_detail else ())
    manifest: dict[str, Any] = {
        "version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "includes_detail": include_detail,
        "tables": {},
    }

    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            conn = await pool.acquire()
            try:
                for table in tables:
                    # 流式导出：逐批读取并写盘，内存占用不随表行数线性增长
                    manifest["tables"][table] = await stream_table_to_file(
                        conn, table, tmp_path / f"{table}.json"
                    )
            finally:
                await pool.release(conn)
            await asyncio.to_thread(
                (tmp_path / MANIFEST_NAME).write_text,
                json.dumps(manifest, ensure_ascii=False, indent=2),
                "utf-8",
            )
            # 打包同样在线程中执行，避免 tar.gz 压缩阻塞事件循环
            await asyncio.to_thread(_write_tarball, part_path, tmp_path)
        await asyncio.to_thread(part_path.replace, path)
    except BaseException:
        # 异常或任务被取消：清理半成品，不留下不可用的备份文件
        with contextlib.suppress(OSError):
            part_path.unlink(missing_ok=True)
        raise

    return {
        "filename": name,
        "path": str(path),
        "size_bytes": path.stat().st_size,
        "manifest": manifest,
    }


def read_manifest(archive: Path) -> dict[str, Any]:
    with tarfile.open(archive, "r:gz") as tar:
        member = tar.getmember(MANIFEST_NAME)
        fileobj = tar.extractfile(member)
        if fileobj is None:
            raise ValueError("备份包缺少 manifest.json")
        return json.loads(fileobj.read().decode("utf-8"))


async def restore_backup(
    pool: asyncpg.Pool, archive: Path, overwrite: bool = False
) -> dict[str, Any]:
    """恢复备份。默认合并式（不清空既有明细表）。"""
    manifest = read_manifest(archive)
    inserted: dict[str, int] = {}
    with tarfile.open(archive, "r:gz") as tar:
        for table in CONFIG_TABLES + DATA_TABLES + DETAIL_TABLES:
            member_name = f"{table}.json"
            try:
                member = tar.getmember(member_name)
            except KeyError:
                continue
            fileobj = tar.extractfile(member)
            if fileobj is None:
                continue
            rows = json.loads(fileobj.read().decode("utf-8"))
            if not rows:
                inserted[table] = 0
                continue
            if overwrite and table in CONFIG_TABLES + DATA_TABLES:
                await pool.execute(f"DELETE FROM {table}")
            inserted[table] = await _insert_rows(pool, table, rows)
    return {"manifest": manifest, "inserted": inserted}


async def _insert_rows(pool: asyncpg.Pool, table: str, rows: list[dict[str, Any]]) -> int:
    columns = list(rows[0].keys())
    conflict = ""
    if table == "instances":
        conflict = "ON CONFLICT (name) DO NOTHING"
    elif table == "app_settings":
        conflict = "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
    elif table == "instance_status":
        conflict = "ON CONFLICT (instance_id) DO NOTHING"
    elif table == "users":
        conflict = "ON CONFLICT (username) DO NOTHING"
    elif table in ("wait_summary", "metric_summary", "session_snapshots", "wait_events", "metrics"):
        conflict = "ON CONFLICT DO NOTHING"
    elif table == "sql_text":
        conflict = "ON CONFLICT (hash) DO NOTHING"

    placeholders = ", ".join(f"${i + 1}" for i in range(len(columns)))
    sql = (
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders}) {conflict}"
    )
    count = 0
    for row in rows:
        try:
            await pool.execute(sql, *[_coerce(row[c]) for c in columns])
            count += 1
        except Exception:  # noqa: BLE001 - 单行失败不影响整体恢复
            continue
    return count


def _coerce(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return value
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return value


async def verify_instances(
    pool: asyncpg.Pool, cipher: Any, timeout_s: float = 2.0
) -> list[dict[str, Any]]:
    """恢复后连通性校验清单。"""
    from app.collectors.base import InstanceConn
    from app.collectors.registry import build_collector

    rows = await pool.fetch("SELECT * FROM instances ORDER BY id")
    results: list[dict[str, Any]] = []
    for row in rows:
        connector: Any = None
        try:
            password = cipher.decrypt(row["password_enc"])
        except Exception:  # noqa: BLE001 - 密钥不匹配时直接标记失败
            results.append(
                {
                    "instance_id": int(row["id"]),
                    "name": row["name"],
                    "ok": False,
                    "message": "凭据解密失败：密钥文件与备份不匹配",
                }
            )
            continue
        try:
            connector = build_collector(
                row["db_type"],
                InstanceConn(
                    host=row["host"],
                    port=int(row["port"]),
                    database=row["database_name"],
                    username=row["username"],
                    password=password,
                ),
                timeout_s,
            )
            info = await connector.test_connection()
            results.append(
                {
                    "instance_id": int(row["id"]),
                    "name": row["name"],
                    "ok": info.ok,
                    "message": info.message,
                    "version": info.version,
                }
            )
        finally:
            if connector is not None:
                try:
                    await connector.close()
                except Exception:  # noqa: BLE001
                    pass
    return results


def prune_backups(backup_dir: Path, keep: int) -> list[str]:
    files = sorted(backup_dir.glob("dbops-backup-*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
    removed: list[str] = []
    for file in files[keep:]:
        try:
            file.unlink()
            removed.append(file.name)
        except OSError:
            continue
    return removed


def stream_bytes(path: Path) -> bytes:
    return path.read_bytes()


def buffer_stream(data: bytes) -> io.BytesIO:
    return io.BytesIO(data)
