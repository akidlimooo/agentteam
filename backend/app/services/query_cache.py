"""v2.5：进程内查询缓存（TTL + LRU + 并发合并 + 前缀失效）。

设计约束（见 PRD2.5）：
- 单进程内存缓存，不引入 Redis；
- 每个键有 TTL，容量有上限（条目数 + 单条字节数），超限按 LRU 淘汰；
- 同一键的并发请求合并为一次加载，避免缓存击穿；
- 只缓存成功结果，不缓存异常；
- 键必须包含实例标识，禁止跨实例复用。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from typing import Any, Awaitable, Callable, TypeVar

T = TypeVar("T")

DEFAULT_MAX_ENTRIES = 256
DEFAULT_MAX_BYTES = 2 * 1024 * 1024

# key -> (过期时刻 monotonic, 估算字节数, 值)
_cache: "OrderedDict[str, tuple[float, int, Any]]" = OrderedDict()
_tasks: dict[str, asyncio.Task] = {}
_max_entries = DEFAULT_MAX_ENTRIES
_max_bytes = DEFAULT_MAX_BYTES


def _estimate_size(value: Any) -> int:
    try:
        return len(json.dumps(value, default=str, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError):
        return _max_bytes + 1


def _evict() -> None:
    while len(_cache) > _max_entries:
        _cache.popitem(last=False)
    total = sum(size for _, size, _ in _cache.values())
    while total > _max_bytes and _cache:
        _, _, _ = _cache.popitem(last=False)
        total = sum(size for _, size, _ in _cache.values())


async def get_or_load(
    key: str, loader: Callable[[], Awaitable[T]], ttl_s: float = 5.0
) -> T:
    """命中缓存直接返回；同键并发只执行一次 loader；失败不写缓存。"""
    now = time.monotonic()
    entry = _cache.get(key)
    if entry is not None:
        expires_at, size, value = entry
        if expires_at > now:
            _cache.move_to_end(key)
            return value  # type: ignore[return-value]
        _cache.pop(key, None)

    task = _tasks.get(key)
    if task is None:
        task = asyncio.ensure_future(loader())
        _tasks[key] = task

        def _cleanup(done: asyncio.Task) -> None:
            if _tasks.get(key) is done:
                _tasks.pop(key, None)

        task.add_done_callback(_cleanup)

    value = await asyncio.shield(task)
    if ttl_s > 0:
        size = _estimate_size(value)
        if size <= _max_bytes:
            _cache[key] = (time.monotonic() + ttl_s, size, value)
            _cache.move_to_end(key)
            _evict()
    return value


def invalidate(prefix: str | None = None) -> None:
    """按 key 前缀失效；不传前缀则清空全部缓存。"""
    if prefix is None:
        _cache.clear()
        return
    for key in [key for key in _cache if key.startswith(prefix)]:
        _cache.pop(key, None)


def stats() -> dict[str, int]:
    return {
        "entries": len(_cache),
        "bytes": sum(size for _, size, _ in _cache.values()),
        "inflight": len(_tasks),
    }


def configure(max_entries: int = DEFAULT_MAX_ENTRIES, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
    """调整容量上限（测试与容量评估使用）。"""
    global _max_entries, _max_bytes
    _max_entries = max(1, max_entries)
    _max_bytes = max(1, max_bytes)
    _evict()


def clear() -> None:
    """清空缓存与并发记录（测试隔离、退出登录等场景）。"""
    _cache.clear()
    _tasks.clear()
