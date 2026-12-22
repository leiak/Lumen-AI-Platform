"""SQLGuard 的表名 / 别名解析回归测试(2026-12-22)。

之前 SQLGuard 有三个解析 bug,会把完全正常的查询误拒:

- ``extract_tables`` 把 WHERE 子句当成表名 → 所有带 WHERE 的查询被拒;
- ``extract_tables`` 漏掉 ``CROSS JOIN`` 后面的第二张表(sqlparse 把
  "CROSS JOIN" 合并成单个 Keyword token);
- ``validate_columns`` 把表别名(``u``)当成表名 → 正常的 JOIN 查询被拒;
- ``extract_columns`` 把 FROM 处的表标识符当成未限定列,SELECT 列表是
  逗号连接(``IdentifierList``)时整列都不进校验。

沿用 ``test_sql_guard.py`` 的做法:全部打真实 MySQL(INFORMATION_SCHEMA)。
"""
from lumen_core.database import SessionLocal
from lumen_services.text2sql.schema_inspector import SchemaInspector
from lumen_services.text2sql.sql_guard import SQLGuard


def _guard(table_allowlist=None, field_allowlist=None):
    return SQLGuard(
        SchemaInspector(SessionLocal(), "ai_platform"),
        table_allowlist=table_allowlist,
        field_allowlist=field_allowlist,
    )


def test_extract_tables_ignores_where_clause():
    """WHERE 子句不是表名。

    之前 ``SELECT * FROM users WHERE id = 1`` 会把整个 WHERE 子句当成
    一张表,导致所有带 WHERE 的查询都被 validate_tables 误拒。
    """
    g = _guard()
    stmt, _ = g.parse("SELECT * FROM users WHERE id = 1")
    assert g.extract_tables(stmt) == ["users"]


def test_extract_tables_includes_cross_join_second_table():
    """``CROSS JOIN`` 被 sqlparse 合并成单个 Keyword,第二张表不能漏。"""
    g = _guard()
    stmt, _ = g.parse("SELECT * FROM users CROSS JOIN agents")
    tables = g.extract_tables(stmt)
    assert set(tables) >= {"users", "agents"}


def test_extract_columns_skips_table_reference():
    """FROM 处的表标识符不是列引用。

    ``SELECT id FROM users`` 里的 ``users`` 不应该被当成一列。
    """
    g = _guard()
    stmt, _ = g.parse("SELECT id FROM users")
    cols = g.extract_columns(stmt)
    assert ("", "users") not in cols
    assert ("", "id") in cols


def test_extract_columns_covers_comma_separated_select_list():
    """``SELECT u.id, u.password`` 的两列都要进校验。"""
    g = _guard()
    stmt, _ = g.parse("SELECT u.id, u.password FROM users u")
    cols = g.extract_columns(stmt)
    assert ("u", "id") in cols
    assert ("u", "password") in cols


def test_run_accepts_aliased_tables():
    """表别名不该被当成表名而误拒。

    ``SELECT u.id FROM users u JOIN agents a ON ...`` 之前会因为
    ``Table 'u' does not exist`` 被拒。
    """
    out, err = _guard().run(
        "SELECT u.id FROM users u JOIN agents a ON a.user_id = u.id "
        "WHERE u.is_active = 1",
        max_rows=10,
        timeout_ms=1000,
    )
    assert err is None
    assert out is not None


def test_field_allowlist_resolved_through_alias():
    """字段白名单要按**真实表名**判定,而不是别名。"""
    g = _guard(field_allowlist={"users": ["id"]})
    stmt, _ = g.parse("SELECT u.id, u.password FROM users u")
    cols = g.extract_columns(stmt)
    res = g.validate_columns(stmt, cols)
    assert res.ok is False
    assert res.error_type == "field"
    assert "password" in (res.error_message or "")
