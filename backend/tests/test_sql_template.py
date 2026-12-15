"""SQL 参数化规则测试（E1）。"""

from __future__ import annotations

from app.services.sql_template import parameterize_sql, sql_template_hash


def test_parameterize_string_number_date_hex():
    sql = (
        "SELECT * FROM t WHERE id = 10 AND name = 'abc' "
        "AND created_at >= '2020-01-01' AND flag = 0x1F"
    )
    assert parameterize_sql(sql) == (
        "SELECT * FROM t WHERE id = ? AND name = ? "
        "AND created_at >= ? AND flag = ?"
    )


def test_parameterize_escaped_quote_as_single_placeholder():
    assert parameterize_sql("SELECT 'It''s' AS v") == "SELECT ? AS v"


def test_parameterize_in_list_keeps_placeholder_count():
    assert parameterize_sql("WHERE id IN (1, 2, 3)") == "WHERE id IN (?, ?, ?)"


def test_keywords_identifiers_and_null_unchanged():
    sql = "SELECT COUNT(*) FROM t1 WHERE x IS NULL AND y = TRUE"
    assert parameterize_sql(sql) == sql


def test_decimal_and_scientific_numbers():
    assert parameterize_sql("SELECT * FROM t WHERE a > 1.5 AND b < 2e10") == (
        "SELECT * FROM t WHERE a > ? AND b < ?"
    )


def test_double_quoted_identifier_kept():
    sql = 'SELECT "col1" FROM "tab2"'
    assert parameterize_sql(sql) == sql


def test_comment_is_preserved():
    sql = "SELECT 1 -- keep 42\nFROM t"
    assert parameterize_sql(sql) == "SELECT ? -- keep 42\nFROM t"


def test_same_template_with_different_constants_hashes_equal():
    a = "SELECT * FROM t WHERE id = 1 AND name = 'x'"
    b = "SELECT * FROM t WHERE id = 987 AND name = 'y'"
    assert sql_template_hash(a) == sql_template_hash(b)


def test_different_structure_hashes_differ():
    assert sql_template_hash("SELECT * FROM t WHERE id = 1") != sql_template_hash(
        "SELECT * FROM t WHERE uid = 1"
    )


def test_chinese_and_newline_preserved_and_hash_stable():
    sql = "SELECT 中文列\nFROM 表 WHERE id = 1"
    result = parameterize_sql(sql)
    assert "中文列" in result
    assert "表" in result
    assert "\n" in result
    assert result.endswith("id = ?")
    assert sql_template_hash(sql) == sql_template_hash(sql)
