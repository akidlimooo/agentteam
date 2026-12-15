# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：单文件可执行程序 dbops-server（Linux x86_64）。"""

import os

from PyInstaller.utils.hooks import collect_submodules

datas = []
# 前端构建产物（构建脚本会先执行 vite build 并复制到 app/static）
if os.path.isdir("app/static"):
    datas.append(("app/static", "app/static"))

hiddenimports = [
    # 驱动（运行期按实例类型动态选择）
    "asyncpg",
    "asyncpg.protocol.protocol",
    "sqlalchemy.dialects.postgresql.asyncpg",
    "pymssql",
    "oracledb",
    "aiomysql",
    "pymysql",
    # uvicorn 以字符串方式加载协议实现
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan.on",
]
hiddenimports += collect_submodules("app")
hiddenimports += collect_submodules("uvicorn")
# oracledb 2.4 的 thin 实现是编译扩展，运行期在 C 层动态 import
# cryptography 的多个子模块（aead/modes/padding/hmac/hashes 等）。
# 只靠应用静态引用会漏包，表现为 DPY-3016「cryptography package is not installed」。
hiddenimports += collect_submodules("cryptography")
hiddenimports += collect_submodules("oracledb")

a = Analysis(
    ["scripts/serve.py"],
    pathex=["."],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "tests", "tkinter", "unittest.mock"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="dbops-server",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
)
