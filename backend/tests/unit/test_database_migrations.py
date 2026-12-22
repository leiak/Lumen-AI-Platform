"""Tests for startup migration idempotency.

These guard against the bug class "CREATE [something] inside a function
that's called on every uvicorn boot" — the second boot will crash with
(1061, "Duplicate key name") / (1060, "Duplicate column name") / etc.

The fix pattern (and the pattern the rest of this file's `ensure_*`
helpers already use) is: check ``INFORMATION_SCHEMA`` for the object's
existence, then ALTER / CREATE only if missing. This test file locks
that contract for the model_configs-purpose-flags migration specifically,
because that one shipped the bug.
"""
from lumen_core.database import (
    ensure_model_configs_purpose_flags,
    ensure_conversations_user_id_nullable,
    ensure_conversations_external_fks,
    ensure_external_apps_tables,
    ensure_external_apps_indexes_desc,
    ensure_global_memories_conversation_id,  # NEW
    ensure_agent_kb_retrieval_config,  # M21
    ensure_model_configs_image_flag,  # M22
    ensure_model_configs_verifier_flag,  # P1-3
    ensure_settings_model_fk_columns,  # M31
    ensure_text2sql_data_sources_table,  # M33
    ensure_text2sql_queries_table,  # M33
)


def test_ensure_model_configs_purpose_flags_is_idempotent():
    """Calling the migration twice must NOT raise.

    Regression for the (1061, "Duplicate key name 'uq_model_configs_tenant_type_name'")
    crash that brought down every uvicorn restart on the
    ``feat/embedding-model-config`` branch: the first boot created the
    columns and unique index, the second boot re-ran the CREATE UNIQUE
    INDEX unconditionally and MySQL rejected it.
    """
    # First call: should be a no-op once the columns + index are in place
    # (the function is designed to be re-entrant; we rely on that here).
    ensure_model_configs_purpose_flags()
    # Second call: must succeed. Before the fix this raised
    # sqlalchemy.exc.OperationalError on the CREATE UNIQUE INDEX.
    ensure_model_configs_purpose_flags()


def test_ensure_conversations_user_id_nullable_is_idempotent():
    """Calling the migration twice must NOT raise.

    Makes ``conversations.user_id`` nullable (the EXTERNAL chat flow
    leaves it NULL — see ExternalChat spec § 4.3). First run ALTERs
    the column; second run hits MySQL's "same definition = no-op"
    MODIFY COLUMN and returns success.
    """
    ensure_conversations_user_id_nullable()
    # Second call: must succeed. If the function accidentally re-ran
    # an unconditional ALTER, MySQL would still accept it as a no-op
    # for the MODIFY COLUMN itself, but if a future change adds more
    # DDL (e.g. an index) that wasn't gated, the second call would
    # raise 1060/1061 — which is what this test catches.
    ensure_conversations_user_id_nullable()


def test_ensure_conversations_user_id_nullable_emits_no_ddl_when_already_nullable():
    """列已经是 INT NULL 时,迁移必须一条 DDL 都不发。

    2026-12-11:之前这个函数每次启动都无条件跑一遍 ``ALTER TABLE
    conversations``,而 ALTER 会拿 exclusive metadata lock。测试套件里
    并发事务(比如 agent_teams 上的未提交事务)正好持有相关表的
    metadata lock 时,两边互等 —— 整个 pytest 进程挂死(实测 15 分钟
    只能手动 KILL MySQL 连接)。列已经达标时根本不需要 ALTER。
    """
    from sqlalchemy import event

    from lumen_core.database import _column_definition, engine

    definition = _column_definition("conversations", "user_id")
    assert definition is not None, "conversations.user_id 不存在"
    data_type, is_nullable = definition
    assert data_type == "int" and is_nullable == "YES", (
        f"conversations.user_id 应为 INT NULL,实际 {data_type} / {is_nullable}"
    )

    statements: list[str] = []

    def _record(conn, cursor, statement, params, context, executemany):  # noqa: ANN001
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        ensure_conversations_user_id_nullable()
    finally:
        event.remove(engine, "before_cursor_execute", _record)

    ddl = [
        s
        for s in statements
        if s.strip().upper().startswith(("ALTER", "CREATE", "DROP", "RENAME"))
    ]
    assert ddl == [], (
        "列已经是 INT NULL,不该再发 DDL(会抢 metadata lock);实际发了:\n"
        + "\n".join(ddl)
    )


def test_ensure_conversations_external_fks_is_idempotent():
    """Calling the migration twice must NOT raise.

    Adds ``external_app_id`` + ``external_visitor_id`` columns and
    indexes to ``conversations`` (the EXTERNAL chat flow uses these
    columns — see ExternalChat spec § 4.3). The DB-level FK
    constraints are added only when ``external_apps`` /
    ``external_visitors`` exist (Task 3); without that guard, the
    first run would 1216 ("Cannot add foreign key constraint") when
    those tables aren't there yet.
    """
    # First call: creates the columns + indexes. FK constraints
    # skipped (external_apps table doesn't exist on a Task 2-only
    # dev DB; Task 3 will land those).
    ensure_conversations_external_fks()
    # Second call: must succeed. Without the ``_column_exists`` /
    # ``_index_exists`` gates, this would raise 1060/1061.
    ensure_conversations_external_fks()


def test_ensure_external_apps_tables_is_idempotent():
    """Calling the migration twice must NOT raise.

    Creates the ``external_apps`` and ``external_visitors`` tables for
    the embeddable chat widget (see ExternalChat spec § 4.1-4.2).
    Gated on ``_table_exists`` so the second call is a clean no-op.
    Before this migration shipped, the tables were metadata-only
    (registered with SQLAlchemy ``Base.metadata``) but the dev DB had
    no DDL for them — every fresh ``uvicorn`` boot would silently miss
    the tables and the first external-app request would 500. This
    test locks in the "create on startup, never crash on rerun" contract.
    """
    # First call: should be a no-op once the tables exist (the
    # function is designed to be re-entrant; we rely on that here).
    ensure_external_apps_tables()
    # Second call: must succeed. If the function accidentally
    # re-ran an unconditional ``CREATE TABLE``, MySQL would still
    # accept it (``IF NOT EXISTS`` semantics), but the real failure
    # mode we want to catch is a missed gate around an
    # ``ALTER TABLE`` / index / FK that would raise 1060/1061/1062
    # on the second call.
    ensure_external_apps_tables()


def test_fk_exists_returns_true_for_existing_constraint_and_false_for_missing():
    """The new ``_fk_exists`` helper must reliably detect FK
    presence / absence. We test against the real MySQL DB (not
    mocked) so we catch SQL syntax errors, INFORMATION_SCHEMA view
    typos, and collation mismatches.

    Negative case uses a name that definitely doesn't exist on any
    table. Positive case looks up any real FK on the ``conversations``
    table (the ``user_id`` FK is created by SQLAlchemy's ``create_all``
    on a fresh DB) and verifies ``_fk_exists`` returns True for it,
    including with upper-cased input (case-insensitive match).
    """
    from sqlalchemy import text as sa_text
    from lumen_core.database import _fk_exists, engine

    # Negative case: an obviously fake constraint name must return False
    assert (
        _fk_exists("conversations", "fk_definitely_not_a_real_constraint_xyz")
        is False
    )

    # Positive case: find any real FK on the conversations table and
    # verify _fk_exists finds it. Use INFORMATION_SCHEMA directly so
    # we don't hardcode a name (the team_id FK is only present after
    # ensure_conversations_team_id has run).
    with engine.connect() as conn:
        real_fk = conn.execute(
            sa_text(
                "SELECT CONSTRAINT_NAME FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'conversations' "
                "AND CONSTRAINT_TYPE = 'FOREIGN KEY' "
                "LIMIT 1"
            )
        ).scalar()

    if real_fk is not None:
        # Exact case must match
        assert _fk_exists("conversations", real_fk) is True
        # Upper-cased input must also match (LOWER() comparison is
        # collation-independent)
        assert _fk_exists("conversations", real_fk.upper()) is True
    # else: no FKs on conversations in this DB — skip the positive case.
    # In a normal deployment conversations always has at least the
    # user_id FK, so this branch is informational only.


def test_ensure_external_apps_indexes_desc_is_idempotent_and_applies_desc():
    """Calling the DESC-index migration twice must NOT raise, AND the
    trailing column of each composite index must end up with
    ``COLLATION='D'`` per ExternalChat spec § 4.1 / § 4.2.

    This test locks two contracts for ``ensure_external_apps_indexes_desc``:

    1. **Idempotency** — second call is a no-op (no 1061, no dropped
       table). The helper gates on ``_index_trailing_col_desc`` so a
       re-run hits the gate and returns without touching the indexes.
    2. **Spec compliance** — after the call, both
       ``ix_external_apps_tenant_created`` (trailing: ``created_at``)
       and ``ix_external_visitors_app_lastseen`` (trailing:
       ``last_seen_at``) have ``COLLATION='D'`` in
       ``INFORMATION_SCHEMA.STATISTICS``. We assert this directly
       against the live MySQL DB so a regression in the helper
       (silent skip, wrong column name, wrong collation value) is
       caught here.

    Skips the COLLATION assertion on a fresh DB where the index
    hasn't been created yet (e.g. tables don't exist). On a fully
    migrated dev DB this assertion is the load-bearing check.
    """
    from sqlalchemy import text as sa_text
    from lumen_core.database import _index_exists, engine

    # Make sure the tables exist (idempotent; this is the
    # "ensure_external_apps_tables creates with DESC" entry point).
    ensure_external_apps_tables()

    # First call: applies the DESC change if the index exists with
    # the wrong ordering. Idempotent re-run follows.
    ensure_external_apps_indexes_desc()
    # Second call: must be a clean no-op. If the gate logic missed
    # something, MySQL would raise 1061 (Duplicate key name) on the
    # second CREATE INDEX.
    ensure_external_apps_indexes_desc()

    # Spec-compliance assertion: each composite index's trailing
    # column must have COLLATION='D' (the marker for DESC ordering
    # in MySQL 8.0+ INFORMATION_SCHEMA.STATISTICS).
    cases = [
        ("external_apps", "ix_external_apps_tenant_created", "created_at"),
        ("external_visitors", "ix_external_visitors_app_lastseen", "last_seen_at"),
    ]
    for table_name, index_name, trailing_col in cases:
        if not _index_exists(table_name, index_name):
            # Fresh DB / table not yet created — nothing to assert.
            # On a normal dev DB both tables have existed since
            # dc5495b9, so this branch is informational only.
            continue
        with engine.connect() as conn:
            row = conn.execute(
                sa_text(
                    "SELECT COLLATION FROM INFORMATION_SCHEMA.STATISTICS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = :t AND INDEX_NAME = :i "
                    "AND COLUMN_NAME = :c"
                ),
                {"t": table_name, "i": index_name, "c": trailing_col},
            ).scalar()
        assert row == "D", (
            f"Expected DESC (COLLATION='D') on {table_name}.{index_name}"
            f"({trailing_col}) per spec § 4.1 / § 4.2, got {row!r}. "
            f"Run ensure_external_apps_indexes_desc() to upgrade."
        )


def test_ensure_global_memories_conversation_id_is_idempotent():
    """Calling the migration twice must NOT raise.

    Regression class: 1060 'Duplicate column name' on the second boot.
    The function guards with ``_column_exists`` / ``_index_exists`` and
    is safe to re-run.
    """
    ensure_global_memories_conversation_id()
    # Second call must succeed.
    ensure_global_memories_conversation_id()


def test_ensure_agent_kb_retrieval_config_idempotent():
    """M21: 跑两次 ensure 函数不抛,1060 Duplicate column 兜底。

    Adds the ``kb_retrieval_config`` JSON column to ``agents`` for the
    per-agent KB retrieval knobs (top_k, rrf_k, …) introduced in M21.
    Mirrors the ``ensure_marketplace_type_column`` pattern: a single
    nullable JSON column, gated on ``_column_exists`` so the second
    call is a clean no-op. After the column is added, legacy rows are
    backfilled with the default ``{"top_k": 3, "rrf_k": 30}`` config
    (only if the column is NULL — re-running must not clobber rows the
    user has since customized).
    """
    # First call: should add the column (no-op on a fully migrated DB)
    ensure_agent_kb_retrieval_config()
    # Second call: must succeed without raising 1060.
    ensure_agent_kb_retrieval_config()

    # Verify the column exists and legacy rows have the default config.
    from sqlalchemy import text as sa_text
    from lumen_core.database import _column_exists, engine

    assert _column_exists("agents", "kb_retrieval_config") is True

    with engine.connect() as conn:
        null_count = conn.execute(
            sa_text("SELECT COUNT(*) FROM agents WHERE kb_retrieval_config IS NULL")
        ).scalar()
    assert null_count == 0, (
        f"Expected all agents rows to have kb_retrieval_config backfilled, "
        f"got {null_count} NULLs. ensure_agent_kb_retrieval_config should "
        f"backfill the default on legacy rows."
    )


def test_ensure_model_configs_image_flag_idempotent():
    """M22: 跑两次 ensure 函数不抛,1060 Duplicate column 兜底。

    Adds the ``is_image_generation`` BOOLEAN column to ``model_configs``
    for the M22 image generation feature. Default ``FALSE`` — legacy
    rows are not marked as image-generation capable. The image-gen
    admin UI flips this to True for rows configured with a provider
    that supports it (e.g. OpenAI ``dall-e-3``, ``gpt-image-1``).

    Mirrors the ``ensure_global_memories_conversation_id`` pattern:
    single column, gated on ``_column_exists`` so the second call is a
    clean no-op.
    """
    from lumen_core.database import _column_exists

    # First call: should add the column (no-op on a fully migrated DB)
    ensure_model_configs_image_flag()
    # Second call: must succeed without raising 1060.
    ensure_model_configs_image_flag()

    # Verify the column exists with the expected default.
    assert _column_exists("model_configs", "is_image_generation") is True


def test_ensure_settings_model_fk_columns_idempotent():
    """M31: 跑两次 ensure 函数不抛,INT FK + 索引全部就位。

    Migrates ``system_settings.default_model`` / ``.embedding_model``
    from VARCHAR(50) (free-text model name) to INT FK →
    ``model_configs.id``. Replaces the prior hard-coded string
    defaults in the router fallback with a server-side lookup.

    Mirrors the ``ensure_kb_embedding_model_config_id`` pattern:
    a column + index + FK triple, each gated on the appropriate
    INFORMATION_SCHEMA check so the second call is a clean no-op
    (no 1060 / 1061 / 1826).
    """
    from sqlalchemy import text as sa_text
    from lumen_core.database import _column_exists, _fk_exists, engine

    # First call: should add the columns + indexes + FKs (no-op on a
    # fully migrated DB).
    ensure_settings_model_fk_columns()
    # Second call: must succeed. Before the fix this raised 1060
    # (Duplicate column name) / 1061 (Duplicate key name) / 1826
    # (Duplicate foreign key constraint) on the second call.
    ensure_settings_model_fk_columns()

    # Verify both columns exist with DATA_TYPE='int'.
    for col in ("default_model", "embedding_model"):
        assert _column_exists("system_settings", col) is True, (
            f"Expected column system_settings.{col} to exist after M31 migration"
        )
        with engine.connect() as conn:
            data_type = conn.execute(
                sa_text(
                    "SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'system_settings' "
                    "AND COLUMN_NAME = :c"
                ),
                {"c": col},
            ).scalar()
        assert data_type == "int", (
            f"Expected system_settings.{col} DATA_TYPE='int' after M31 "
            f"migration, got {data_type!r}. ensure_settings_model_fk_columns "
            f"should MODIFY COLUMN to INT."
        )

    # Verify both FKs are in place.
    assert _fk_exists("system_settings", "fk_system_settings_default_model") is True
    assert _fk_exists("system_settings", "fk_system_settings_embedding_model") is True


def test_ensure_text2sql_tables_idempotent():
    """M33: 跑两次 ensure 函数不抛,create_all 对已存在的表是 no-op。

    ``text2sql_data_sources`` 和 ``text2sql_queries`` 两张表都有
    FK / 复合索引,create_all 一次性建好;第二次调用必须 no-op。
    """
    from sqlalchemy import text as sa_text
    from lumen_core.database import _table_exists

    # First call: should create the tables (no-op if already exist).
    ensure_text2sql_data_sources_table()
    ensure_text2sql_queries_table()
    # Second call: must succeed.
    ensure_text2sql_data_sources_table()
    ensure_text2sql_queries_table()

    assert _table_exists("text2sql_data_sources") is True
    assert _table_exists("text2sql_queries") is True

    # Composite index on text2sql_queries must be present (the
    # history list endpoint depends on it for the tenant+status+sort).
    from lumen_core.database import engine
    with engine.connect() as conn:
        idx_count = conn.execute(
            sa_text(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'text2sql_queries' "
                "AND INDEX_NAME = 'ix_text2sql_queries_tenant_status_created'"
            )
        ).scalar()
    assert idx_count and idx_count > 0, (
        "Expected composite index ix_text2sql_queries_tenant_status_created "
        "to exist on text2sql_queries after ensure_text2sql_queries_table()"
    )


def test_ensure_content_items_tables_is_idempotent_and_has_orm_indexes():
    """M1: content_items / content_artifacts 建表 + 单列索引必须幂等。

    CREATE TABLE 和 CREATE INDEX 在 MySQL 都不幂等(第二次分别报 1050 /
    1061),所以两处都要有守卫: 建表走 ``_table_exists``, 单列索引走
    ``_index_exists``。

    索引这块还锁住一条契约: DDL 里的单列索引名必须和 ORM 的
    ``index=True`` 默认名(``ix_<table>_<column>``)一致, 否则同一张表在
    "新库走 create_tables()" 和 "老库走 ensure_*()" 两条路径上会得到
    不同的索引集合 —— schema drift。
    """
    from lumen_core.database import ensure_content_items_tables, _table_exists
    from sqlalchemy import text as sa_text

    ensure_content_items_tables()
    # Second call: must succeed (CREATE TABLE / CREATE INDEX 都不该再报).
    ensure_content_items_tables()

    assert _table_exists("content_items") is True
    assert _table_exists("content_artifacts") is True

    expected = {
        "content_items": [
            "ix_content_items_tenant_id",
            "ix_content_items_user_id",
            "ix_content_items_content_type",
            "ix_content_items_status",
            "ix_content_items_wx_account_id",
            "ix_content_items_wx_draft_id",
            "ix_content_items_wx_publish_id",
            "ix_content_items_workflow_run_id",
            "ix_content_items_scheduled_at",
        ],
        "content_artifacts": [
            "ix_content_artifacts_tenant_id",
            "ix_content_artifacts_content_id",
            "ix_content_artifacts_kind",
        ],
    }
    from lumen_core.database import engine

    for table, idx_names in expected.items():
        with engine.connect() as conn:
            rows = conn.execute(
                sa_text(
                    "SELECT INDEX_NAME FROM INFORMATION_SCHEMA.STATISTICS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t"
                ),
                {"t": table},
            ).fetchall()
        present = {r[0] for r in rows}
        for idx_name in idx_names:
            assert idx_name in present, (
                f"{table} 缺少索引 {idx_name}(ensure_content_items_tables 应补齐)"
            )


def test_ensure_agent_memory_blocks_table_is_idempotent():
    """P2-1: 分层记忆块表的建表迁移必须幂等。

    ``Base.metadata.create_all`` 对已存在的表是 no-op,但这个测试锁住
    两件事:

    1. 跑两遍不抛(1061 Duplicate key / 1060 Duplicate column 那一类);
    2. 表真的建出来了 —— ``agent_memory_blocks`` 带着 scope / block_type
       / 版本链 / 失效标记这几组列,以及"条件唯一"那个 unique index。

    条件唯一(index ``uq_amb_slot_version``)是整个 core 版本链的地基:
    core 行 ``slot_key`` 非空 → 同一 (tenant, scope, scope_key, label,
    version) 唯一;recall / archival 行 ``slot_key`` 为 NULL → MySQL 允许
    多行。索引没了,core 块就会出现两条同 label 的生效行。
    """
    from lumen_core.database import (
        ensure_agent_memory_blocks_table,
        engine,
    )
    from sqlalchemy import text as sa_text

    ensure_agent_memory_blocks_table()
    # 第二遍必须成功。
    ensure_agent_memory_blocks_table()

    with engine.connect() as conn:
        cols = {
            r[0]
            for r in conn.execute(
                sa_text(
                    "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'agent_memory_blocks'"
                )
            ).fetchall()
        }
        idx_names = {
            r[0]
            for r in conn.execute(
                sa_text(
                    "SELECT INDEX_NAME FROM INFORMATION_SCHEMA.STATISTICS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'agent_memory_blocks'"
                )
            ).fetchall()
        }

    assert cols, "agent_memory_blocks 表没建出来"
    for expected in (
        "scope",
        "scope_key",
        "block_type",
        "label",
        "content",
        "version",
        "slot_key",
        "superseded_by",
        "invalidated_at",
        "session_id",
        "turn_id",
        "content_ref",
        "importance",
    ):
        assert expected in cols, f"agent_memory_blocks 缺列 {expected}"

    assert "uq_amb_slot_version" in idx_names, (
        "条件唯一索引 uq_amb_slot_version 缺失 —— core 版本链会写出重复生效行"
    )


def test_ensure_agent_reflections_tables_is_idempotent():
    """P2-3: 情节记忆两张表的建表迁移必须幂等。

    跑两遍不抛(1061 Duplicate key 那一类),并且两张表都真的建出来了:

    - ``agent_reflections`` —— 一行一条教训,带着作用域(scope +
      scope_key)、试次序号(trial_seq)、存活试次数(ttl_trials);
    - ``agent_reflection_counters`` —— 作用域内的试次计数器,TTL 的
      "当前试次"从这里读。

    计数器上的唯一索引 ``uq_arc_scope`` 是地基:没有它,同一个作用域
    会写出两行计数器,试次序号就会分叉,TTL 跟着算错。
    """
    from lumen_core.database import (
        ensure_agent_reflections_tables,
        engine,
    )
    from sqlalchemy import text as sa_text

    ensure_agent_reflections_tables()
    # 第二遍必须成功。
    ensure_agent_reflections_tables()

    def _columns(table: str) -> set:
        with engine.connect() as conn:
            return {
                r[0]
                for r in conn.execute(
                    sa_text(
                        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() "
                        "AND TABLE_NAME = :t"
                    ),
                    {"t": table},
                ).fetchall()
            }

    def _indexes(table: str) -> set:
        with engine.connect() as conn:
            return {
                r[0]
                for r in conn.execute(
                    sa_text(
                        "SELECT INDEX_NAME FROM INFORMATION_SCHEMA.STATISTICS "
                        "WHERE TABLE_SCHEMA = DATABASE() "
                        "AND TABLE_NAME = :t"
                    ),
                    {"t": table},
                ).fetchall()
            }

    cols = _columns("agent_reflections")
    assert cols, "agent_reflections 表没建出来"
    for expected in (
        "scope",
        "scope_key",
        "task_class",
        "trial_id",
        "trial_seq",
        "ttl_trials",
        "content",
        "failure_kind",
        "evaluator_score",
        "invalidated_at",
        "invalidated_reason",
    ):
        assert expected in cols, f"agent_reflections 缺列 {expected}"

    counter_cols = _columns("agent_reflection_counters")
    assert counter_cols, "agent_reflection_counters 表没建出来"
    for expected in ("scope", "scope_key", "trial_seq"):
        assert expected in counter_cols, (
            f"agent_reflection_counters 缺列 {expected}"
        )

    assert "uq_arc_scope" in _indexes("agent_reflection_counters"), (
        "唯一索引 uq_arc_scope 缺失 —— 同一作用域会写出两行计数器,试次序号分叉"
    )


def test_ensure_skill_versions_table_is_idempotent():
    """P2-4: 技能版本历史表的建表迁移必须幂等。

    跑两遍不抛(1061 Duplicate key 那一类),并且表真的建出来了:
    ``skill_versions`` —— 一行一个版本的**内容快照**(append-only),
    带着 version / 正文字段 / change_note。

    唯一索引 ``uq_skill_versions_skill_version`` 是地基:同一技能的同一
    版本只能有一条,否则"幂等补基线快照"会写出重复行,回滚时不知道该取哪条。
    """
    from lumen_core.database import (
        ensure_skill_versions_table,
        engine,
    )
    from sqlalchemy import text as sa_text

    ensure_skill_versions_table()
    # 第二遍必须成功。
    ensure_skill_versions_table()

    def _columns(table: str) -> set:
        with engine.connect() as conn:
            return {
                r[0]
                for r in conn.execute(
                    sa_text(
                        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() "
                        "AND TABLE_NAME = :t"
                    ),
                    {"t": table},
                ).fetchall()
            }

    def _indexes(table: str) -> set:
        with engine.connect() as conn:
            return {
                r[0]
                for r in conn.execute(
                    sa_text(
                        "SELECT INDEX_NAME FROM INFORMATION_SCHEMA.STATISTICS "
                        "WHERE TABLE_SCHEMA = DATABASE() "
                        "AND TABLE_NAME = :t"
                    ),
                    {"t": table},
                ).fetchall()
            }

    version_cols = _columns("skill_versions")
    assert version_cols, "skill_versions 表没建出来"
    for expected in (
        "skill_id",
        "tenant_id",
        "version",
        "name",
        "description",
        "category",
        "content",
        "type",
        "change_note",
        "created_by",
    ):
        assert expected in version_cols, f"skill_versions 缺列 {expected}"

    assert "uq_skill_versions_skill_version" in _indexes("skill_versions"), (
        "唯一索引 uq_skill_versions_skill_version 缺失 —— 同一版本会写出多行快照"
    )


def test_ensure_skill_dependencies_table_is_idempotent():
    """P2-4: 技能依赖边表的建表迁移必须幂等。

    跑两遍不抛,并且 ``skill_dependencies`` 真的建出来了:依赖边 +
    版本钉住。

    唯一索引 ``uq_skill_dependency_edge`` 是地基:同一对 (父, 子) 只有
    一条边(重复声明 = 改钉子,不是加第二条边)。
    """
    from lumen_core.database import (
        ensure_skill_dependencies_table,
        engine,
    )
    from sqlalchemy import text as sa_text

    ensure_skill_dependencies_table()
    # 第二遍必须成功。
    ensure_skill_dependencies_table()

    def _columns(table: str) -> set:
        with engine.connect() as conn:
            return {
                r[0]
                for r in conn.execute(
                    sa_text(
                        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() "
                        "AND TABLE_NAME = :t"
                    ),
                    {"t": table},
                ).fetchall()
            }

    def _indexes(table: str) -> set:
        with engine.connect() as conn:
            return {
                r[0]
                for r in conn.execute(
                    sa_text(
                        "SELECT INDEX_NAME FROM INFORMATION_SCHEMA.STATISTICS "
                        "WHERE TABLE_SCHEMA = DATABASE() "
                        "AND TABLE_NAME = :t"
                    ),
                    {"t": table},
                ).fetchall()
            }

    dep_cols = _columns("skill_dependencies")
    assert dep_cols, "skill_dependencies 表没建出来"
    for expected in ("skill_id", "depends_on_skill_id", "pinned_version"):
        assert expected in dep_cols, f"skill_dependencies 缺列 {expected}"

    assert "uq_skill_dependency_edge" in _indexes("skill_dependencies"), (
        "唯一索引 uq_skill_dependency_edge 缺失 —— 同一对依赖会写出多条边"
    )


def test_ensure_agent_team_runs_archived_at_is_idempotent():
    """P2-6: 团队 run 表的 retention 软删列迁移必须幂等。

    D2 决策(2026-12-12)定了"agent run 保留完整 30 天 + 超期归档",
    P0-2 落地时给 ``agent_runs`` / ``agent_steps`` 加了 ``archived_at``,
    但 P2-5 新增的 ``agent_team_runs`` 漏了 —— retention 的软删逻辑
    依赖这一列,没有它这张表既不会被归档也不会被硬删,只增不减。

    跑两遍不抛(1060 Duplicate column / 1061 Duplicate key 那一类),
    并且列 + 索引都真的建出来了:

    - ``archived_at`` —— NULL = 活跃,retention 打到保留期就置 NOW();
    - ``idx_atr_archived (archived_at, created_at)`` —— retention 的软删
      扫描是 ``WHERE created_at < ? AND archived_at IS NULL``,没索引就是
      全表 scan。列序按"等值列在前、范围列在后"排。
    """
    from lumen_core.database import (
        ensure_agent_team_runs_archived_at,
        engine,
    )
    from sqlalchemy import text as sa_text

    ensure_agent_team_runs_archived_at()
    # 第二遍必须成功 —— 每次 uvicorn boot 都会重跑这个迁移。
    ensure_agent_team_runs_archived_at()
    ensure_agent_team_runs_archived_at()

    def _columns(table: str) -> set:
        with engine.connect() as conn:
            return {
                r[0]
                for r in conn.execute(
                    sa_text(
                        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() "
                        "AND TABLE_NAME = :t"
                    ),
                    {"t": table},
                ).fetchall()
            }

    def _index_columns(table: str, index: str) -> list:
        with engine.connect() as conn:
            return [
                r[0]
                for r in conn.execute(
                    sa_text(
                        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.STATISTICS "
                        "WHERE TABLE_SCHEMA = DATABASE() "
                        "AND TABLE_NAME = :t AND INDEX_NAME = :i "
                        "ORDER BY SEQ_IN_INDEX"
                    ),
                    {"t": table, "i": index},
                ).fetchall()
            ]

    cols = _columns("agent_team_runs")
    assert cols, "agent_team_runs 表不存在(先跑 ensure_agent_team_runs_table)"
    assert "archived_at" in cols, "archived_at 列没建出来"

    idx_cols = _index_columns("agent_team_runs", "idx_atr_archived")
    assert idx_cols == ["archived_at", "created_at"], (
        f"索引 idx_atr_archived 列序不对: {idx_cols}"
    )


def test_ensure_agent_team_runs_list_index_is_idempotent():
    """P2-5 复核(中-3): run 列表页的查询索引迁移必须幂等且列序正确。

    run 列表页的主查询形状是::

        WHERE team_id = ? AND tenant_id = ? AND archived_at IS NULL
        ORDER BY created_at DESC

    三个等值列在前、排序列在后,索引才能同时吃掉 WHERE 和 ORDER BY。
    旧索引 ``idx_run_team_status(team_id, status, created_at)`` 的 status
    夹在中间且默认查询不带 status → 用不上排序,退化成 filesort。

    跑三遍不抛(MySQL 1061 Duplicate key name),并且索引真的建出来了:
    """
    from lumen_core.database import (
        ensure_agent_team_runs_list_index,
        engine,
    )
    from sqlalchemy import text as sa_text

    ensure_agent_team_runs_list_index()
    # 第二、三遍必须成功 —— 每次 uvicorn boot 都会重跑这个迁移。
    ensure_agent_team_runs_list_index()
    ensure_agent_team_runs_list_index()

    def _index_columns(table: str, index: str) -> list:
        with engine.connect() as conn:
            return [
                r[0]
                for r in conn.execute(
                    sa_text(
                        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.STATISTICS "
                        "WHERE TABLE_SCHEMA = DATABASE() "
                        "AND TABLE_NAME = :t AND INDEX_NAME = :i "
                        "ORDER BY SEQ_IN_INDEX"
                    ),
                    {"t": table, "i": index},
                ).fetchall()
            ]

    idx_cols = _index_columns(
        "agent_team_runs", "idx_run_team_tenant_arch_created"
    )
    assert idx_cols == [
        "team_id",
        "tenant_id",
        "archived_at",
        "created_at",
    ], f"索引 idx_run_team_tenant_arch_created 列序不对: {idx_cols}"


def test_ensure_agent_team_runs_client_run_id_is_idempotent():
    """P2-5 复核(中-4): 幂等键列 + 唯一索引的迁移必须幂等且列序正确。

    ``POST /runs`` 的 ``Idempotency-Key`` 头落到
    ``agent_team_runs.client_run_id``,靠唯一索引
    ``uq_run_tenant_client_run_id (tenant_id, client_run_id)`` 保证
    「同一租户内同一个 key 只有一条 run」。

    跑三遍不抛(MySQL 1060 Duplicate column / 1061 Duplicate key name),
    并且列 / 索引真的建出来了。
    """
    from lumen_core.database import (
        ensure_agent_team_runs_client_run_id,
        engine,
    )
    from sqlalchemy import text as sa_text

    ensure_agent_team_runs_client_run_id()
    # 第二、三遍必须成功 —— 每次 uvicorn boot 都会重跑这个迁移。
    ensure_agent_team_runs_client_run_id()
    ensure_agent_team_runs_client_run_id()

    with engine.connect() as conn:
        cols = [
            r[0]
            for r in conn.execute(
                sa_text(
                    "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'agent_team_runs'"
                )
            ).fetchall()
        ]
        idx_rows = conn.execute(
            sa_text(
                "SELECT COLUMN_NAME, NON_UNIQUE FROM "
                "INFORMATION_SCHEMA.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'agent_team_runs' "
                "AND INDEX_NAME = 'uq_run_tenant_client_run_id' "
                "ORDER BY SEQ_IN_INDEX"
            )
        ).fetchall()

    assert "client_run_id" in cols, "client_run_id 列没建出来"
    assert [r[0] for r in idx_rows] == ["tenant_id", "client_run_id"], (
        f"唯一索引列序不对: {idx_rows}"
    )
    # NON_UNIQUE = 0 → 是唯一索引(幂等靠它兜底)。
    assert all(r[1] == 0 for r in idx_rows), (
        f"uq_run_tenant_client_run_id 不是唯一索引: {idx_rows}"
    )


def test_ensure_agent_team_runs_exec_owner_is_idempotent():
    """评审 新发现①: 跨进程执行租约列的迁移必须幂等且列真的建出来。

    ``agent_team_runs.exec_owner`` 是 MySQL 层 CAS 闸门的载体(见
    ``lumen_services/agents/exec_gate.py``)。这个 ``ensure_*`` 每次
    uvicorn 启动都会跑 —— 第二次跑还去 ADD COLUMN 就会撞 MySQL 1060
    "Duplicate column name",把服务起不来。

    跑三遍不抛,并且列真的建出来了、类型是 VARCHAR(64)(owner token
    最长 64 字符,超了会被 MySQL 截断 → 两个不同的 owner 撞成同一个)。
    """
    from lumen_core.database import (
        ensure_agent_team_runs_exec_owner,
        engine,
    )
    from sqlalchemy import text as sa_text

    ensure_agent_team_runs_exec_owner()
    # 第二、三遍必须成功 —— 每次 uvicorn boot 都会重跑这个迁移。
    ensure_agent_team_runs_exec_owner()
    ensure_agent_team_runs_exec_owner()

    with engine.connect() as conn:
        rows = conn.execute(
            sa_text(
                "SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, "
                "IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'agent_team_runs' "
                "AND COLUMN_NAME = 'exec_owner'"
            )
        ).fetchall()

    assert rows, "exec_owner 列没建出来"
    name, data_type, max_len, nullable = rows[0]
    assert data_type == "varchar", f"exec_owner 类型不对: {data_type}"
    assert int(max_len) == 64, f"exec_owner 长度不对: {max_len}"
    assert nullable == "YES", "exec_owner 必须可空(NULL = 没人执行)"


def test_ensure_model_configs_verifier_flag_is_idempotent():
    """P1-3: ``model_configs.is_verifier`` 迁移必须幂等。

    这个 ``ensure_*`` 每次 uvicorn 启动都会跑 —— 第二次跑还去 ADD COLUMN
    就会撞 MySQL 1060 "Duplicate column name",把服务起不来。
    """
    ensure_model_configs_verifier_flag()
    # 第二次调用必须不抛(列已在 → 直接 return)。
    ensure_model_configs_verifier_flag()


def test_ensure_llm_call_logs_context_ledger_is_idempotent():
    """S0: ``llm_call_logs.context_ledger`` 迁移必须幂等且列真的建出来。

    上下文账本(``lumen_services/context_ledger.py``)按段记录一次请求的
    prompt 体积 —— 这一列是落点。列**可空**:账本开关关着时是 NULL,
    老行不受影响(H3:只加不改)。

    这个 ``ensure_*`` 每次 uvicorn 启动都会跑 —— 第二次跑还去 ADD COLUMN
    就会撞 MySQL 1060 "Duplicate column name",把服务起不来。
    """
    from lumen_core.database import ensure_llm_call_logs_context_ledger, engine
    from sqlalchemy import text as sa_text

    ensure_llm_call_logs_context_ledger()
    # 第二遍必须成功 —— 每次 uvicorn boot 都会重跑这个迁移。
    ensure_llm_call_logs_context_ledger()
    ensure_llm_call_logs_context_ledger()

    with engine.connect() as conn:
        rows = conn.execute(
            sa_text(
                "SELECT COLUMN_NAME, IS_NULLABLE, DATA_TYPE FROM "
                "INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'llm_call_logs' "
                "AND COLUMN_NAME = 'context_ledger'"
            )
        ).fetchall()

    assert rows, "context_ledger 列没建出来"
    assert rows[0][1] == "YES", f"context_ledger 必须可空: {rows[0]}"
    assert rows[0][2].lower() == "json", f"context_ledger 必须是 JSON 列: {rows[0]}"


def test_ensure_agents_context_budget_enforced_is_idempotent():
    """S5: ``agents.context_budget_enforced`` 迁移必须幂等且列真的建出来。

    per-agent 的上下文预算强制降级开关是**三态** —— 存量行必须全是
    NULL(继承全局开关),这样 S5 之前的行为逐字节不变(H1)。

    列**可空**:全局开关关着时是 NULL,老行不受影响(H3:只加不改)。

    这个 ``ensure_*`` 每次 uvicorn 启动都会跑 —— 第二次跑还去 ADD COLUMN
    就会撞 MySQL 1060 "Duplicate column name",把服务起不来。
    """
    from lumen_core.database import ensure_agents_context_budget_enforced, engine
    from sqlalchemy import text as sa_text

    ensure_agents_context_budget_enforced()
    # 第二遍必须成功 —— 每次 uvicorn boot 都会重跑这个迁移。
    ensure_agents_context_budget_enforced()
    ensure_agents_context_budget_enforced()

    with engine.connect() as conn:
        rows = conn.execute(
            sa_text(
                "SELECT COLUMN_NAME, IS_NULLABLE, DATA_TYPE FROM "
                "INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'agents' "
                "AND COLUMN_NAME = 'context_budget_enforced'"
            )
        ).fetchall()

    assert rows, "context_budget_enforced 列没建出来"
    assert rows[0][1] == "YES", f"context_budget_enforced 必须可空: {rows[0]}"
    assert rows[0][2].lower() in {"tinyint", "boolean"}, (
        f"context_budget_enforced 必须是布尔列: {rows[0]}"
    )


def test_ensure_agents_created_by_is_idempotent():
    """2026-12-22: ``agents.created_by`` 迁移必须幂等,且列/索引/FK 都建出来。

    这是**归属标注**(谁建的 agent),不是访问控制 —— agent 是租户内共享的
    协作资源,可见性只按 ``tenant_id`` 判定。

    三个坑都在这里被钉死:

    1. **列可空** —— 存量行全是 NULL。不给存量行编造创建者(那是伪造审计信息)。
    2. **索引名必须与 ORM 一致** —— ``ix_agents_created_by``(ORM ``index=True``
       生成的名字)。名字对不上,``create_tables()`` 建出来的新库和
       ``ensure_*()`` 迁移过的老库就是两套 schema(Phase 1 3.4 的教训)。
    3. **FK 必须是 ``ON DELETE SET NULL``** —— 删用户时把归属置空,而不是让
       FK 1451 把删用户请求打成 500。

    这个 ``ensure_*`` 每次 uvicorn 启动都会跑 —— 第二遍再 ADD COLUMN 就会撞
    MySQL 1060 "Duplicate column name",把服务起不来。
    """
    from lumen_core.database import ensure_agents_created_by, engine
    from sqlalchemy import text as sa_text

    ensure_agents_created_by()
    # 第二遍必须成功 —— 每次 uvicorn boot 都会重跑这个迁移。
    ensure_agents_created_by()
    ensure_agents_created_by()

    with engine.connect() as conn:
        rows = conn.execute(
            sa_text(
                "SELECT COLUMN_NAME, IS_NULLABLE, DATA_TYPE FROM "
                "INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'agents' "
                "AND COLUMN_NAME = 'created_by'"
            )
        ).fetchall()

    assert rows, "agents.created_by 列没建出来"
    assert rows[0][1] == "YES", f"created_by 必须可空(存量行留 NULL): {rows[0]}"
    assert rows[0][2].lower() == "int", f"created_by 必须是 int: {rows[0]}"

    with engine.connect() as conn:
        idx = conn.execute(
            sa_text(
                "SELECT INDEX_NAME FROM INFORMATION_SCHEMA.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'agents' AND COLUMN_NAME = 'created_by'"
            )
        ).fetchall()
    assert ("ix_agents_created_by",) in idx, (
        f"索引名必须是 ix_agents_created_by(与 ORM index=True 一致): {idx}"
    )

    with engine.connect() as conn:
        fks = conn.execute(
            sa_text(
                "SELECT CONSTRAINT_NAME, DELETE_RULE FROM "
                "INFORMATION_SCHEMA.REFERENTIAL_CONSTRAINTS "
                "WHERE CONSTRAINT_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'agents'"
            )
        ).fetchall()
    fk = [f for f in fks if f[0] == "fk_agents_created_by"]
    assert fk, f"fk_agents_created_by 约束缺失: {fks}"
    assert fk[0][1] == "SET NULL", (
        f"fk_agents_created_by 必须是 ON DELETE SET NULL(删用户不能 500): {fk[0]}"
    )


def test_ensure_ollama_base_urls_env_driven_resets_legacy_and_is_idempotent():
    """2026-12-18:ollama 模型配置的遗留 seed base_url 必须被归零,且幂等。

    **背景**:2026-09-14 的 incident(commit ``5c96528``)—— seed 脚本把
    ``nomic-embed-text`` 的 base_url 写死成 ``http://localhost:11434``。
    host 直连是对的,但 docker compose 起的 celery worker 容器里
    ``localhost`` 不是 ollama → KB 上传后 embed 阶段全量
    ``ConnectionError``,19 个 chunk 全 failed。

    正确契约:**base_url 留空(NULL)→ 由 ``OLLAMA_API_BASE`` 决定**
    (host=localhost:11434,容器=ollama:11434)。

    老库的遗留值不会被 seed 的幂等路径 reset 掉 —— 修法一度退化成
    「手动 UPDATE 一条 SQL」。本迁移把那一步固化下来,所以这里必须验:

    1. 遗留字面量的行 → 归零成 NULL;
    2. **别的值不动**(admin 手动配的远端地址、非 11434 端口的本地实例);
    3. 跑第二遍不抛、也不再有行被改(幂等)。

    **注意**:这个测试跑的是真迁移,会顺带把 dev DB 里**存量**的遗留行
    (比如 ``qwen2.5:0.5b``)也归零 —— 那正是迁移的职责,收敛方向是
    单向且幂等的(host 上算出来的地址逐字节不变)。测试自己造的两行
    在 finally 里删干净。
    """
    from sqlalchemy import text as sa_text

    from lumen_core.database import engine, ensure_ollama_base_urls_env_driven
    from lumen_core.ollama_endpoint import LEGACY_SEED_BASE_URLS

    legacy_url = LEGACY_SEED_BASE_URLS[0]
    # 故意用不会跟别的配置撞的 model_name,跑完删掉(dev DB 零污染)。
    legacy_name = "__test_ollama_legacy_base_url__"
    custom_name = "__test_ollama_custom_base_url__"
    custom_url = "http://192.168.99.99:11434"

    with engine.begin() as conn:
        conn.execute(
            sa_text(
                "DELETE FROM model_configs WHERE name IN (:a, :b)"
            ),
            {"a": legacy_name, "b": custom_name},
        )
        # is_active=0 → dedup_key 是 NULL → 不撞 (tenant_id, dedup_key) 唯一索引
        conn.execute(
            sa_text(
                "INSERT INTO model_configs "
                "(name, model_type, model_name, base_url, api_key, "
                " is_active, is_chat, is_embedding, tenant_id) "
                "VALUES (:n, 'ollama', 'legacy-test-model', :u, 'ollama', "
                "        0, 0, 0, 1)"
            ),
            {"n": legacy_name, "u": legacy_url},
        )
        conn.execute(
            sa_text(
                "INSERT INTO model_configs "
                "(name, model_type, model_name, base_url, api_key, "
                " is_active, is_chat, is_embedding, tenant_id) "
                "VALUES (:n, 'ollama', 'custom-test-model', :u, 'ollama', "
                "        0, 0, 0, 1)"
            ),
            {"n": custom_name, "u": custom_url},
        )

    try:
        ensure_ollama_base_urls_env_driven()
        # 第二次必须成功 —— 每次 uvicorn boot 都会重跑这个迁移。
        ensure_ollama_base_urls_env_driven()
        ensure_ollama_base_urls_env_driven()

        with engine.connect() as conn:
            rows = conn.execute(
                sa_text(
                    "SELECT name, base_url FROM model_configs "
                    "WHERE name IN (:a, :b)"
                ),
                {"a": legacy_name, "b": custom_name},
            ).fetchall()
        got = {r[0]: r[1] for r in rows}

        assert legacy_name in got, "遗留行不见了 —— 测试数据没插进去"
        assert got[legacy_name] is None, (
            f"遗留的 {legacy_url} 没被归零: {got[legacy_name]!r}"
        )
        assert got.get(custom_name) == custom_url, (
            f"非遗留值被误改了 —— admin 手动配的地址必须原样保留: "
            f"{got.get(custom_name)!r}"
        )
    finally:
        with engine.begin() as conn:
            conn.execute(
                sa_text("DELETE FROM model_configs WHERE name IN (:a, :b)"),
                {"a": legacy_name, "b": custom_name},
            )
