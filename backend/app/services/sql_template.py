"""SQL 参数化：把字面量常量替换为 ``?``，用于会话汇总归并。

只做词法级替换，保留注释、标识符、关键字、函数名与空白/换行结构；
原始 SQL 全文仍由 sql_text 表原样保存。
"""

from __future__ import annotations

from app.collectors.base import stable_sql_hash

_IDENT_CHARS = set("_$")


def _is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch in _IDENT_CHARS


def _is_hex_char(ch: str) -> bool:
    return ch.isdigit() or ch.lower() in "abcdef"


def _skip_quoted(sql: str, start: int, quote: str) -> int:
    """跳过成对引号（支持双写转义），返回闭合后的下标。"""
    index = start + 1
    length = len(sql)
    while index < length:
        if sql[index] == quote:
            if index + 1 < length and sql[index + 1] == quote:
                index += 2
                continue
            return index + 1
        index += 1
    return length


def parameterize_sql(sql: str) -> str:
    """把字符串/数字/日期/十六进制字面量替换为 ``?``，保留其余结构不变。"""
    if not sql:
        return sql
    out: list[str] = []
    index = 0
    length = len(sql)
    while index < length:
        ch = sql[index]

        # 行注释：整段原样保留（注释内的常量不参与参数化）
        if ch == "-" and index + 1 < length and sql[index + 1] == "-":
            end = sql.find("\n", index)
            end = length if end == -1 else end
            out.append(sql[index:end])
            index = end
            continue

        # 块注释：整段原样保留
        if ch == "/" and index + 1 < length and sql[index + 1] == "*":
            end = sql.find("*/", index + 2)
            end = length if end == -1 else end + 2
            out.append(sql[index:end])
            index = end
            continue

        # 单引号字符串（含 '' 转义，日期/时间字面量同样按字符串处理）
        if ch == "'":
            index = _skip_quoted(sql, index, "'")
            out.append("?")
            continue

        # 双引号 / 反引号包裹的标识符：原样保留
        if ch in ('"', "`"):
            end = _skip_quoted(sql, index, ch)
            out.append(sql[index:end])
            index = end
            continue

        prev = sql[index - 1] if index > 0 else ""
        boundary = not _is_ident_char(prev)

        # 十六进制字面量 0x...
        if (
            boundary
            and ch == "0"
            and index + 2 < length
            and sql[index + 1] in "xX"
            and _is_hex_char(sql[index + 2])
        ):
            end = index + 2
            while end < length and _is_hex_char(sql[end]):
                end += 1
            out.append("?")
            index = end
            continue

        # 数字字面量（整数/小数/科学计数）
        if boundary and (ch.isdigit() or (ch == "." and index + 1 < length and sql[index + 1].isdigit())):
            end = index
            while end < length and sql[end].isdigit():
                end += 1
            if end < length and sql[end] == "." and end + 1 < length and sql[end + 1].isdigit():
                end += 1
                while end < length and sql[end].isdigit():
                    end += 1
            if end < length and sql[end] in "eE":
                probe = end + 1
                if probe < length and sql[probe] in "+-":
                    probe += 1
                if probe < length and sql[probe].isdigit():
                    probe += 1
                    while probe < length and sql[probe].isdigit():
                        probe += 1
                    end = probe
            out.append("?")
            index = end
            continue

        out.append(ch)
        index += 1
    return "".join(out)


def sql_template_hash(sql: str) -> int:
    """参数化后求稳定哈希，作为汇总归并键。"""
    return stable_sql_hash(parameterize_sql(sql))
