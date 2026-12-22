"""SQLGuard 的租户行级隔离测试(隔离审查 2026-12-22 P0-4)。

text2sql 让 LLM 直接对平台的 ``ai_platform`` 库写 SELECT。SQLGuard 原本
只校验**语句形态**(SELECT-only / 表白名单 / 字段白名单 / LIMIT),从不校验
**能看哪些行** —— 多租户下,租户只要问一句"列出所有用户",LLM 就会生成
``SELECT * FROM users``,把别的租户的用户全查出来。

修复方式:给每张被查询的表注入**行级租户谓词**。

- 有 ``tenant_id`` 的表 → ``tenant_id = N``;列可空时额外允许 ``IS NULL``
  (``NULL`` = 全局内置,所有租户可见,沿用仓库既有约定)。
- 私有表(无 ``tenant_id``)→ 沿 NOT NULL 外键继承父表谓词
  (``messages`` → ``conversations``)。
- 无法证明归属的表(``tenants`` / ``system_configs``)→ **fail closed 拒绝**。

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


def test_tenant_scope_filters_tenant_owned_table():
    """有 tenant_id 的表被包成带谓词的派生表。"""
    out, err = _guard().run(
        "SELECT * FROM users", max_rows=10, timeout_ms=1000, tenant_id=3
    )
    assert err is None
    assert out is not None
    assert "`tenant_id` = 3" in out
    # 每张表都被包成派生表
    assert "FROM (SELECT * FROM `users`" in out


def test_tenant_scope_allows_global_builtin_rows():
    """tenant_id 可空的表(全局内置)额外允许 NULL 行。

    ``model_configs.tenant_id`` 可空 —— 仓库既有约定是「NULL = 全局内置,
    所有租户可见」。
    """
    out, err = _guard().run(
        "SELECT * FROM model_configs", max_rows=10, timeout_ms=1000, tenant_id=3
    )
    assert err is None
    assert out is not None
    assert "`tenant_id` = 3" in out
    assert "`tenant_id` IS NULL" in out


def test_tenant_scope_private_table_inherits_parent_predicate():
    """私有表(messages)沿外键继承父表(conversations)的租户谓词。"""
    out, err = _guard().run(
        "SELECT * FROM messages", max_rows=10, timeout_ms=1000, tenant_id=3
    )
    assert err is None
    assert out is not None
    assert "`conversation_id` IN (SELECT `id` FROM `conversations`" in out
    assert "`tenant_id` = 3" in out


def test_tenant_scope_rejects_unscopable_table():
    """无法证明归属的表 → fail closed 拒绝。"""
    out, err = _guard().run(
        "SELECT * FROM tenants", max_rows=10, timeout_ms=1000, tenant_id=3
    )
    assert out is None
    assert err is not None
    assert err.error_type == "tenant_scope"


def test_tenant_scope_applies_to_every_joined_table():
    """JOIN 的每一张表都要被租户谓词限制。"""
    out, err = _guard().run(
        "SELECT m.id FROM messages m JOIN conversations c "
        "ON c.id = m.conversation_id",
        max_rows=10,
        timeout_ms=1000,
        tenant_id=3,
    )
    assert err is None
    assert out is not None
    # messages 走外键继承,conversations 自己是 tenant 表
    assert "`conversation_id` IN (SELECT `id` FROM `conversations`" in out
    assert "JOIN (SELECT * FROM `conversations`" in out


def test_tenant_scope_none_keeps_query_unfiltered():
    """不传 tenant_id 时不做行级过滤(内部调用方的既有行为)。"""
    out, err = _guard().run(
        "SELECT * FROM users", max_rows=10, timeout_ms=1000
    )
    assert err is None
    assert out is not None
    assert "tenant_id" not in out
