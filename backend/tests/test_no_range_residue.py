"""1.4：时段模式（range）下线后的源码残留扫描。

只扫描运行时代码（backend/app、frontend/src）；docs/ 下的历史文档与
schema.py 中删列/删约束的 DROP 语句属于允许保留的迁移。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND_APP = ROOT / "backend" / "app"
FRONTEND_SRC = ROOT / "frontend" / "src"

# 代码里不允许再出现的标识符（时段模式相关）
CODE_TOKENS = (
    "filter_mode",
    "filter_start",
    "filter_end",
    "filter_reset_at",
    "FILTER_MODE",
    "FILTER_RANGE",
    "skipped_outside",
    "filter_note",
)

# 前端不允许再出现的文案
TEXT_TOKENS = ("时段模式", "自定义行数", "行数模式")

SCAN_SUFFIXES = {".py", ".vue", ".ts"}

# 允许出现字段名的地方：schema.py 里的删列/删约束迁移
MIGRATION_FILE = BACKEND_APP / "db" / "schema.py"


def _iter_sources(base: Path):
    for path in sorted(base.rglob("*")):
        if path.is_file() and path.suffix in SCAN_SUFFIXES:
            yield path


def _is_migration_drop(path: Path, line: str) -> bool:
    return path == MIGRATION_FILE and bool(
        re.search(r"DROP\s+(COLUMN|CONSTRAINT)", line, re.IGNORECASE)
    )


def _scan(bases: tuple[Path, ...], tokens: tuple[str, ...]) -> list[str]:
    hits: list[str] = []
    for base in bases:
        for path in _iter_sources(base):
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1
            ):
                for token in tokens:
                    if token in line and not _is_migration_drop(path, line):
                        hits.append(f"{path.relative_to(ROOT)}:{lineno}: {line.strip()}")
    return hits


def test_no_range_mode_code_residue():
    """后端/前端源码中不再有 filter_mode/filter_start/... 等时段模式代码。"""
    hits = _scan((BACKEND_APP, FRONTEND_SRC), CODE_TOKENS)
    assert hits == [], "时段模式代码残留：\n" + "\n".join(hits)


def test_no_range_mode_text_residue():
    """前端源码中不再出现「时段模式 / 自定义行数 / 行数模式」文案。"""
    hits = _scan((FRONTEND_SRC,), TEXT_TOKENS)
    assert hits == [], "时段模式文案残留：\n" + "\n".join(hits)


def test_range_columns_only_dropped_in_migration():
    """四列只允许出现在 schema.py 的删列迁移里。"""
    migration = MIGRATION_FILE.read_text(encoding="utf-8")
    for column in ("filter_mode", "filter_start", "filter_end", "filter_reset_at"):
        lines = [line for line in migration.splitlines() if column in line]
        assert lines, f"schema.py 缺少 {column} 的删列迁移"
        for line in lines:
            assert re.search(r"DROP\s+(COLUMN|CONSTRAINT)", line, re.IGNORECASE), line
