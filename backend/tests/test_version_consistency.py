"""版本一致性守卫：防止只改一处版本号或打出名不副实的安装包。

对应事故：V3 代码未提交，构建机按 V2 源码出包，部署后仍是 2.0.0。
这些断言在版本号不同步、打包脚本默认值与代码不一致时立即失败。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from app.core.version import APP_VERSION

ROOT = Path(__file__).resolve().parents[2]


def test_backend_and_frontend_versions_match():
    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((ROOT / "frontend" / "package-lock.json").read_text(encoding="utf-8"))
    assert package["version"] == APP_VERSION, "frontend/package.json 未与后端版本同步"
    assert lock["version"] == APP_VERSION, "frontend/package-lock.json 根版本未同步"
    assert lock["packages"][""]["version"] == APP_VERSION


def test_build_script_default_version_matches():
    script = (ROOT / "deploy" / "build_binary.sh").read_text(encoding="utf-8")
    match = re.search(r'VERSION="\$\{VERSION:-([^}]+)\}"', script)
    assert match, "build_binary.sh 中未找到 VERSION 默认值"
    assert match.group(1) == APP_VERSION, "build_binary.sh 默认版本与代码版本不一致"


def test_packaged_binary_reports_version():
    """二进制/源码入口必须能自报版本与提交，部署前可不解压启动即核对。"""
    result = subprocess.run(
        [sys.executable, "scripts/serve.py", "--version"],
        cwd=ROOT / "backend",
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout.strip()
    assert out.startswith(f"dbops-server {APP_VERSION} (commit "), out
    assert out.endswith(")"), out


def test_health_exposes_commit():
    """健康检查必须同时给出提交号，目标机据此判断跑的是哪次代码。"""
    from app.core.version import APP_COMMIT, version_text

    assert version_text() == f"dbops-server {APP_VERSION} (commit {APP_COMMIT})"
    main_src = (ROOT / "backend" / "app" / "main.py").read_text(encoding="utf-8")
    assert '"commit": APP_COMMIT' in main_src


def test_build_script_binds_commit():
    """打包脚本必须要求 .git、写入 build_info.py，并把提交写进产物自检。"""
    script = (ROOT / "deploy" / "build_binary.sh").read_text(encoding="utf-8")
    assert "未检测到 .git，无法核对源码提交，已中止打包" in script
    assert "backend/app/core/build_info.py" in script
    assert "EXPECT_VERSION=" in script
    assert "(commit ${GIT_COMMIT})" in script
