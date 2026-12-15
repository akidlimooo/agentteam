"""平台版本号：部署后通过 /api/health 核对实际运行的版本与提交。

- `APP_VERSION`：语义版本，随发布递增；
- `APP_COMMIT`：构建时由 deploy/build_binary.sh 写入 build_info.py 的具体提交，
  用于把二进制锁定到源码提交，防止"包是新的、代码是旧的"或"目标机跑的仍是旧目录"。
"""

from __future__ import annotations

APP_VERSION = "1.0.0"

try:  # 由构建脚本生成（不入库），源码直跑时为 unknown
    from app.core.build_info import BUILD_COMMIT as APP_COMMIT
except ImportError:  # pragma: no cover - 仅源码运行/测试环境
    APP_COMMIT = "unknown"


def version_text() -> str:
    """统一版本标识：`dbops-server <版本> (commit <提交>)`。"""
    return f"dbops-server {APP_VERSION} (commit {APP_COMMIT})"
