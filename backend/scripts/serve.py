"""服务入口：读取 config.yaml → 启动自检 → 启动 HTTP 服务。

既用于单二进制（PyInstaller 入口），也用于普通源码方式启动：
    python -m scripts.serve            # 或 python scripts/serve.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uvicorn  # noqa: E402

from app.core.config_file import ConfigError, find_config_path, load_settings  # noqa: E402
from app.core.preflight import PreflightError, check_database  # noqa: E402
from app.core.version import APP_VERSION, version_text  # noqa: E402


def main() -> int:
    # 部署前置校验：不解压启动也能确认包的实际版本，防止把旧包当成新版部署。
    # 必须早于 app.main 的导入——该模块导入时会输出日志，混入版本输出会让脚本比对失败。
    if "--version" in sys.argv[1:]:
        print(version_text())
        return 0

    from app.main import create_app  # noqa: E402

    try:
        cfg = load_settings()
    except ConfigError as exc:
        print(f"[启动失败] {exc}", flush=True)
        return 2

    config_path = find_config_path()
    print(f"[版本] {version_text()}", flush=True)
    print(f"[配置] 使用 {config_path}" if config_path else "[配置] 未找到 config.yaml，使用环境变量/默认值")

    try:
        report = asyncio.run(check_database(cfg))
    except PreflightError as exc:
        print(f"[启动失败] {exc}", flush=True)
        return 2
    print(f"[自检] {report}", flush=True)

    app = create_app(cfg)
    print(
        f"[启动] AI 数据库智能运维平台 v{APP_VERSION}，监听 {cfg.listen_host}:{cfg.listen_port}"
        f"（本机访问 http://127.0.0.1:{cfg.listen_port}）",
        flush=True,
    )
    uvicorn.run(
        app,
        host=cfg.listen_host,
        port=cfg.listen_port,
        log_level="info",
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
