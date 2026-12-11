"""Phase 1 Group A 3.4 软删 UNIQUE 迁移的回归测试。

背景(2026-12-11 修):``ensure_*_unique_dedup()`` 原来用"dedup 列是否
存在"当"迁移已完成"的判据,但 ORM 里也声明了 ``Computed`` 的 dedup 列,
``create_tables()`` 建表时就把列建出来了 —— 于是每次启动都短路 return,
UNIQUE 索引一次都建不上,"软删后 email / username / name 可复用"这个
特性等于没上线(9 张表全中)。

修完之后:
- 完成判据换成"UNIQUE 索引是否已建在 dedup 列上";
- ORM 也声明同一套索引,保证 ``create_tables()`` 建出来的库和
  ``ensure_*()`` 迁移过的库是同一套 schema(不再两条路径漂移);
- 基列上补回**普通**查询索引 —— 原设计"删基列 UNIQUE、加 dedup UNIQUE"
  把查询索引一起删掉了,而建在 generated 列上的 UNIQUE 服务不了基列的
  等值查询(登录按 username、外部鉴权按 app_key 会退化成全表扫)。

本文件锁住这三条契约。
"""
from __future__ import annotations

from sqlalchemy import event

from lumen_core.database import (
    Base,
    _index_matches,
    _unique_index_matches,
    engine,
    ensure_customer_field_definitions_unique_dedup,
    ensure_external_apps_unique_dedup,
    ensure_mec_unique_dedup,
    ensure_model_configs_unique_dedup,
    ensure_roles_unique_dedup,
    ensure_skills_unique_dedup,
    ensure_users_unique_dedup,
    ensure_wx_accounts_unique_dedup,
)

# (表名, UNIQUE 索引名, 索引列)
#
# 列名 / 索引名必须和 ORM 的 ``__table_args__`` 完全一致 —— 索引名沿用
# 迁移脚本的旧名,是为了让"老库迁移"和"新库建表"落在同一个索引上。
DEDUP_UNIQUE_SPECS: list[tuple[str, str, list[str]]] = [
    ("users", "ix_users_email", ["users_dedup_email"]),
    ("users", "ix_users_username", ["users_dedup_username"]),
    ("roles", "name", ["roles_dedup_key"]),
    ("skills", "name", ["skills_dedup_key"]),
    ("external_apps", "app_key", ["external_apps_dedup_key"]),
    (
        "wx_accounts",
        "uk_wx_accounts_tenant_appid",
        ["tenant_id", "wx_accounts_dedup_key"],
    ),
    (
        "customer_field_definitions",
        "uk_customer_fields_tenant_key",
        ["tenant_id", "cfd_dedup_key"],
    ),
    (
        "model_configs",
        "uq_model_configs_tenant_type_name",
        ["tenant_id", "model_configs_dedup_key"],
    ),
    (
        "multimodal_embedding_configs",
        "uq_mec_tenant_name",
        ["tenant_id", "mec_dedup_name"],
    ),
]

ALL_ENSURES = (
    ensure_users_unique_dedup,
    ensure_model_configs_unique_dedup,
    ensure_mec_unique_dedup,
    ensure_external_apps_unique_dedup,
    ensure_wx_accounts_unique_dedup,
    ensure_roles_unique_dedup,
    ensure_skills_unique_dedup,
    ensure_customer_field_definitions_unique_dedup,
)

# (表名, 查询索引名, 索引列)
#
# UNIQUE 迁到 dedup 列之后,基列上的等值查询(登录按 username、外部鉴权
# 按 app_key 等)就没有索引可用了 —— MySQL 不能拿建在 generated 列上的
# UNIQUE 服务基列的等值条件。所以必须同时保留一个基列上的**普通**索引。
LOOKUP_INDEX_SPECS: list[tuple[str, str, list[str]]] = [
    ("users", "ix_users_email_lookup", ["email"]),
    ("users", "ix_users_username_lookup", ["username"]),
    ("roles", "ix_roles_name_lookup", ["name"]),
    ("skills", "ix_skills_name_lookup", ["name"]),
    ("external_apps", "ix_external_apps_app_key_lookup", ["app_key"]),
    ("wx_accounts", "ix_wx_accounts_app_id_lookup", ["tenant_id", "app_id"]),
    (
        "customer_field_definitions",
        "ix_customer_fields_field_key_lookup",
        ["tenant_id", "field_key"],
    ),
    (
        "model_configs",
        "ix_model_configs_type_name_lookup",
        ["tenant_id", "model_type", "model_name"],
    ),
    (
        "multimodal_embedding_configs",
        "ix_mec_name_lookup",
        ["tenant_id", "name"],
    ),
]


def _capture_ddl() -> tuple[list[str], object]:
    """返回 (DDL 语句列表, 取消监听函数)。"""
    statements: list[str] = []

    def _record(conn, cursor, statement, params, context, executemany):  # noqa: ANN001
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    return statements, lambda: event.remove(engine, "before_cursor_execute", _record)


def _is_ddl(statement: str) -> bool:
    head = statement.strip().upper()
    return head.startswith(("ALTER", "CREATE", "DROP", "RENAME"))


# ---------------------------------------------------------------------------
# 1. 迁移必须真的把 UNIQUE 建到 dedup 列上
# ---------------------------------------------------------------------------


def test_dedup_unique_indexes_are_unique_on_dedup_columns():
    """9 个索引必须存在、UNIQUE、且列就是 dedup 列。

    修复前这里全 False —— 列在、索引不在(或还在基列上)。
    """
    for table, index_name, columns in DEDUP_UNIQUE_SPECS:
        assert _unique_index_matches(table, index_name, columns) is True, (
            f"{table}.{index_name} 不是建在 {columns} 上的 UNIQUE 索引 —— "
            f"ensure_*_unique_dedup() 没生效"
        )


def test_ensure_dedup_functions_are_idempotent_and_emit_no_ddl():
    """迁移跑第二次必须一条 DDL 都不发(否则每次启动都重建索引)。"""
    statements, remove_listener = _capture_ddl()
    try:
        for ensure in ALL_ENSURES:
            ensure()
        for ensure in ALL_ENSURES:
            ensure()
    finally:
        remove_listener()

    ddl = [s for s in statements if _is_ddl(s)]
    assert ddl == [], (
        "迁移已经是目标状态了,不该再发 DDL;实际发了:\n"
        + "\n".join(ddl)
    )

    # 再确认一次索引状态没被跑坏
    for table, index_name, columns in DEDUP_UNIQUE_SPECS:
        assert _unique_index_matches(table, index_name, columns) is True


def test_lookup_indexes_on_base_columns_exist_and_are_not_unique():
    """基列上的普通查询索引必须存在,且不能是 UNIQUE。

    - 缺了 → 登录(``WHERE username = ?``)、外部鉴权(``WHERE app_key = ?``)
      退化成全表扫;
    - 是 UNIQUE → 软删行还占着槽位,"软删后可复用"又被打死。
    """
    for table, index_name, columns in LOOKUP_INDEX_SPECS:
        assert (
            _index_matches(table, index_name, columns, unique=False) is True
        ), f"{table}.{index_name} 缺失,或不是 ({', '.join(columns)}) 上的普通索引"


# ---------------------------------------------------------------------------
# 2. ORM 必须声明同一套索引(create_tables 和 ensure_* 两条路径不许漂移)
# ---------------------------------------------------------------------------


def test_orm_metadata_declares_the_same_unique_indexes():
    """ORM 的 __table_args__ 必须和迁移建出来的索引一一对应。

    漂移的后果:新库走 create_tables() 建出来的 schema 和老库走
    ensure_*() 迁移出来的不是一回事 —— 这正是本次 bug 的根因。
    """
    import lumen_main  # noqa: F401  触发所有 model 注册到 Base.metadata

    for table, index_name, columns in DEDUP_UNIQUE_SPECS:
        tbl = Base.metadata.tables.get(table)
        assert tbl is not None, f"ORM 里没有 {table} 表"

        matched = [idx for idx in tbl.indexes if idx.name == index_name]
        assert matched, (
            f"{table} 表上缺少索引 {index_name}(ORM 与迁移脚本不一致)"
        )
        idx = matched[0]
        assert idx.unique is True, f"{table}.{index_name} 必须是 UNIQUE"
        assert [c.name for c in idx.columns] == columns, (
            f"{table}.{index_name} 的列应是 {columns},实际 "
            f"{[c.name for c in idx.columns]}"
        )


def test_orm_metadata_declares_the_same_lookup_indexes():
    """ORM 必须也声明基列上的普通查询索引(create_tables 路径同样要有)。"""
    import lumen_main  # noqa: F401  触发所有 model 注册到 Base.metadata

    for table, index_name, columns in LOOKUP_INDEX_SPECS:
        tbl = Base.metadata.tables.get(table)
        assert tbl is not None, f"ORM 里没有 {table} 表"

        matched = [idx for idx in tbl.indexes if idx.name == index_name]
        assert matched, f"{table} 表上缺少查询索引 {index_name}"
        idx = matched[0]
        assert idx.unique is not True, f"{table}.{index_name} 不能是 UNIQUE"
        assert [c.name for c in idx.columns] == columns, (
            f"{table}.{index_name} 的列应是 {columns},实际 "
            f"{[c.name for c in idx.columns]}"
        )


# ---------------------------------------------------------------------------
# 3. 判据本身不能误判
# ---------------------------------------------------------------------------


def test_unique_index_matches_rejects_plain_index():
    """普通(非 UNIQUE)索引必须被判 False —— 否则会跳过该建的约束。"""
    # ix_users_tenant_id 是普通索引,不是 UNIQUE
    assert (
        _unique_index_matches("users", "ix_users_tenant_id", ["tenant_id"]) is False
    )


def test_unique_index_matches_rejects_wrong_column_order():
    """列顺序不同也算不匹配 —— 复合 UNIQUE 的顺序必须和迁移一致。"""
    assert (
        _unique_index_matches(
            "model_configs",
            "uq_model_configs_tenant_type_name",
            ["model_configs_dedup_key", "tenant_id"],
        )
        is False
    )


def test_unique_index_matches_rejects_missing_index():
    """索引不存在时返回 False(而不是抛异常)。"""
    assert (
        _unique_index_matches(
            "users", "ix_definitely_not_a_real_index_xyz", ["email"]
        )
        is False
    )
