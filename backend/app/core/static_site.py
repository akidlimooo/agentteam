"""把前端构建产物（index.html + assets）挂到后端，实现单进程、单端口部署。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles


def mount_static_site(app: FastAPI, directory: str | Path) -> bool:
    """挂载静态站点；目录中没有 index.html 时返回 False（前后端分离开发模式）。"""
    root = Path(directory).resolve()
    index = root / "index.html"
    if not index.is_file():
        return False

    assets = root / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str):  # noqa: ANN202
        if full_path.startswith("api/"):
            return JSONResponse({"detail": "接口不存在"}, status_code=404)
        candidate = (root / full_path).resolve()
        # 已构建的静态资源直接返回；其余路径回退 index.html 交给前端路由
        if full_path and root in candidate.parents and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(index)

    return True


def resolve_static_dir(default: str | Path, configured: str | None = None) -> Path:
    return Path(configured) if configured else Path(default)
