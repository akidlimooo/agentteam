"""统一日志配置；日志中禁止出现明文凭据。

v2.7：日志经 QueueHandler 异步写出——写端阻塞或队列满时只丢日志，不阻塞事件循环；
systemd 环境下 stdout 已被 journald 捕获，不再重复挂 SysLogHandler（避免重复日志）。
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import logging.handlers
import os
import queue
import sys

from app.core.syslog import build_syslog_handler

QUEUE_SIZE = 10000

_queue: queue.Queue | None = None
_listener: logging.handlers.QueueListener | None = None


class DropQueueHandler(logging.handlers.QueueHandler):
    """队列满时静默丢弃，不触发 handleError 打印堆栈（避免日志端卡住业务线程）。"""

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            pass


def _build_handlers() -> list[logging.Handler]:
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s | %(message)s"))
    handlers: list[logging.Handler] = [stream]
    # systemd 已把 stdout 写入 journald，再挂 syslog 会重复且可能阻塞事件循环
    if not os.environ.get("INVOCATION_ID"):
        syslog_handler = build_syslog_handler()
        if syslog_handler is not None:
            handlers.append(syslog_handler)
    return handlers


def stop_logging() -> None:
    """停止日志监听线程，供应用退出与测试清理。"""
    global _listener, _queue
    listener, _listener = _listener, None
    if listener is not None:
        try:
            listener.stop()
        except queue.Full:
            # 队列已满时先丢弃积压，再投递结束哨兵，保证线程能退出
            with contextlib.suppress(Exception):
                while True:
                    listener.queue.get_nowait()
            with contextlib.suppress(Exception):
                listener.stop()
    root = logging.getLogger()
    for handler in list(root.handlers):
        if isinstance(handler, logging.handlers.QueueHandler):
            root.removeHandler(handler)
    _queue = None


def configure_logging(level: int = logging.INFO, queue_size: int = QUEUE_SIZE) -> None:
    global _listener, _queue
    root = logging.getLogger()
    stop_logging()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    _queue = queue.Queue(maxsize=queue_size)
    _listener = logging.handlers.QueueListener(
        _queue, *_build_handlers(), respect_handler_level=True
    )
    _listener.start()
    root.addHandler(DropQueueHandler(_queue))
    root.setLevel(level)
    logging.getLogger("aiosqlite").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)


atexit.register(stop_logging)
