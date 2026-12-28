from typing import Any, Optional, cast

from sqlalchemy import Table, create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from lumen_core.config import settings

engine = create_engine(
    settings.DATABASE_URL,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def wait_for_database(
    *,
    timeout_seconds: float = 300.0,
    initial_delay_seconds: float = 2.0,
    max_delay_seconds: float = 15.0,
) -> bool:
    """Block until the database answers a trivial query; return False on timeout.

    用途:应用启动(``lumen_main._lifespan``)在跑 ``ensure_*`` 迁移**之前**
    先等数据库就绪。

    为什么需要:``docker compose`` 的 ``depends_on: condition: service_healthy``
    只在**容器首次创建**时生效。Docker Desktop / 宿主重启后所有容器会被
    一起拉起来,**不重新遵守依赖顺序也不等健康** —— 此时后端往往比 MySQL
    先跑起来,而 MySQL 还在做 XA crash recovery(实测 ~100 秒)。

    没有这个等待时,后端的 lifespan 直接抛
    ``OperationalError: (2003, "Can't connect to MySQL server")``,
    worker 进程死掉;但容器里跑的是 ``uvicorn --reload`` —— reloader 父进程
    还活着,容器状态一直是 "Up",端口却不监听。Docker 的
    ``restart: unless-stopped`` 只在**进程退出**时触发,这里进程没退出,
    于是整个后端**静默死掉**,只能人工 ``docker compose restart backend``。

    这里改成"等 + 退避重试",让后端在数据库就绪后自动恢复,不需要人工介入。

    Args:
        timeout_seconds: 最长等待秒数,超时返回 False(由调用方决定是否放弃)。
        initial_delay_seconds: 首次重试前的等待秒数。
        max_delay_seconds: 退避上限秒数。

    Returns:
        True = 数据库已就绪;False = 超时仍未就绪。
    """
    import logging
    import time

    logger = logging.getLogger(__name__)
    deadline = time.monotonic() + timeout_seconds
    delay = initial_delay_seconds
    attempt = 0

    while True:
        attempt += 1
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            if attempt > 1:
                logger.info(
                    "数据库已就绪(重试 %d 次后成功)", attempt - 1,
                )
            return True
        except Exception as exc:  # noqa: BLE001 —— 任何连接异常都重试
            if time.monotonic() >= deadline:
                logger.error(
                    "等待数据库超时(%.0f 秒,尝试 %d 次): %s",
                    timeout_seconds, attempt, exc,
                )
                return False
            logger.warning(
                "数据库还没就绪(第 %d 次尝试,%.1f 秒后重试): %s",
                attempt, delay, exc,
            )
            time.sleep(delay)
            # 指数退避,但不超过上限
            delay = min(delay * 2, max_delay_seconds)


class Base(DeclarativeBase):
    """Declarative base for every ORM model in the project.

    用 SQLAlchemy 2.0 的 ``DeclarativeBase`` 而不是老的 ``declarative_base()``:
    前者是**静态可分析**的类,mypy / pyright 能直接看懂 ``Mapped[T]`` 注解
    和 ``__init__(**kwargs)``;后者是运行时动态生成的类,类型检查器只能当成
    ``Any``。

    这也是 SQLAlchemy 官方文档给 2.0 项目的推荐写法 —— 官方同时把
    ``sqlalchemy.ext.mypy.plugin`` 标成了 DEPRECATED:那个插件只认 1.x 风格的
    ``Column()``,认不了 2.0 的 ``mapped_column()``,留着反而会让 mypy 报
    一堆假的 "Unexpected keyword argument"。详见 ``backend/mypy.ini``。
    """


def create_tables():
    Base.metadata.create_all(bind=engine)


def _create_table(model: Any) -> None:
    """只建一张表(幂等 —— 第二次跑是 no-op)。

    ``Model.__table__`` 的类型注解是 ``FromClause``(SQLAlchemy 对
    ``DeclarativeBase`` 的通用声明,拿不准运行时到底是 Table 还是
    Select),但 ``create_all(tables=[...])`` 的签名要的是 ``Table``。
    这里 cast 一次 —— 运行时它就是 ``Table``,不用 ``cast`` 的话 mypy
    会报 20 多条 "List item 0 has incompatible type FromClause"。

    Args:
        model: ORM 模型类(如 ``Workspace``)。
    """
    Base.metadata.create_all(bind=engine, tables=[cast(Table, model.__table__)])


def _column_exists(table_name: str, column_name: str) -> bool:
    """Check if a column exists on a table in the current MySQL database.
    Idempotent migration helper for cases where Alembic isn't set up yet.
    """
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = :t AND COLUMN_NAME = :c"
            ),
            {"t": table_name, "c": column_name},
        ).scalar()
    return bool(row and row > 0)


def _column_definition(table_name: str, column_name: str) -> Optional[tuple[str, str]]:
    """Return ``(DATA_TYPE, IS_NULLABLE)`` of a column, or None if absent.

    ``Optional``/``tuple`` 需要 from typing import Optional —— 见文件头。
    用于"列的定义是不是已经是目标状态"的判据,避免每次启动都无条件
    ALTER(ALTER 会拿 exclusive metadata lock,和并发事务互相等死)。
    """
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT DATA_TYPE, IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = :t AND COLUMN_NAME = :c"
            ),
            {"t": table_name, "c": column_name},
        ).fetchone()
    if row is None:
        return None
    return row[0], row[1]


def _index_exists(table_name: str, index_name: str) -> bool:
    """Check if an index exists on a table in the current MySQL database.

    Mirror of ``_column_exists`` for indexes. ``CREATE INDEX`` is not
    idempotent in MySQL (it raises 1061 "Duplicate key name" on the
    second call), so every ensure_* migration that creates an index
    must guard it with this helper.
    """
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = :t AND INDEX_NAME = :i"
            ),
            {"t": table_name, "i": index_name},
        ).scalar()
    return bool(row and row > 0)


def _index_matches(
    table_name: str, index_name: str, columns: list[str], *, unique: bool
) -> bool:
    """Check that ``index_name`` exists, has the expected uniqueness, and covers exactly ``columns``.

    ``unique=True`` → 要求是 UNIQUE 索引;``unique=False`` → 要求是普通索引
    (UNIQUE 也能服务查找,但基列上残留 UNIQUE 会把"软删后可复用"打死,
    所以查普通索引时必须严格判 NON_UNIQUE=1)。

    列顺序敏感:迁移建的是复合 UNIQUE ``(tenant_id, dedup_key)``,顺序
    不同说明这个索引不是迁移建的那一个,需要重建。
    """
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT NON_UNIQUE, COLUMN_NAME FROM INFORMATION_SCHEMA.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = :t AND INDEX_NAME = :i "
                "ORDER BY SEQ_IN_INDEX"
            ),
            {"t": table_name, "i": index_name},
        ).fetchall()
    if not rows:
        return False
    # NON_UNIQUE=0 → 唯一索引
    is_unique = not rows[0][0]
    if is_unique != unique:
        return False
    return [r[1] for r in rows] == list(columns)


def _unique_index_matches(
    table_name: str, index_name: str, columns: list[str]
) -> bool:
    """Check that ``index_name`` exists, is UNIQUE, and covers exactly ``columns``.

    Phase 1 3.4 的 dedup 迁移必须拿这个当"已完成"判据,而不是
    "dedup 列是否存在" —— ORM 里也声明了 ``Computed`` dedup 列,
    ``create_tables()`` 建表时就把列建出来了,只看列会永远短路 return,
    UNIQUE 索引一次都建不上(软删后 email/name 可复用等于没上线)。
    """
    return _index_matches(table_name, index_name, columns, unique=True)


def _index_trailing_col_desc(table_name: str, index_name: str) -> bool:
    """Check if the LAST column in the given composite index has DESC
    ordering (i.e. ``COLLATION = 'D'`` in ``INFORMATION_SCHEMA.STATISTICS``).

    MySQL 8.0+ supports descending indexes natively. ``COLLATION='A'`` means
    ascending (the default), ``COLLATION='D'`` means descending, ``NULL``
    means the column is non-sortable (e.g. on a non-indexed expression
    in older MySQL versions — not relevant here).

    Returns:

    - ``True`` if the index does NOT exist (nothing to fix; the
      ``ensure_*`` table-creation migration will create it with DESC
      on a fresh DB).
    - ``True`` if the index exists AND the trailing column has
      ``COLLATION='D'`` (already correct, migration is a no-op).
    - ``False`` if the index exists but the trailing column is still
      ASC — the caller should DROP and re-CREATE the index with DESC.

    Used by ``ensure_external_apps_indexes_desc`` to upgrade the
    composite indexes on ``external_apps`` / ``external_visitors`` to
    have DESC on the trailing column, per ExternalChat spec § 4.1 /
    § 4.2.
    """
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT COLLATION FROM INFORMATION_SCHEMA.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = :t AND INDEX_NAME = :i "
                "ORDER BY SEQ_IN_INDEX DESC LIMIT 1"
            ),
            {"t": table_name, "i": index_name},
        ).fetchall()
    if not rows:
        # Index doesn't exist → nothing to fix. The ensure_* table
        # creation migration will create it with DESC on a fresh DB.
        return True
    return rows[0][0] == "D"


def _table_exists(table_name: str) -> bool:
    """Check if a table exists in the current MySQL database.

    Mirror of ``_column_exists`` / ``_index_exists`` for tables. Used
    by ``ensure_conversations_external_fks`` to add the DB-level FK
    constraint only after Task 3 has created the ``external_apps`` /
    ``external_visitors`` tables. Before Task 3 lands, the referenced
    table doesn't exist and any ``ADD CONSTRAINT FOREIGN KEY`` would
    fail with 1216 ("Cannot add foreign key constraint" on first run
    because the referenced table is missing). Checking first makes
    the migration safe to run regardless of task ordering.
    """
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = :t"
            ),
            {"t": table_name},
        ).scalar()
    return bool(row and row > 0)


def _fk_exists(table_name: str, constraint_name: str) -> bool:
    """Check if a foreign key constraint exists on a table in the current
    MySQL database.

    Mirror of ``_column_exists`` / ``_index_exists`` for FK constraints.
    ``ALTER TABLE ... ADD CONSTRAINT FOREIGN KEY`` is not idempotent in
    MySQL (it raises 1826 "Duplicate foreign key constraint" on the second
    call), so every ``ensure_*`` migration that adds an FK must guard it
    with this helper.

    MySQL stores constraint names in ``INFORMATION_SCHEMA.TABLE_CONSTRAINTS``
    using the case from the original DDL, but identifier comparison is
    collation-driven (default ``utf8mb4_0900_ai_ci`` is case-insensitive).
    We still wrap both sides in ``LOWER()`` to make the helper explicit
    and resilient to non-default collations.
    """
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = :t "
                "AND CONSTRAINT_TYPE = 'FOREIGN KEY' "
                "AND LOWER(CONSTRAINT_NAME) = LOWER(:c)"
            ),
            {"t": table_name, "c": constraint_name},
        ).scalar()
    return bool(row and row > 0)


def ensure_workflow_runs_trigger_source() -> None:
    """Add ``trigger_source`` to ``workflow_runs`` if it's missing.
    Backfills existing rows with 'manual' (the historical default — every
    pre-existing run was triggered via the manual /run endpoint).
    """
    if _column_exists("workflow_runs", "trigger_source"):
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE workflow_runs "
                "ADD COLUMN trigger_source VARCHAR(20) NOT NULL DEFAULT 'manual'"
            )
        )


def ensure_workflow_indexes() -> None:
    """M30a (2026-06-16): composite indexes for the workflow list pages.

    Three indexes cover the dominant filter patterns:

    - ``idx_workflow_tenant_active_created`` — the workflow list endpoint
      sorts by created_at DESC within a tenant + active flag, so MySQL
      can satisfy the query from the index without a filesort.
    - ``idx_workflow_run_workflow_started`` — the run history drawer
      sorts by started_at DESC for one workflow.
    - ``idx_workflow_run_workflow_status`` — ``?status=`` filter on the
      run history page.

    Idempotent: each CREATE INDEX is gated on ``_index_exists`` so the
    function is a no-op on subsequent restarts.
    """
    pairs = [
        (
            "workflows",
            "idx_workflow_tenant_active_created",
            "(tenant_id, is_active, created_at DESC)",
        ),
        (
            "workflow_runs",
            "idx_workflow_run_workflow_started",
            "(workflow_id, started_at DESC)",
        ),
        (
            "workflow_runs",
            "idx_workflow_run_workflow_status",
            "(workflow_id, status)",
        ),
    ]
    with engine.begin() as conn:
        for table, idx_name, cols in pairs:
            if _index_exists(table, idx_name):
                continue
            conn.execute(
                text(f"CREATE INDEX {idx_name} ON {table} {cols}")
            )


def ensure_document_chunks_embedding_status() -> None:
    """Add ``embedding_status`` to ``document_chunks`` if it's missing.

    Existing rows are treated as 'ok' (the historical default — chunks
    that exist were assumed to be embedded). Chunks written by the
    worker after this migration landed will get the real status from
    the embedder.
    """
    if _column_exists("document_chunks", "embedding_status"):
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE document_chunks "
                "ADD COLUMN embedding_status VARCHAR(20) NOT NULL DEFAULT 'ok'"
            )
        )
        # Index speeds up the "where embedding_status = 'ok'" filter
        # in list/search endpoints once the table gets large.
        conn.execute(
            text(
                "CREATE INDEX idx_document_chunks_embedding_status "
                "ON document_chunks (embedding_status)"
            )
        )


def ensure_documents_created_by() -> None:
    """Add ``created_by`` to ``documents`` if it's missing.
    Nullable; old rows are left NULL and will not get notifications
    (acceptable for the v1 rollout)."""
    if _column_exists("documents", "created_by"):
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE documents "
                "ADD COLUMN created_by INT NULL"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX idx_documents_created_by "
                "ON documents (created_by)"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE documents "
                "ADD CONSTRAINT fk_documents_created_by "
                "FOREIGN KEY (created_by) REFERENCES users(id)"
            )
        )


def ensure_documents_storage_columns() -> None:
    """M38.1: add ``asset_storage_key`` + ``storage_backend`` to
    ``documents`` if missing.

    Two new columns supporting the storage backend abstraction:

    - ``asset_storage_key`` (VARCHAR(500) NULL): the storage backend
      key for the document file. NULL on legacy rows — those continue
      to read via the pre-M38.1 ``file_path`` local-disk convention.
      When populated, takes precedence over ``file_path`` at read
      time.
    - ``storage_backend`` (VARCHAR(20) NULL, default ``'local'``):
      which backend produced ``asset_storage_key`` (``local`` /
      ``s3``). NULL is normalised to ``local`` at read time so the
      pre-M38.1 behaviour is preserved.

    Idempotent — each ALTER guards on ``_column_exists``. Safe to
    re-run on every uvicorn boot.

    Spec: ``docs-internal/superpowers/specs/2026-08-26-kb-storage-abstraction.md``
    § 3.1.
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("documents", "asset_storage_key"):
                conn.execute(text(
                    "ALTER TABLE documents "
                    "ADD COLUMN asset_storage_key VARCHAR(500) NULL "
                    "COMMENT 'M38.1 storage key; NULL on legacy rows'"
                ))
                conn.execute(text(
                    "CREATE INDEX idx_documents_asset_storage_key "
                    "ON documents (asset_storage_key(191))"
                ))
            if not _column_exists("documents", "storage_backend"):
                conn.execute(text(
                    "ALTER TABLE documents "
                    "ADD COLUMN storage_backend VARCHAR(20) NULL "
                    "DEFAULT 'local' "
                    "COMMENT 'M38.1 backend: local / s3; NULL ≡ local'"
                ))
                conn.execute(text(
                    "CREATE INDEX idx_documents_storage_backend "
                    "ON documents (storage_backend)"
                ))
    except Exception:
        logger.exception(
            "ensure_documents_storage_columns failed; will retry on next startup"
        )


def ensure_workspaces_table() -> None:
    """M38.2: create ``workspaces`` table + indexes + unique key if missing.

    The table is created via ``Base.metadata.create_all`` (idempotent,
    no-op on the second call) so the column-by-column ALTER pattern
    used elsewhere is not needed for a brand-new table. The unique
    key ``uq_workspaces_tenant_name`` IS added with a
    ``_index_exists`` guard because ``CREATE INDEX`` is not
    idempotent in MySQL.

    On any failure (stale uvicorn worker holding MDL, see
    MEMORY.md "taskkill /F" entry), log and return so app
    startup continues; the next restart will retry.
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        from lumen_models.workspace import Workspace  # noqa: F401
        _create_table(Workspace)
        with engine.begin() as conn:
            if not _index_exists("workspaces", "uq_workspaces_tenant_name"):
                conn.execute(text(
                    "ALTER TABLE workspaces "
                    "ADD CONSTRAINT uq_workspaces_tenant_name "
                    "UNIQUE (tenant_id, name)"
                ))
            if not _index_exists("workspaces", "idx_workspaces_tenant"):
                conn.execute(text(
                    "CREATE INDEX idx_workspaces_tenant "
                    "ON workspaces (tenant_id)"
                ))
    except Exception:
        logger.exception(
            "ensure_workspaces_table failed; will retry on next startup"
        )


def ensure_document_folders_table() -> None:
    """M38.2: create ``document_folders`` table + indexes if missing.

    The tree is enforced via self-FK on ``parent_id`` (created by
    ``Base.metadata.create_all`` because the column declaration
    carries ``ForeignKey(..., ondelete="CASCADE")``). The
    service-layer BFS cascade does the soft delete; this FK is
    only the hard-delete safety net for direct ``DELETE``
    statements that don't go through the service.

    Idempotent. Safe to re-run on every uvicorn boot.

    Spec: ``docs-internal/superpowers/specs/2026-08-26-kb-workspace-folder.md``
    § 3.2.
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        from lumen_models.workspace import DocumentFolder  # noqa: F401
        _create_table(DocumentFolder)
        with engine.begin() as conn:
            # ``Base.metadata.create_all`` already emits the
            # CREATE INDEX for ``__table_args__`` indexes, but the
            # standalone ALTER-gated ones below protect against
            # deployments where the table was hand-created without
            # all the indexes.
            if not _index_exists("document_folders", "idx_folders_kb"):
                conn.execute(text(
                    "CREATE INDEX idx_folders_kb "
                    "ON document_folders (knowledge_base_id)"
                ))
            if not _index_exists("document_folders", "idx_folders_parent"):
                conn.execute(text(
                    "CREATE INDEX idx_folders_parent "
                    "ON document_folders (parent_id)"
                ))
            if not _index_exists("document_folders", "idx_folders_deleted_at"):
                conn.execute(text(
                    "CREATE INDEX idx_folders_deleted_at "
                    "ON document_folders (deleted_at)"
                ))
    except Exception:
        logger.exception(
            "ensure_document_folders_table failed; will retry on next startup"
        )


def ensure_knowledge_bases_workspace_column() -> None:
    """M38.2: add ``workspace_id`` column + FK + index to
    ``knowledge_bases`` if missing.

    Nullable FK to ``workspaces.id`` (ON DELETE SET NULL) so a
    workspace delete doesn't cascade the KBs away — the workspace
    is purely a navigation root, never an ownership boundary
    (spec §3.3).

    Idempotent: each step guards on ``_column_exists`` /
    ``_index_exists``.

    Spec: § 3.3.
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("knowledge_bases", "workspace_id"):
                conn.execute(text(
                    "ALTER TABLE knowledge_bases "
                    "ADD COLUMN workspace_id INT NULL "
                    "COMMENT 'M38.2 navigation root; NULL = tenant root'"
                ))
            if not _index_exists("knowledge_bases", "idx_kb_workspace"):
                conn.execute(text(
                    "CREATE INDEX idx_kb_workspace "
                    "ON knowledge_bases (workspace_id)"
                ))
            # FK constraint. ``information_schema.TABLE_CONSTRAINTS``
            # is the source of truth here — ``ADD CONSTRAINT``
            # raises 1062 "Duplicate foreign key" if the FK already
            # exists, so we must check first.
            fk_exists = conn.execute(text(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'knowledge_bases' "
                "AND CONSTRAINT_NAME = 'fk_kb_workspace'"
            )).scalar()
            if not fk_exists:
                conn.execute(text(
                    "ALTER TABLE knowledge_bases "
                    "ADD CONSTRAINT fk_kb_workspace "
                    "FOREIGN KEY (workspace_id) "
                    "REFERENCES workspaces(id) "
                    "ON DELETE SET NULL"
                ))
    except Exception:
        logger.exception(
            "ensure_knowledge_bases_workspace_column failed; will retry on next startup"
        )


def ensure_documents_folder_column() -> None:
    """M38.2: add ``folder_id`` column + FK + index to ``documents`` if missing.

    Nullable FK to ``document_folders.id`` (ON DELETE SET NULL) so
    soft-deleting a folder clears ``folder_id`` on the documents
    inside rather than hard-deleting them (spec §3.4).

    Idempotent. Safe to re-run on every uvicorn boot.

    Spec: § 3.4.
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("documents", "folder_id"):
                conn.execute(text(
                    "ALTER TABLE documents "
                    "ADD COLUMN folder_id INT NULL "
                    "COMMENT 'M38.2 folder inside KB; NULL = KB root'"
                ))
            if not _index_exists("documents", "idx_documents_folder"):
                conn.execute(text(
                    "CREATE INDEX idx_documents_folder "
                    "ON documents (folder_id)"
                ))
            fk_exists = conn.execute(text(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'documents' "
                "AND CONSTRAINT_NAME = 'fk_documents_folder'"
            )).scalar()
            if not fk_exists:
                conn.execute(text(
                    "ALTER TABLE documents "
                    "ADD CONSTRAINT fk_documents_folder "
                    "FOREIGN KEY (folder_id) "
                    "REFERENCES document_folders(id) "
                    "ON DELETE SET NULL"
                ))
    except Exception:
        logger.exception(
            "ensure_documents_folder_column failed; will retry on next startup"
        )


def ensure_conversations_deleted_at() -> None:
    """Add ``deleted_at`` to ``conversations`` if it's missing.
    Nullable DateTime used as a soft-delete tombstone; None = active,
    non-None = the timestamp at which the user soft-deleted the row.
    The list endpoint filters ``deleted_at IS NULL`` so soft-deleted
    rows disappear from the UI; the row is preserved in the DB for
    a future "Recently Deleted" restore feature.
    """
    if _column_exists("conversations", "deleted_at"):
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE conversations "
                "ADD COLUMN deleted_at DATETIME NULL"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX ix_conversations_deleted_at "
                "ON conversations (deleted_at)"
            )
        )


def ensure_conversations_team_id() -> None:
    """Add ``team_id`` FK to ``conversations`` if it's missing.

    Nullable because a Conversation is owned by either an Agent
    (single-agent chat) OR a Team (multi-agent chat), and existing
    rows are all single-agent. The service layer enforces the
    mutual-exclusion at write time. We add the FK only on the first
    run — MySQL raises 1826 on duplicate FK ADD.
    """
    if _column_exists("conversations", "team_id"):
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE conversations "
                "ADD COLUMN team_id INT NULL"
            )
        )
        if not _index_exists("conversations", "ix_conversations_team_id"):
            conn.execute(
                text(
                    "CREATE INDEX ix_conversations_team_id "
                    "ON conversations (team_id)"
                )
            )
        # FK to agent_teams(id) — RESTRICT matches the chat→agent FK
        # semantics; deleting a team that has chats should be a
        # conscious decision, not a silent cascade.
        conn.execute(
            text(
                "ALTER TABLE conversations "
                "ADD CONSTRAINT fk_conversations_team_id "
                "FOREIGN KEY (team_id) REFERENCES agent_teams(id)"
            )
        )


def ensure_conversations_user_id_nullable() -> None:
    """Make ``conversations.user_id`` nullable to support the EXTERNAL
    chat flow (see ExternalChat spec § 4.3).

    Internal flows always set ``user_id``; external flows leave it
    NULL and populate ``external_app_id`` + ``external_visitor_id``
    instead. The service layer (added in later tasks) enforces the
    mutual-exclusion invariant at write time.

    Idempotent: gated on ``_column_exists`` so the function is a
    no-op when the column doesn't exist (fresh DB scenario).
    MySQL 8 treats a no-op ``MODIFY COLUMN`` (same definition) as a
    successful no-op, so re-running the ALTER is safe.

    2026-12-11:额外加了"定义已达标就不 ALTER"的判据。之前每次启动都
    无条件跑一遍 ``ALTER TABLE conversations``,而 ALTER 会拿 exclusive
    metadata lock —— 测试套件里并发事务(比如 agent_teams 上的未提交
    事务)正好持有相关表的 metadata lock 时,两边互等,整个 pytest 进程
    会挂死(实测挂 15 分钟只能手动 KILL MySQL 连接)。列已经是
    ``INT NULL`` 时根本不需要 ALTER。
    """
    definition = _column_definition("conversations", "user_id")
    if definition is None:
        return
    data_type, is_nullable = definition
    if data_type == "int" and is_nullable == "YES":
        return  # 已经是目标定义,不用 ALTER
    with engine.begin() as conn:
        # MODIFY COLUMN with the new (nullable) definition. We don't
        # add a new index because ``user_id`` is already an FK and
        # the implicit index on the FK covers the new nullable column
        # too.
        conn.execute(
            text(
                "ALTER TABLE conversations "
                "MODIFY COLUMN user_id INT NULL"
            )
        )


def ensure_conversations_external_fks() -> None:
    """Add ``external_app_id`` + ``external_visitor_id`` FK columns
    to ``conversations`` if they're missing.

    Both columns are nullable (per spec § 4.3 mutual-exclusion). The
    service layer (later tasks) enforces: internal convs have
    ``user_id NOT NULL`` and both external_*_id NULL; external
    convs have ``user_id IS NULL`` and both external_*_id NOT NULL.

    DB-level FK constraints are added ONLY when the referenced
    table exists — Task 3 (``ensure_external_apps_tables``) is the
    one that creates ``external_apps`` and ``external_visitors``.
    If Task 2 runs first, we still add the columns + indexes (so
    the application code works) and skip the FK constraint. The
    ORM-level FK reference is metadata-only and the DB will accept
    inserts/updates fine without the constraint; referential
    integrity is then enforced at the service layer.

    Idempotency strategy (matches the house pattern used by
    ``ensure_conversations_team_id`` / ``ensure_documents_created_by``
    / ``ensure_conversations_deleted_at``):

    - **Top-level short-circuit**: if both new columns already exist,
      return early. The assumption is "columns ⇒ indexes ⇒ FKs" — the
      migration adds them all in the same first-run block, so a
      fully-migrated DB hits this gate and does nothing.
    - **Steady-state FKs**: the ``_fk_exists`` helper gates the
      ``ADD CONSTRAINT`` so re-running is a clean no-op (no
      ``try/except`` swallowing arbitrary errors).
    - **Task-ordering safety**: the ``_table_exists`` guard still
      wraps the FK blocks, so a dev DB where Task 3 has not yet
      landed skips the FK cleanly instead of 1216'ing.

    The transient state "columns exist but FKs don't" (because Task 3
    ran after Task 2) is accepted as a rare dev-only edge case: the
    application code keeps working with the service-layer-enforced
    referential integrity, and the FK is added by a one-shot
    follow-up migration after Task 3 lands.
    """
    # Steady-state short-circuit: if both columns exist, we assume
    # the indexes and FKs also exist (we add them all in the same
    # first-run block below). The transient state where columns
    # exist but FKs don't (Task 3 not yet run) is rare and
    # self-heals via a one-shot follow-up migration.
    if _column_exists("conversations", "external_app_id") and _column_exists(
        "conversations", "external_visitor_id"
    ):
        return

    with engine.begin() as conn:
        # Un-gated DDL — the top-level gate guarantees fresh-DB state
        # (columns don't exist yet, so 1060/1061 cannot fire).
        conn.execute(text(
            "ALTER TABLE conversations "
            "ADD COLUMN external_app_id INT NULL"
        ))
        conn.execute(text(
            "CREATE INDEX ix_conversations_external_app_id "
            "ON conversations (external_app_id)"
        ))
        conn.execute(text(
            "ALTER TABLE conversations "
            "ADD COLUMN external_visitor_id INT NULL"
        ))
        conn.execute(text(
            "CREATE INDEX ix_conversations_external_visitor_id "
            "ON conversations (external_visitor_id)"
        ))
        # DB-level FK constraints — only added when the referenced
        # table exists (Task 3 ships the external_apps /
        # external_visitors table creation). The service layer is
        # the primary enforcement point for referential integrity
        # on these columns.
        if _table_exists("external_apps") and not _fk_exists(
            "conversations", "fk_conversations_external_app_id"
        ):
            conn.execute(text(
                "ALTER TABLE conversations "
                "ADD CONSTRAINT fk_conversations_external_app_id "
                "FOREIGN KEY (external_app_id) "
                "REFERENCES external_apps(id)"
            ))
        if _table_exists("external_visitors") and not _fk_exists(
            "conversations", "fk_conversations_external_visitor_id"
        ):
            conn.execute(text(
                "ALTER TABLE conversations "
                "ADD CONSTRAINT fk_conversations_external_visitor_id "
                "FOREIGN KEY (external_visitor_id) "
                "REFERENCES external_visitors(id)"
            ))


def ensure_external_apps_tables() -> None:
    """Create the ``external_apps`` and ``external_visitors`` tables if
    they don't exist. See ExternalChat spec § 4.1 / § 4.2 for the
    schema rationale.

    **Design choice — table creation only (no conversations column work)**:
    This helper deliberately does NOT re-do the
    ``conversations.external_app_id`` / ``external_visitor_id`` columns
    or indexes; those live in ``ensure_conversations_external_fks``,
    which ``main.py`` calls separately. The split matches the house
    "one helper per concern" pattern (compare
    ``ensure_conversations_team_id`` vs. ``ensure_conversations_deleted_at``)
    and keeps each function's idempotency contract auditable in
    isolation. Call order in ``main.startup_event`` is:

    1. ``ensure_conversations_user_id_nullable``
    2. ``ensure_conversations_external_fks`` (adds columns + indexes
       on ``conversations``; FKs are gated on these tables existing)
    3. ``ensure_external_apps_tables`` ← this function

    So by the time we run, ``ensure_conversations_external_fks`` has
    already added the columns and (if applicable) the FKs. The
    "create table" DDL below is a no-op on a dev DB that has the
    tables (gated by ``_table_exists``), and a one-shot on a fresh
    DB / CI DB.

    Schema notes:

    - ``allowed_origins`` / ``allowed_agent_ids`` / ``allowed_team_ids``
      are stored as JSON. The MySQL ``JSON`` type was used in the
      SQLAlchemy model too (see ``app/models/external_app.py``); the
      raw DDL below matches so ``Base.metadata.create_all`` produces
      the same shape on a fresh DB.
    - ``scopes`` default matches the ORM default.
    - Indexes: tenant+active (the hot filter for the admin list view),
      tenant+created (default sort), and created_by (for audit). The
      app_id+visitor_id unique key on ``external_visitors`` is the
      "one row per (app, client uuid)" invariant.
    - FKs: ``external_apps.tenant_id → tenants.id`` (RESTRICT default),
      ``external_apps.created_by → users.id`` (nullable, SET NULL
      would be more natural but MySQL FK actions on nullable cols
      are unreliable in older versions; we leave the user_id ON
      DELETE behaviour to the service layer), and
      ``external_visitors.app_id → external_apps.id`` ON DELETE
      CASCADE (a deleted app takes its visitors with it — they have
      no meaning without the app).

    Idempotency: ``_table_exists`` gates each ``CREATE TABLE``. We
    intentionally do NOT use ``CREATE TABLE IF NOT EXISTS`` here
    because the INFORMATION_SCHEMA-gate pattern matches the rest
    of the file (``ensure_*``) and keeps the DDL statements
    auditable in one place. Re-running this function is a clean
    no-op.
    """
    # Upgrade DESC on the composite indexes BEFORE the early-return.
    # This is what fixes a dev DB that was created by the previous
    # version of this function (which created the indexes without
    # ``DESC`` on the trailing column — see spec § 4.1 / § 4.2). The
    # helper is itself idempotent: on a fresh DB the index doesn't
    # exist yet, so it's a no-op; on a fully-upgraded dev DB the
    # trailing column already has COLLATION='D', so it's also a
    # no-op. See ``ensure_external_apps_indexes_desc`` for the gate
    # logic and the INFORMATION_SCHEMA check.
    ensure_external_apps_indexes_desc()

    # short-circuit if BOTH tables already exist; otherwise fall
    # through and check each one individually (in case a partial
    # state has only one of the two).
    if _table_exists("external_apps") and _table_exists("external_visitors"):
        return

    with engine.begin() as conn:
        if not _table_exists("external_apps"):
            conn.execute(text(
                "CREATE TABLE external_apps ("
                "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
                "tenant_id INT NOT NULL, "
                "name VARCHAR(100) NOT NULL, "
                "app_key VARCHAR(64) NOT NULL UNIQUE, "
                "app_secret_hash VARCHAR(255) NOT NULL, "
                "allowed_origins JSON NOT NULL, "
                "allowed_agent_ids JSON NOT NULL DEFAULT '[]', "
                "allowed_team_ids JSON NOT NULL DEFAULT '[]', "
                "scopes VARCHAR(255) NOT NULL "
                "DEFAULT 'chat:stream,chat:upload,conv:read', "
                "rate_limit_per_min INT NOT NULL DEFAULT 60, "
                "is_active TINYINT(1) NOT NULL DEFAULT 1, "
                "description TEXT NULL, "
                "created_by INT NULL, "
                "last_used_at DATETIME NULL, "
                "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP "
                "ON UPDATE CURRENT_TIMESTAMP, "
                "INDEX ix_external_apps_tenant_active (tenant_id, is_active), "
                "INDEX ix_external_apps_tenant_created (tenant_id, created_at DESC), "
                "INDEX ix_external_apps_created_by (created_by), "
                "CONSTRAINT fk_external_apps_tenant "
                "FOREIGN KEY (tenant_id) REFERENCES tenants(id), "
                "CONSTRAINT fk_external_apps_created_by "
                "FOREIGN KEY (created_by) REFERENCES users(id)"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
            ))

        if not _table_exists("external_visitors"):
            conn.execute(text(
                "CREATE TABLE external_visitors ("
                "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
                "app_id INT NOT NULL, "
                "visitor_id VARCHAR(64) NOT NULL, "
                "display_name VARCHAR(100) NULL, "
                "visitor_metadata JSON NULL, "
                "first_seen_at DATETIME NOT NULL, "
                "last_seen_at DATETIME NOT NULL, "
                "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP "
                "ON UPDATE CURRENT_TIMESTAMP, "
                "UNIQUE KEY uq_external_visitors_app_visitor "
                "(app_id, visitor_id), "
                "INDEX ix_external_visitors_app_lastseen (app_id, last_seen_at DESC), "
                "CONSTRAINT fk_external_visitors_app "
                "FOREIGN KEY (app_id) REFERENCES external_apps(id) "
                "ON DELETE CASCADE"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
            ))


def ensure_content_items_tables() -> None:
    """Create the M1 content-object tables if a dev/prod DB predates them.

    ``create_tables()`` already creates them on a fresh DB (the models are
    imported by ``lumen_main``), so this helper only matters for databases
    that were initialised before M1. Both statements are guarded by
    ``_table_exists``, so re-running is a no-op.
    """
    with engine.begin() as conn:
        if not _table_exists("content_items"):
            conn.execute(text(
                "CREATE TABLE content_items ("
                "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
                "tenant_id INT NOT NULL, "
                "user_id INT NOT NULL, "
                "title VARCHAR(200) NOT NULL DEFAULT '', "
                "topic TEXT NULL, "
                "content_type VARCHAR(20) NOT NULL DEFAULT 'article', "
                "source VARCHAR(20) NOT NULL DEFAULT 'manual', "
                "status VARCHAR(20) NOT NULL DEFAULT 'draft', "
                "body_markdown LONGTEXT NULL, "
                "wx_account_id INT NULL, "
                "wx_draft_id INT NULL, "
                "wx_publish_id INT NULL, "
                "workflow_run_id INT NULL, "
                "scheduled_at DATETIME NULL, "
                "published_at DATETIME NULL, "
                "error_message TEXT NULL, "
                "reviewer_id INT NULL, "
                "reviewer_name VARCHAR(50) NULL, "
                "review_comment TEXT NULL, "
                "reviewed_at DATETIME NULL, "
                "review_history JSON NOT NULL, "
                "extra JSON NULL, "
                "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP "
                "ON UPDATE CURRENT_TIMESTAMP, "
                "INDEX idx_content_items_tenant_status (tenant_id, status), "
                "INDEX idx_content_items_tenant_updated (tenant_id, updated_at), "
                "INDEX idx_content_items_tenant_scheduled (tenant_id, scheduled_at), "
                "INDEX ix_content_items_status (status), "
                "INDEX ix_content_items_content_type (content_type), "
                "CONSTRAINT fk_content_items_tenant "
                "FOREIGN KEY (tenant_id) REFERENCES tenants(id), "
                "CONSTRAINT fk_content_items_user "
                "FOREIGN KEY (user_id) REFERENCES users(id), "
                "CONSTRAINT fk_content_items_wx_account "
                "FOREIGN KEY (wx_account_id) REFERENCES wx_accounts(id) "
                "ON DELETE SET NULL, "
                "CONSTRAINT fk_content_items_wx_draft "
                "FOREIGN KEY (wx_draft_id) REFERENCES wx_drafts(id) "
                "ON DELETE SET NULL, "
                "CONSTRAINT fk_content_items_wx_publish "
                "FOREIGN KEY (wx_publish_id) REFERENCES wx_publish_records(id) "
                "ON DELETE SET NULL, "
                "CONSTRAINT fk_content_items_workflow_run "
                "FOREIGN KEY (workflow_run_id) REFERENCES workflow_runs(id) "
                "ON DELETE SET NULL, "
                "CONSTRAINT fk_content_items_reviewer "
                "FOREIGN KEY (reviewer_id) REFERENCES users(id) "
                "ON DELETE SET NULL"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
            ))

        if not _table_exists("content_artifacts"):
            conn.execute(text(
                "CREATE TABLE content_artifacts ("
                "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
                "tenant_id INT NOT NULL, "
                "content_id INT NOT NULL, "
                "kind VARCHAR(20) NOT NULL, "
                "ref_id INT NULL, "
                "url VARCHAR(500) NULL, "
                "extra JSON NULL, "
                "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP "
                "ON UPDATE CURRENT_TIMESTAMP, "
                "INDEX idx_content_artifacts_tenant_content "
                "(tenant_id, content_id), "
                "INDEX idx_content_artifacts_tenant_kind (tenant_id, kind), "
                "INDEX ix_content_artifacts_kind (kind), "
                "CONSTRAINT fk_content_artifacts_tenant "
                "FOREIGN KEY (tenant_id) REFERENCES tenants(id), "
                "CONSTRAINT fk_content_artifacts_content "
                "FOREIGN KEY (content_id) REFERENCES content_items(id) "
                "ON DELETE CASCADE"
                ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
            ))

    # 单列索引: ORM 里用 ``index=True`` 声明的那些。建表 DDL 只显式带了
    # content_type / status / kind 三个, 剩下的单列索引在 DDL 与 ORM 之间
    # 是漂移的 —— 新库走 create_tables()(ORM 建表) 不受影响, 但 M1 之前
    # 初始化过的老库会缺, 查询退化成全表扫。CREATE INDEX 在 MySQL 不幂等
    # (第二次报 1061), 所以逐个用 _index_exists 守卫。
    for table, idx_name, col in (
        ("content_items", "ix_content_items_tenant_id", "tenant_id"),
        ("content_items", "ix_content_items_user_id", "user_id"),
        ("content_items", "ix_content_items_wx_account_id", "wx_account_id"),
        ("content_items", "ix_content_items_wx_draft_id", "wx_draft_id"),
        ("content_items", "ix_content_items_wx_publish_id", "wx_publish_id"),
        ("content_items", "ix_content_items_workflow_run_id", "workflow_run_id"),
        ("content_items", "ix_content_items_scheduled_at", "scheduled_at"),
        ("content_artifacts", "ix_content_artifacts_tenant_id", "tenant_id"),
        ("content_artifacts", "ix_content_artifacts_content_id", "content_id"),
    ):
        if not _index_exists(table, idx_name):
            conn.execute(
                text(f"CREATE INDEX {idx_name} ON {table} ({col})")
            )


def ensure_external_apps_indexes_desc() -> None:
    """Upgrade the composite indexes on ``external_apps`` /
    ``external_visitors`` to have ``DESC`` on the trailing column,
    per ExternalChat spec § 4.1 / § 4.2.

    MySQL 8.0+ supports descending indexes natively, but it does NOT
    support ``ALTER INDEX ... DESC`` — the only way to add DESC to
    an existing composite index is to DROP and re-CREATE it. This
    helper does exactly that, gated on an INFORMATION_SCHEMA check
    so a re-run is a clean no-op.

    **Why this exists**: ``ensure_external_apps_tables`` (commit
    ``dc5495b9``) shipped with the composite indexes missing the
    ``DESC`` keyword on the trailing column. Any dev DB that was
    migrated by that commit has indexes with the right column set
    but the wrong ordering. Re-running the CREATE TABLE block is a
    no-op (tables exist), so the spec-compliance fix needs its own
    migration helper. We run it from the start of
    ``ensure_external_apps_tables`` (before its early-return) so
    every uvicorn boot re-applies the upgrade on legacy dev DBs.

    **Idempotency contract** (the ``_index_trailing_col_desc`` gate):

    - Index doesn't exist (fresh DB, tables not yet created) →
      helper is a no-op; the CREATE TABLE in
      ``ensure_external_apps_tables`` will create the index with
      ``DESC`` the first time it runs.
    - Index exists, trailing column already has ``COLLATION='D'``
      (fully-upgraded dev DB) → helper is a no-op.
    - Index exists, trailing column has ``COLLATION='A'`` (legacy
      dev DB) → helper DROPs and re-CREATEs the index with
      ``DESC``. The transaction is per-statement (DDL in MySQL is
      auto-committed), so a mid-flight failure leaves the table
      without the index; the next boot will re-attempt the
      recreation.

    Called from ``ensure_external_apps_tables``; **not** exported
    through ``main.startup_event`` separately — the public entry
    point for callers is still ``ensure_external_apps_tables``.
    """
    with engine.begin() as conn:
        # external_apps: (tenant_id, created_at DESC)
        # Fresh-DB path: index doesn't exist → _index_trailing_col_desc
        # returns True, we skip. Dev-DB path: if ASC, drop + recreate.
        if _index_exists("external_apps", "ix_external_apps_tenant_created") and \
                not _index_trailing_col_desc(
                    "external_apps", "ix_external_apps_tenant_created"
                ):
            conn.execute(text(
                "ALTER TABLE external_apps "
                "DROP INDEX ix_external_apps_tenant_created"
            ))
            conn.execute(text(
                "CREATE INDEX ix_external_apps_tenant_created "
                "ON external_apps (tenant_id, created_at DESC)"
            ))

        # external_visitors: (app_id, last_seen_at DESC)
        # Same pattern.
        if _index_exists("external_visitors", "ix_external_visitors_app_lastseen") and \
                not _index_trailing_col_desc(
                    "external_visitors", "ix_external_visitors_app_lastseen"
                ):
            conn.execute(text(
                "ALTER TABLE external_visitors "
                "DROP INDEX ix_external_visitors_app_lastseen"
            ))
            conn.execute(text(
                "CREATE INDEX ix_external_visitors_app_lastseen "
                "ON external_visitors (app_id, last_seen_at DESC)"
            ))


def ensure_model_configs_purpose_flags() -> None:
    """Add ``is_chat`` / ``is_embedding`` to ``model_configs`` if missing.

    Idempotent: re-running is a no-op. Default values are chosen to
    match the historical behavior of the application:

    - is_chat=True: every existing ModelConfig row was implicitly a
      chat model (no row was ever used purely for embedding).
    - is_embedding=False: legacy rows are NOT marked as embedding
      capable. The startup migration script
      ``migrate_embedding_model_config`` flips this to True for the
      canonical ``nomic-embed-text`` row it auto-creates for legacy
      KBs, so the UX after startup is: existing KBs still find their
      embedding model, but new users see the proper boolean.
    """
    with engine.begin() as conn:
        if not _column_exists("model_configs", "is_chat"):
            conn.execute(text(
                "ALTER TABLE model_configs "
                "ADD COLUMN is_chat TINYINT(1) NOT NULL DEFAULT 1"
            ))
        if not _column_exists("model_configs", "is_embedding"):
            conn.execute(text(
                "ALTER TABLE model_configs "
                "ADD COLUMN is_embedding TINYINT(1) NOT NULL DEFAULT 0"
            ))
        # Unique constraint (tenant_id, model_type, model_name).
        # MySQL allows multiple NULLs in a UNIQUE index, so global-config
        # rows (tenant_id IS NULL) won't conflict with each other or
        # with tenant rows.
        # Idempotency guard: CREATE INDEX is not idempotent in MySQL
        # (1061 "Duplicate key name" on second call) and this function
        # is called on every uvicorn boot.
        if not _index_exists("model_configs", "uq_model_configs_tenant_type_name"):
            conn.execute(text(
                "CREATE UNIQUE INDEX uq_model_configs_tenant_type_name "
                "ON model_configs (tenant_id, model_type, model_name)"
            ))


def ensure_model_configs_image_flag() -> None:
    """M22: add ``is_image_generation`` to ``model_configs`` if missing.

    Idempotent migration: guards with ``_column_exists`` and uses
    ``engine.begin()`` for a transaction so the ALTER rolls back on
    failure. Default is ``FALSE`` — legacy rows are NOT marked as
    image-generation capable (no model in production today is
    configured for image generation). The image-generation admin UI
    flips this to True for rows configured with a provider that
    supports it (e.g. OpenAI ``dall-e-3``, ``gpt-image-1``).

    Spec: docs/superpowers/specs/2026-06-11-image-generation-design.md §3.1
    """
    if _column_exists("model_configs", "is_image_generation"):
        return
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE model_configs "
            "ADD COLUMN is_image_generation BOOLEAN NOT NULL DEFAULT FALSE "
            "COMMENT 'Usable as an image generation model'"
        ))


def ensure_model_configs_tts_subtitle_flags() -> None:
    """M35: add ``is_tts`` + ``is_subtitle_generation`` to ``model_configs``.

    Two new capability flags following the M22 ``is_image_generation``
    pattern. Idempotent via per-column ``_column_exists`` guard. Default
    is FALSE so legacy rows are not retroactively flagged — admins
    explicitly opt-in by configuring a TTS / subtitle provider.

    Both columns use the same BOOLEAN NOT NULL DEFAULT FALSE shape as
    ``is_image_generation`` so the existing API filter pattern
    (``is_X = TRUE`` exact match) works without changes.
    """
    if not _column_exists("model_configs", "is_tts"):
        with engine.begin() as conn:
            conn.execute(text(
                "ALTER TABLE model_configs "
                "ADD COLUMN is_tts BOOLEAN NOT NULL DEFAULT FALSE "
                "COMMENT 'M35: Usable as a TTS (text-to-speech) model'"
            ))
    if not _column_exists("model_configs", "is_subtitle_generation"):
        with engine.begin() as conn:
            conn.execute(text(
                "ALTER TABLE model_configs "
                "ADD COLUMN is_subtitle_generation BOOLEAN NOT NULL DEFAULT FALSE "
                "COMMENT 'M35: Usable as a subtitle generation model'"
            ))


def ensure_model_configs_video_flag() -> None:
    """M36: add ``is_video`` to ``model_configs``.

    Capability flag for the future video-generation provider layer
    (Kling / Sora / Veo / Wan). M36 ships the composition side
    (``video_compose`` workflow node + ``build_video_from_assets``), but
    no provider consumes this flag yet — it's reserved so the API filter
    ``?is_video=true`` and the frontend model dropdown are wired from
    day one.

    Idempotent via ``_column_exists``. Default FALSE so legacy model
    rows are not retroactively flagged; admins opt-in by configuring a
    video-gen provider (M36.2).
    """
    if _column_exists("model_configs", "is_video"):
        return
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE model_configs "
            "ADD COLUMN is_video BOOLEAN NOT NULL DEFAULT FALSE "
            "COMMENT 'M36: Usable as a video generation model (Kling/Sora/Veo future)'"
        ))


def ensure_model_configs_verifier_flag() -> None:
    """P1-3: add ``is_verifier`` to ``model_configs``.

    Role flag for the tool-grounding verifier (CRITIC). 课程建议给裁判
    配一个**更便宜 / 更冷**的模型:生成和判定分开,判定要稳(温度 0)。

    没勾这一行的模型不会被当成校验器 —— 校验器退回 agent 的模型(行为
    和 P1-3 上线前一致)。

    Idempotent via ``_column_exists``. Default FALSE —— 老的 model 行不该
    被"追溯标记"成校验器,得管理员显式勾。
    """
    if _column_exists("model_configs", "is_verifier"):
        return
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE model_configs "
            "ADD COLUMN is_verifier BOOLEAN NOT NULL DEFAULT FALSE "
            "COMMENT 'P1-3: Usable as the tool-grounding verifier (critic) model'"
        ))


def ensure_settings_model_fk_columns() -> None:
    """M31: convert ``system_settings.default_model`` /
    ``.embedding_model`` from VARCHAR(50) (free-text) to INT FK → ``model_configs.id``.

    The legacy columns stored free-text model names like
    ``"qwen2.5:7b"``. That had three problems: typo-prone, no
    consistency with the rest of the codebase (which has been on
    ``model_configs.id`` integer refs since M13), and silent breakage
    when an admin renames or soft-deletes a model. The new columns
    are nullable INT with an index and ``ON DELETE RESTRICT`` FK.

    Idempotent: re-running is a no-op once the columns are INT + FK.
    The hot-patch defensive branch handles the case where a future
    release accidentally reintroduced the columns as String — any
    non-integer values are NULL'd out (acceptable: the user simply
    has to re-pick in the UI).

    Mirrors the ``ensure_kb_embedding_model_config_id`` pattern
    (database.py:712+) which made the same VARCHAR → INT FK transition
    for ``knowledge_bases.embedding_model_config_id``.
    """
    _COLS = [
        ("default_model", "idx_system_settings_default_model", "fk_system_settings_default_model"),
        ("embedding_model", "idx_system_settings_embedding_model", "fk_system_settings_embedding_model"),
    ]
    for column, index_name, fk_name in _COLS:
        if not _column_exists("system_settings", column):
            with engine.begin() as conn:
                conn.execute(text(
                    f"ALTER TABLE system_settings "
                    f"ADD COLUMN {column} INT NULL"
                ))
                conn.execute(text(
                    f"CREATE INDEX {index_name} "
                    f"ON system_settings ({column})"
                ))
                conn.execute(text(
                    f"ALTER TABLE system_settings "
                    f"ADD CONSTRAINT {fk_name} "
                    f"FOREIGN KEY ({column}) "
                    f"REFERENCES model_configs(id) ON DELETE RESTRICT"
                ))
            continue

        # Column exists — make sure it's INT and the FK is in place.
        # Defensive against a future hot-patch that re-ADDed the column
        # as VARCHAR; NULL out non-integer leftovers then MODIFY.
        with engine.begin() as conn:
            data_type = conn.execute(
                text(
                    "SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME = 'system_settings' "
                    "AND COLUMN_NAME = :c"
                ),
                {"c": column},
            ).scalar()
            if data_type != "int":
                # NULL out any non-integer leftover rows so MODIFY
                # doesn't trip on conversion failure.
                conn.execute(text(
                    f"UPDATE system_settings SET {column} = NULL "
                    f"WHERE {column} IS NOT NULL "
                    f"AND {column} NOT REGEXP '^[0-9]+$'"
                ))
                conn.execute(text(
                    f"ALTER TABLE system_settings "
                    f"MODIFY COLUMN {column} INT NULL"
                ))
            if not _fk_exists("system_settings", fk_name):
                conn.execute(text(
                    f"ALTER TABLE system_settings "
                    f"ADD CONSTRAINT {fk_name} "
                    f"FOREIGN KEY ({column}) "
                    f"REFERENCES model_configs(id) ON DELETE RESTRICT"
                ))


def ensure_kb_embedding_model_config_id() -> None:
    """Add ``embedding_model_config_id`` FK to ``knowledge_bases``.

    Nullable during the migration period; will be flipped to NOT NULL
    in a follow-up release once we're confident every KB has a config.
    ``ON DELETE RESTRICT`` is the safety net: if someone ever changes
    ``DELETE /models/{id}`` to a real hard-delete, KBs won't be
    silently orphaned.
    """
    if _column_exists("knowledge_bases", "embedding_model_config_id"):
        return
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE knowledge_bases "
            "ADD COLUMN embedding_model_config_id INT NULL"
        ))
        conn.execute(text(
            "CREATE INDEX idx_kb_embedding_model_config_id "
            "ON knowledge_bases (embedding_model_config_id)"
        ))
        conn.execute(text(
            "ALTER TABLE knowledge_bases "
            "ADD CONSTRAINT fk_kb_embedding_model_config_id "
            "FOREIGN KEY (embedding_model_config_id) "
            "REFERENCES model_configs(id) ON DELETE RESTRICT"
        ))


def ensure_documents_embedding_model_config_id() -> None:
    """Add ``embedding_model_config_id`` FK to ``documents``.

    Records which embedding model was used to embed the document at
    ingest time. Nullable during the migration period; the migration
    script backfills it from the parent KB.
    """
    if _column_exists("documents", "embedding_model_config_id"):
        return
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE documents "
            "ADD COLUMN embedding_model_config_id INT NULL"
        ))
        conn.execute(text(
            "CREATE INDEX idx_documents_embedding_model_config_id "
            "ON documents (embedding_model_config_id)"
        ))
        conn.execute(text(
            "ALTER TABLE documents "
            "ADD CONSTRAINT fk_documents_embedding_model_config_id "
            "FOREIGN KEY (embedding_model_config_id) "
            "REFERENCES model_configs(id) ON DELETE RESTRICT"
        ))


def get_db():
    """FastAPI 的 DB 依赖 —— 每个请求一个 session。

    这里顺带装上**全局 ORM 租户过滤**(``lumen_core.tenant_filter``):
    它是 ORM 级兜底,防止某个 endpoint 忘了写 ``.filter(tenant_id == ...)``
    就把别的租户的数据读出来。

    装的动作放在函数体里(而不是模块顶层)是因为
    ``lumen_core.tenant_filter`` 要 import 全部 ORM 模型,而模型又 import
    本模块 —— 顶层 import 会成环。请求进来的时候模型早已加载完毕,没有
    环的问题。装的动作是幂等的(``install_tenant_filter`` 内部有标志位),
    每个请求多一次字典查找而已。
    """
    from lumen_core.tenant_filter import install_tenant_filter

    install_tenant_filter()
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def ensure_embedding_model_config_migrated() -> None:
    """Run the one-shot migration; idempotent — safe to call on every startup."""
    from lumen_scripts.migrate_embedding_model_config import (
        migrate_embedding_model_config,
    )

    session = SessionLocal()
    try:
        report = migrate_embedding_model_config(session)
        import logging
        logging.getLogger(__name__).info(
            f"embedding_model_config migration: scanned={report.kbs_scanned} "
            f"linked={report.kbs_linked} configs_created={report.configs_created} "
            f"docs_backfilled={report.docs_backfilled}"
        )
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "ensure_embedding_model_config_migrated failed; will retry on next startup"
        )
    finally:
        session.close()


def ensure_workflow_model_refs_migrated() -> None:
    """Run the one-shot workflow ``model_config_id`` migration if any
    un-migrated LLM nodes exist. Idempotent: subsequent calls are
    no-ops. Safe to call on every startup.
    """
    from lumen_scripts.migrate_workflow_model_refs import migrate_workflow_model_refs

    session = SessionLocal()
    try:
        migrate_workflow_model_refs(session)
    except Exception:
        # Don't block app startup on a migration hiccup; log and continue.
        import logging
        logging.getLogger(__name__).exception(
            "ensure_workflow_model_refs_migrated failed; will retry on next startup"
        )
    finally:
        session.close()


def ensure_workflow_v2_migrated() -> None:
    """Run the one-shot migration; idempotent — safe to call on every startup."""
    from lumen_scripts.migrate_workflow_to_v2 import migrate_all_workflows

    db = SessionLocal()
    try:
        result = migrate_all_workflows(db, dry_run=False)
        import logging
        logging.getLogger(__name__).info(
            f"workflow_v2 migration: scanned={result['scanned']} "
            f"migrated={result['migrated']} skipped={result['skipped']} "
            f"errors={len(result['errors'])}"
        )
    finally:
        db.close()


def ensure_workflow_versions_table() -> None:
    """M30b 2.0 (2026-09-07): create ``workflow_versions`` table + indexes
    if missing.

    Mirrors the M38.1 / M38.2 migration pattern: the table is created via
    ``Base.metadata.create_all`` (idempotent, no-op on the second call)
    so we don't need a column-by-column ALTER chain. The unique index
    ``idx_workflow_version_unique`` is added with an ``_index_exists``
    guard because ``CREATE INDEX`` is not idempotent in MySQL — repeated
    calls would raise 1061 "Duplicate key name".

    Order matters: this is called after ``ensure_workflow_v2_migrated``
    so the ``workflows`` table itself is fully migrated before we start
    writing version rows.

    Idempotent. Safe to re-run on every uvicorn boot.
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        from lumen_models.workflow import WorkflowVersion  # noqa: F401
        _create_table(WorkflowVersion)
        with engine.begin() as conn:
            if not _index_exists("workflow_versions", "idx_workflow_version_unique"):
                conn.execute(text(
                    "CREATE UNIQUE INDEX idx_workflow_version_unique "
                    "ON workflow_versions (workflow_id, version)"
                ))
    except Exception:
        logger.exception(
            "ensure_workflow_versions_table failed; will retry on next startup"
        )


def ensure_workflow_version_column() -> None:
    """2.1 B.1 (2026-09-08): add ``workflows.version`` Integer column if missing.

    Pre-2.1 ``Workflow`` rows have ``version=0`` (the new server_default),
    and ``bootstrap_workflow_versions()`` immediately bumps them to ``1``
    while inserting the baseline row. New workflows created post-2.1 also
    default to ``0`` and ``bootstrap_workflow_versions`` is idempotent so
    it'll either skip them (if they already have a version row from
    ``create_workflow``) or seed one.

    Guarded by ``_column_exists`` so the migration is a no-op after the
    first run. Mirrors the M38.1 / M38.2 column-add pattern. Safe to call
    on every uvicorn boot.
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("workflows", "version"):
                conn.execute(text(
                    "ALTER TABLE workflows "
                    "ADD COLUMN version INT NOT NULL DEFAULT 0"
                ))
    except Exception:
        logger.exception(
            "ensure_workflow_version_column failed; will retry on next startup"
        )


def bootstrap_workflow_versions() -> None:
    """2.1 B.1 (2026-09-08): seed a baseline ``WorkflowVersion`` row for
    every pre-2.1 workflow that has zero version rows.

    Why one baseline row per workflow:

    - The list endpoint is used by the designer UI's "history" drawer
      to render a list of past saves. Pre-2.1 workflows that have been
      edited many times but never had a version snapshot would render
      as "no history" even though the user has clearly saved many
      times. The baseline row represents "this was the state at the
      moment 2.1 shipped" so the history list is never empty.
    - The bootstrap is **idempotent**: a workflow with at least one
      existing ``WorkflowVersion`` row is left alone (subsequent runs
      are no-ops). New workflows created post-2.1 may also be skipped
      if ``create_workflow`` already seeded a baseline.

    Implementation:

    1. Subquery: find workflow ids with no ``WorkflowVersion`` rows.
    2. For each such workflow, insert version=1 with the current
       ``Workflow.definition`` as the snapshot, then bump
       ``workflow.version`` to ``1``.

    This runs in a single connection so the SELECT + INSERT loop stays
    transactional. For ~100s of workflows the loop is sub-second; if
    the fleet ever grows beyond that, the obvious follow-up is to
    batch with ``INSERT ... SELECT`` (deferred — not needed yet).
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        from lumen_models.workflow import Workflow, WorkflowVersion
        db = SessionLocal()
        try:
            # workflow_ids that have no version row yet
            unseeded = (
                db.query(Workflow.id)
                .outerjoin(
                    WorkflowVersion,
                    WorkflowVersion.workflow_id == Workflow.id,
                )
                .filter(WorkflowVersion.id.is_(None))
                .all()
            )
            if not unseeded:
                return
            for (workflow_id,) in unseeded:
                wf = db.get(Workflow, workflow_id)
                if wf is None:
                    continue
                # 已经有 row 了(并发 bootstrap 重入)就跳过
                existing = (
                    db.query(WorkflowVersion)
                    .filter(WorkflowVersion.workflow_id == workflow_id)
                    .first()
                )
                if existing is not None:
                    continue
                db.add(WorkflowVersion(
                    workflow_id=workflow_id,
                    version=1,
                    definition_snapshot=wf.definition,
                    change_summary=None,
                    created_by_user_id=None,
                ))
                wf.version = 1
            db.commit()
            logger.info(
                f"bootstrap_workflow_versions: seeded {len(unseeded)} baseline rows"
            )
        finally:
            db.close()
    except Exception:
        logger.exception(
            "bootstrap_workflow_versions failed; will retry on next startup"
        )


def ensure_global_memories_conversation_id() -> None:
    """Add ``conversation_id`` to ``global_memories`` if it's missing.

    M15: lets the /dashboard/memory UI distinguish "this global
    memory row came from the currently selected conversation" from
    "it came from some other conversation" — the page dims
    current-conv rows and offers a "只看其它会话" toggle that
    filters them out.

    Nullable because every existing row was written without this
    column; legacy NULL is treated by the UI as "unknown source"
    (no dim, never filtered as "current"). The composite index
    (tenant_id, conversation_id, created_at) supports the
    future "exclude this conversation" server-side filter and the
    current cap-window scans.

    On any failure (e.g. MySQL MDL held by a stale uvicorn worker —
    see MEMORY.md "taskkill /F" entry), log and return so app
    startup continues; the next restart will retry the migration.
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("global_memories", "conversation_id"):
                conn.execute(text(
                    "ALTER TABLE global_memories "
                    "ADD COLUMN conversation_id INT NULL"
                ))
            if not _index_exists("global_memories", "idx_global_tenant_conv_created"):
                conn.execute(text(
                    "CREATE INDEX idx_global_tenant_conv_created "
                    "ON global_memories (tenant_id, conversation_id, created_at)"
                ))
    except Exception:
        logger.exception(
            "ensure_global_memories_conversation_id failed; will retry on next startup"
        )


def ensure_messages_time_index() -> None:
    """2.1 C.9: 为 ``messages`` 加复合索引 ``(conversation_id, created_at)``。

    ``lumen_services.aggregate_service.tenant_user_growth`` 的
    ``top_active_tenants`` 现在要真算每租户的 messages 数:

        SELECT c.tenant_id, COUNT(m.id)
        FROM messages m
        JOIN conversations c ON c.id = m.conversation_id
        WHERE c.tenant_id IN (...) AND m.created_at >= :since
        GROUP BY c.tenant_id

    已有 ``messages.conversation_id`` 单列索引,但没法在时间窗口过滤时用
    index-only scan —— MySQL 拿到所有 messages for conversation 后还得
    排序/filter created_at。复合索引 ``(conversation_id, created_at)`` 让
    planner 一次走完 join + time filter,百万行 messages 表上从 O(n log n)
    sort 降到 O(k) index seek。

    **为什么不用 ``(tenant_id, conversation_id)``**(plan 文本里写的):
    messages 表**没有 tenant_id 列**(tenant 信息在 conversations 上),
    强行加 tenant_id 索引得冗余存 tenant 信息;而 conversations.tenant_id
    单列索引 + 复合 ``(conversation_id, created_at)`` 已经足够 join + 过滤。

    On any failure(MySQL MDL / 磁盘满),log + return,下次启动 retry。
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _index_exists("messages", "idx_messages_conv_created"):
                conn.execute(text(
                    "CREATE INDEX idx_messages_conv_created "
                    "ON messages (conversation_id, created_at)"
                ))
    except Exception:
        logger.exception(
            "ensure_messages_time_index failed; will retry on next startup"
        )


def ensure_marketplace_type_column() -> None:
    """M16 migration: add ``type`` and ``type_config`` columns to
    ``skill_marketplace``.

    - ``type``: VARCHAR(20) NOT NULL DEFAULT 'prompt'. Discriminator
      column for the new skill type abstraction. Values:
      ``prompt`` (legacy text-prompt skills, also the default for any
      pre-existing row), ``script`` (Python sandboxed), ``http``
      (external HTTP endpoint). The index supports the
      "filter by type" filter on the marketplace list endpoint.
    - ``type_config``: JSON NULL. Per-type config payload
      (e.g. inline source code for script skills, endpoint URL /
      method / headers for http skills). NULL for prompt skills —
      the prompt body lives in the existing ``content`` column.

    Idempotent: every DDL statement is gated on
    ``_column_exists`` / ``_index_exists`` so re-running on every
    uvicorn boot is a clean no-op. Pattern mirrors
    ``ensure_conversations_deleted_at`` and
    ``ensure_model_configs_purpose_flags``.

    If ``type`` already exists but was added by an older migration
    that didn't enforce NOT NULL DEFAULT (e.g. M16 pre-finalization
    on a long-running dev DB), we ALTER it to the canonical shape.
    Backfilling NULL rows with 'prompt' must precede the NOT NULL
    tightening, otherwise the ALTER fails on existing data.

    On any failure (e.g. MySQL MDL held by a stale uvicorn worker —
    see MEMORY.md "taskkill /F" entry), log and return so app
    startup continues; the next restart will retry the migration.
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("skill_marketplace", "type"):
                conn.execute(text(
                    "ALTER TABLE skill_marketplace "
                    "ADD COLUMN type VARCHAR(20) NOT NULL DEFAULT 'prompt'"
                ))
            else:
                # If existing column lacks NOT NULL or DEFAULT 'prompt',
                # tighten it. Backfill NULLs first to satisfy NOT NULL.
                col_row = conn.execute(text(
                    "SELECT IS_NULLABLE, COLUMN_DEFAULT "
                    "FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() "
                    "  AND TABLE_NAME = 'skill_marketplace' "
                    "  AND COLUMN_NAME = 'type'"
                )).first()
                needs_tighten = (
                    col_row is not None
                    and (col_row.IS_NULLABLE == "YES"
                         or col_row.COLUMN_DEFAULT is None
                         or "prompt" not in str(col_row.COLUMN_DEFAULT))
                )
                if needs_tighten:
                    conn.execute(text(
                        "UPDATE skill_marketplace "
                        "SET type = 'prompt' WHERE type IS NULL"
                    ))
                    conn.execute(text(
                        "ALTER TABLE skill_marketplace "
                        "MODIFY COLUMN type VARCHAR(20) NOT NULL DEFAULT 'prompt'"
                    ))
            if not _column_exists("skill_marketplace", "type_config"):
                conn.execute(text(
                    "ALTER TABLE skill_marketplace "
                    "ADD COLUMN type_config JSON NULL"
                ))
            if not _index_exists("skill_marketplace", "ix_skill_marketplace_type"):
                conn.execute(text(
                    "CREATE INDEX ix_skill_marketplace_type "
                    "ON skill_marketplace (type)"
                ))
    except Exception:
        logger.exception(
            "ensure_marketplace_type_column failed; will retry on next startup"
        )


def ensure_llm_call_logs_table() -> None:
    """M26: create ``llm_call_logs`` table + composite indexes if missing.

    Mirrors the house ``ensure_*`` pattern (gates on ``_table_exists`` /
    ``_index_exists`` so re-running on every uvicorn boot is a no-op).
    We intentionally do NOT use ``CREATE TABLE IF NOT EXISTS`` to match
    the surrounding style; the table-creation is one-shot on a fresh
    DB and a no-op on a dev DB that already has the table.

    Schema notes:

    - JSON columns for ``messages`` / ``tool_calls`` / ``system_messages``
      — full payload storage is the explicit M26 design choice
      (DB may grow fast; M27+ will revisit gzip / archival).
    - ``call_id`` is a UUID string (unique) — distinguishes individual
      LLM invocations inside a single user request (chat stream +
      follow-up tool rounds).
    - ``trace_id`` groups all calls for one user message. The
      ``(trace_id, call_index)`` index lets the UI fetch a trace's
      full timeline cheaply.
    - ``parent_call_id`` links nested calls (e.g. an aggregated LLM
      that was synthesised from N worker LLM calls inside a team
      orchestration).
    - The composite indexes target the most common filter shapes the
      new ``/logs/llm-calls`` UI will issue: tenant+time, module+time,
      model+time, conversation+time, workflow+run, status+time.

    Spec: docs/superpowers/specs/2026-06-14-llm-call-logging-design.md
    """
    from lumen_models.llm_call_log import LLMCallLog  # noqa
    if _table_exists("llm_call_logs"):
        return
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE llm_call_logs ("
            "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "call_id VARCHAR(36) NOT NULL, "
            "parent_call_id VARCHAR(36) NULL, "
            "trace_id VARCHAR(36) NOT NULL, "
            "call_type VARCHAR(64) NOT NULL, "
            "call_index INT NOT NULL DEFAULT 0, "
            "tenant_id INT NULL, "
            "user_id INT NULL, "
            "username VARCHAR(100) NULL, "
            "client_app VARCHAR(50) NULL, "
            "conversation_id INT NULL, "
            "message_id INT NULL, "
            "agent_id INT NULL, "
            "team_id INT NULL, "
            "team_member_id INT NULL, "
            "workflow_id INT NULL, "
            "workflow_run_id INT NULL, "
            "workflow_node_id VARCHAR(64) NULL, "
            "image_id INT NULL, "
            "model_type VARCHAR(50) NULL, "
            "model_name VARCHAR(100) NOT NULL, "
            "model_config_id INT NULL, "
            "temperature FLOAT NULL, "
            "max_tokens INT NULL, "
            "system_messages JSON NULL, "
            "user_message TEXT NULL, "
            "messages JSON NULL, "
            "tools JSON NULL, "
            "extra_params JSON NULL, "
            "input_chars INT NULL, "
            "input_tokens_estimate INT NULL, "
            "response_content TEXT NULL, "
            "finish_reason VARCHAR(50) NULL, "
            "tool_calls JSON NULL, "
            "output_chars INT NULL, "
            "output_tokens_estimate INT NULL, "
            "token_usage JSON NULL, "
            "started_at DATETIME NOT NULL, "
            "finished_at DATETIME NULL, "
            "duration_ms INT NULL, "
            "first_token_latency_ms INT NULL, "
            "status VARCHAR(20) NULL DEFAULT 'success', "
            "error_type VARCHAR(100) NULL, "
            "error_message TEXT NULL, "
            "retry_count INT NULL DEFAULT 0, "
            "request_ip VARCHAR(50) NULL, "
            "user_agent VARCHAR(500) NULL, "
            "extra JSON NULL, "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP "
            "ON UPDATE CURRENT_TIMESTAMP, "
            "UNIQUE KEY uq_lcl_call_id (call_id), "
            "INDEX idx_lcl_parent_call_id (parent_call_id), "
            "INDEX idx_lcl_trace_id (trace_id), "
            "INDEX idx_lcl_tenant_id (tenant_id), "
            "INDEX idx_lcl_user_id (user_id), "
            "INDEX idx_lcl_conversation_id (conversation_id), "
            "INDEX idx_lcl_message_id (message_id), "
            "INDEX idx_lcl_agent_id (agent_id), "
            "INDEX idx_lcl_team_id (team_id), "
            "INDEX idx_lcl_workflow_id (workflow_id), "
            "INDEX idx_lcl_workflow_run_id (workflow_run_id), "
            "INDEX idx_lcl_image_id (image_id), "
            "INDEX idx_lcl_model_config_id (model_config_id), "
            "INDEX idx_lcl_status (status), "
            "INDEX idx_lcl_tenant_time (tenant_id, created_at), "
            "INDEX idx_lcl_module_time (call_type, created_at), "
            "INDEX idx_lcl_model_time (model_name, created_at), "
            "INDEX idx_lcl_conv_time (conversation_id, created_at), "
            "INDEX idx_lcl_workflow (workflow_id, workflow_run_id), "
            "INDEX idx_lcl_trace (trace_id, call_index), "
            "INDEX idx_lcl_status_time (status, created_at), "
            "CONSTRAINT fk_lcl_tenant_id "
            "FOREIGN KEY (tenant_id) REFERENCES tenants(id), "
            "CONSTRAINT fk_lcl_user_id "
            "FOREIGN KEY (user_id) REFERENCES users(id), "
            "CONSTRAINT fk_lcl_conversation_id "
            "FOREIGN KEY (conversation_id) REFERENCES conversations(id), "
            "CONSTRAINT fk_lcl_message_id "
            "FOREIGN KEY (message_id) REFERENCES messages(id), "
            "CONSTRAINT fk_lcl_agent_id "
            "FOREIGN KEY (agent_id) REFERENCES agents(id), "
            "CONSTRAINT fk_lcl_team_id "
            "FOREIGN KEY (team_id) REFERENCES agent_teams(id), "
            "CONSTRAINT fk_lcl_workflow_id "
            "FOREIGN KEY (workflow_id) REFERENCES workflows(id), "
            "CONSTRAINT fk_lcl_workflow_run_id "
            "FOREIGN KEY (workflow_run_id) REFERENCES workflow_runs(id), "
            "CONSTRAINT fk_lcl_image_id "
            "FOREIGN KEY (image_id) REFERENCES generated_images(id), "
            "CONSTRAINT fk_lcl_model_config_id "
            "FOREIGN KEY (model_config_id) REFERENCES model_configs(id)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        ))


def ensure_llm_call_logs_context_ledger() -> None:
    """S0 (2026-12-17): add ``context_ledger`` JSON column to ``llm_call_logs``.

    上下文账本(见 ``lumen_services/context_ledger.py``)按段记录一次请求的
    prompt 体积 —— 现在项目里各处只有**局部**上限(召回记忆 4000 字符 /
    core 块 2000 字符 / KB top-3),没有任何一处把它们加起来;历史消息在
    管线 B 里更是全量加载。这一列是"上下文到底被谁占满了"的落点。

    列**可空**:账本开关关着时是 NULL,老行不受影响。

    幂等:``_column_exists`` 守卫 —— 每次 uvicorn 启动都跑,第二遍是
    no-op。回归见 ``tests/unit/test_database_migrations.py``。
    """
    if _column_exists("llm_call_logs", "context_ledger"):
        return
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE llm_call_logs "
            "ADD COLUMN context_ledger JSON NULL"
        ))


def ensure_generated_images_table() -> None:
    """Create ``generated_images`` table if it doesn't exist.

    Spec: docs/superpowers/specs/2026-06-11-image-generation-design.md §3.2

    Uses ``Base.metadata.create_all`` which is idempotent — safe to call
    on every uvicorn restart. Existing tables are not touched.

    Note: this only creates the table; subsequent column-level
    migrations (none today) would need their own ``ensure_*`` helper
    following the ``_column_exists`` pattern used by the other
    migrations in this file.
    """
    from lumen_models.image_generation import GeneratedImage  # noqa
    _create_table(GeneratedImage)


def ensure_generated_audios_table() -> None:
    """M35: create ``generated_audios`` table if it doesn't exist.

    Mirrors the M22 ``ensure_generated_images_table`` pattern — uses
    ``Base.metadata.create_all`` which is idempotent. The table is
    declared on ``GeneratedAudio`` (lumen_models.tts) with all
    composite indexes (``ix_gen_audios_tenant_status_created``) so
    list pages stay fast.
    """
    from lumen_models.tts import GeneratedAudio  # noqa
    _create_table(GeneratedAudio)


def ensure_subtitles_table() -> None:
    """M35: create ``subtitles`` table if it doesn't exist.

    Idempotent via ``Base.metadata.create_all``. The composite index
    ``ix_subtitles_tenant_created`` keeps the per-tenant history list
    query O(log n) on (tenant_id, created_at DESC).
    """
    from lumen_models.subtitle import Subtitle  # noqa
    _create_table(Subtitle)


def ensure_playbooks_table() -> None:
    """M35: create ``playbooks`` table if it doesn't exist.

    The unique index ``uq_playbook_tenant_name`` on (tenant_id, name) is
    declared in ``Playbook.__table_args__`` and created automatically by
    ``create_all``. Built-in playbooks share ``tenant_id=1``; per-tenant
    custom playbooks use the tenant's own id.
    """
    from lumen_models.playbook import Playbook  # noqa
    _create_table(Playbook)


def ensure_stock_assets_table() -> None:
    """M36.2.1: create ``stock_assets`` table if it doesn't exist.

    Mirrors the M22/M35 ``ensure_*`` pattern — ``Base.metadata.create_all``
    is idempotent. The composite index ``ix_stock_assets_category_created``
    is declared in ``StockAsset.__table_args__`` and is created
    automatically, keeping the gallery list query O(log n) on
    ``(category, created_at DESC)``.
    """
    from lumen_models.stock_asset import StockAsset  # noqa
    _create_table(StockAsset)


def ensure_stock_musics_table() -> None:
    """M36.2.2: create ``stock_musics`` table if it doesn't exist.

    Mirrors ``ensure_stock_assets_table`` (M36.2.1) — the model declares
    ``ix_stock_musics_category_created`` in ``StockMusic.__table_args__``
    so ``create_all`` picks it up automatically, keeping the gallery
    list query O(log n) on ``(category, created_at DESC)``.
    """
    from lumen_models.stock_music import StockMusic  # noqa
    _create_table(StockMusic)


def ensure_workspace_member_permissions_table() -> None:
    """M38.2.x v2: create ``workspace_member_permissions`` table.

    New ACL grants table for workspace-scoped RBAC. The ``UNIQUE
    (workspace_id, user_id, permission)`` constraint, the
    ``idx_wmp_user`` / ``idx_wmp_ws`` reverse-lookup indexes, and the
    FK CASCADE behaviour all come from the model's ``__table_args__``
    + ``Column(... ondelete=...)`` declarations, so
    ``Base.metadata.create_all`` is enough to create everything
    idempotently.

    The table is empty on first install — owner-bypass and
    ``workspace_id IS NULL`` legacy open-access are enforced in code
    (see ``permission_service``), no data backfill needed.

    Spec: ``docs-internal/superpowers/specs/2026-08-27-workspace-rbac.md`` § 3.1.
    """
    from lumen_models.workspace_member_permission import (  # noqa: F401
        WorkspaceMemberPermission,
    )
    _create_table(WorkspaceMemberPermission)


def ensure_generated_videos_table() -> None:
    """M36: create ``generated_videos`` table if it doesn't exist.

    Mirrors ``ensure_generated_audios_table`` (M35) — ``Base.metadata.
    create_all`` is idempotent, so re-running is a no-op. The composite
    index ``ix_gen_videos_tenant_status_created`` is declared on
    ``GeneratedVideo.__table_args__`` and created automatically, keeping
    the per-tenant history list query O(log n) on
    (tenant_id, status, created_at DESC).

    The table also references ``conversations`` / ``generated_audios`` /
    ``subtitles`` / ``playbooks`` via FK — those tables are created by
    earlier ``ensure_*`` calls (M22/M35/M1), so this must run AFTER
    them in the startup sequence (wired in ``lumen_main.py``).
    """
    from lumen_models.video import GeneratedVideo  # noqa
    _create_table(GeneratedVideo)


def ensure_agent_kb_retrieval_config() -> None:
    """M21: add ``kb_retrieval_config`` JSON column to ``agents``.

    Per-agent knob for the multi-KB RAG retrieval that M21 introduces:

    - ``top_k`` (int): how many chunks to fetch from EACH bound KB
      before fusion. Default 3 (was the single-KB hard-coded value).
    - ``rrf_k`` (int): RRF (Reciprocal Rank Fusion) constant — bigger
      = flatter weighting across ranks. Default 30 (the canonical
      RRF constant used in the original Cormack et al. 2009 paper
      and in most production RAG stacks; matches the value used in
      the T4 _rrf_fuse unit test).

    Stored as a JSON object so we can extend it (e.g. with
    per-KB weight overrides) in a follow-up release without another
    migration. Nullable + backfilled on legacy rows so the column
    has a sane default the moment a row is read by the runner.

    Idempotent: ``_column_exists`` guards the ALTER; the backfill
    UPDATE is gated on ``IS NULL`` so re-running is a no-op even if
    the user has since edited a row's config.

    On any failure (e.g. MySQL MDL held by a stale uvicorn worker —
    see MEMORY.md "taskkill /F" entry), log and return so app
    startup continues; the next restart will retry the migration.
    """
    import json as _json
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("agents", "kb_retrieval_config"):
                conn.execute(text(
                    "ALTER TABLE agents "
                    "ADD COLUMN kb_retrieval_config JSON"
                ))
            # Backfill legacy rows. IS NULL guard makes this safe to
            # re-run; the bound parameter carries the JSON literal
            # (NOT a string — MySQL would happily accept a string for
            # a JSON column but pymysql's parameter binding becomes
            # ambiguous around JSON quoting).
            conn.execute(
                text(
                    "UPDATE agents SET kb_retrieval_config = :default "
                    "WHERE kb_retrieval_config IS NULL"
                ).bindparams(default=_json.dumps({"top_k": 3, "rrf_k": 30}))
            )
    except Exception:
        logger.exception(
            "ensure_agent_kb_retrieval_config failed; will retry on next startup"
        )


def ensure_agents_created_by() -> None:
    """2026-12-22: add nullable ``created_by`` column to ``agents``.

    **归属标注**(不是访问控制):记录「谁建的这个 agent」。

    ⚠️ **不要**把它当成可见性依据 —— agent 是租户内共享的协作资源,
    会被 agent_team / workflow / 外部 widget 引用。可见性只按
    ``tenant_id`` 判定(见 ``lumen_api/v1/agent.py``)。

    可空:存量行全是 NULL —— 不给存量行编造创建者。

    幂等:
    - ``_column_exists`` 守住 ALTER(第二遍不会撞 1060 "Duplicate column");
    - ``_index_exists`` 守住 CREATE INDEX(MySQL 的 CREATE INDEX 不幂等,
      第二遍会撞 1061 "Duplicate key name");
    - FK 约束用 ``_fk_exists`` 守住。

    索引名用 ``ix_agents_created_by`` —— 和 ORM ``index=True`` 生成的名字
    一致,这样 ``create_tables()`` 建出来的新库和 ``ensure_*()`` 迁移过的
    老库是同一套 schema(Phase 1 3.4 的教训)。

    FK 用 ``ON DELETE SET NULL``:删用户时把归属置空,而不是让 FK 1451
    把删用户请求打成 500。

    失败不拦启动:记日志返回,下次启动重试(MySQL MDL 被陈旧 worker 占着
    是常态)。
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("agents", "created_by"):
                conn.execute(text(
                    "ALTER TABLE agents "
                    "ADD COLUMN created_by INT NULL "
                    "COMMENT '创建者 user.id;归属标注,非访问控制'"
                ))
            if not _index_exists("agents", "ix_agents_created_by"):
                conn.execute(text(
                    "CREATE INDEX ix_agents_created_by "
                    "ON agents (created_by)"
                ))
            if not _fk_exists("agents", "fk_agents_created_by"):
                conn.execute(text(
                    "ALTER TABLE agents "
                    "ADD CONSTRAINT fk_agents_created_by "
                    "FOREIGN KEY (created_by) REFERENCES users(id) "
                    "ON DELETE SET NULL"
                ))
    except Exception:
        logger.exception(
            "ensure_agents_created_by failed; will retry on next startup"
        )


def ensure_agents_context_budget_enforced() -> None:
    """S5: add nullable ``context_budget_enforced`` column to ``agents``.

    三态开关:

    - ``NULL``    —— 继承全局 ``AGENT_CONTEXT_BUDGET_ENFORCED``;
    - ``TRUE``    —— 该 agent 强制开启上下文降级;
    - ``FALSE``   —— 该 agent 强制关闭(即使全局开着)。

    刻意**可空且不回落**:存量行全是 NULL,行为与 S5 之前逐字节相同
    (H1 默认行为不变)。要"回到继承"就显式写 NULL。

    幂等:``_column_exists`` 守住 ALTER —— 跑两次第二次不抛
    (回归测试见 ``tests/unit/test_database_migrations.py``)。

    失败不拦启动:记日志返回,下次启动重试(MySQL MDL 被陈旧 worker 占着
    是常态 —— 见 MEMORY.md "taskkill /F" 那条)。
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("agents", "context_budget_enforced"):
                conn.execute(text(
                    "ALTER TABLE agents "
                    "ADD COLUMN context_budget_enforced TINYINT(1) NULL"
                ))
    except Exception:
        logger.exception(
            "ensure_agents_context_budget_enforced failed; "
            "will retry on next startup"
        )


def ensure_embedding_call_logs_table() -> None:
    """M27: create ``embedding_call_logs`` table + composite indexes if missing.

    Mirrors ``ensure_llm_call_logs_table`` (M26). Idempotent — guards on
    ``_table_exists`` so re-running on every uvicorn boot is a no-op.

    Schema notes:
    - text is NOT stored in full — ``text_preview`` is the first 200
      chars, ``text_chars`` records the full character count.
    - Embedding vectors are NEVER stored (a 768d float32 vector is ~3KB
      and a 1M-row table would be 3GB — not worth it). Only ``embedding_dim``
      and ``embedding_bytes`` are recorded.
    - JSON ``extra`` column stores per-call hints (e.g.
      ``{is_dim_probe: true}`` for cold-start probes, or top_k /
      filter_expr for retrieval calls).

    Spec: docs/superpowers/specs/2026-06-15-embedding-trace-retention.md
    """
    from lumen_models.embedding_call_log import EmbeddingCallLog  # noqa
    if _table_exists("embedding_call_logs"):
        return
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE embedding_call_logs ("
            "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "call_id VARCHAR(36) NOT NULL, "
            "parent_call_id VARCHAR(36) NULL, "
            "trace_id VARCHAR(36) NOT NULL, "
            "call_type VARCHAR(64) NOT NULL, "
            "call_index INT NOT NULL DEFAULT 0, "
            "tenant_id INT NULL, "
            "user_id INT NULL, "
            "username VARCHAR(100) NULL, "
            "client_app VARCHAR(50) NULL, "
            "conversation_id INT NULL, "
            "agent_id INT NULL, "
            "team_id INT NULL, "
            "workflow_id INT NULL, "
            "workflow_run_id INT NULL, "
            "workflow_node_id VARCHAR(64) NULL, "
            "knowledge_base_id INT NULL, "
            "model_type VARCHAR(50) NULL, "
            "model_name VARCHAR(100) NOT NULL, "
            "model_config_id INT NULL, "
            "text_preview VARCHAR(200) NULL, "
            "text_chars INT NULL, "
            "is_batch TINYINT(1) NOT NULL DEFAULT 0, "
            "batch_size INT NULL, "
            "embedding_dim INT NULL, "
            "embedding_bytes INT NULL, "
            "started_at DATETIME NOT NULL, "
            "finished_at DATETIME NULL, "
            "duration_ms INT NULL, "
            "status VARCHAR(20) NULL DEFAULT 'success', "
            "error_type VARCHAR(100) NULL, "
            "error_message TEXT NULL, "
            "retry_count INT NULL DEFAULT 0, "
            "request_ip VARCHAR(50) NULL, "
            "user_agent VARCHAR(500) NULL, "
            "extra JSON NULL, "
            "archived_at DATETIME NULL, "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP "
            "ON UPDATE CURRENT_TIMESTAMP, "
            "UNIQUE KEY uq_ecl_call_id (call_id), "
            "INDEX idx_ecl_parent_call_id (parent_call_id), "
            "INDEX idx_ecl_trace_id (trace_id), "
            "INDEX idx_ecl_tenant_id (tenant_id), "
            "INDEX idx_ecl_user_id (user_id), "
            "INDEX idx_ecl_conversation_id (conversation_id), "
            "INDEX idx_ecl_agent_id (agent_id), "
            "INDEX idx_ecl_team_id (team_id), "
            "INDEX idx_ecl_workflow_id (workflow_id), "
            "INDEX idx_ecl_workflow_run_id (workflow_run_id), "
            "INDEX idx_ecl_knowledge_base_id (knowledge_base_id), "
            "INDEX idx_ecl_model_config_id (model_config_id), "
            "INDEX idx_ecl_status (status), "
            "INDEX idx_ecl_archived (archived_at), "
            "INDEX idx_ecl_tenant_time (tenant_id, created_at), "
            "INDEX idx_ecl_model_time (model_config_id, created_at), "
            "INDEX idx_ecl_kb (knowledge_base_id, created_at), "
            "INDEX idx_ecl_trace (trace_id, call_index), "
            "INDEX idx_ecl_status_time (status, created_at), "
            "INDEX idx_ecl_call_type_time (call_type, created_at), "
            "CONSTRAINT fk_ecl_tenant_id "
            "FOREIGN KEY (tenant_id) REFERENCES tenants(id), "
            "CONSTRAINT fk_ecl_user_id "
            "FOREIGN KEY (user_id) REFERENCES users(id), "
            "CONSTRAINT fk_ecl_conversation_id "
            "FOREIGN KEY (conversation_id) REFERENCES conversations(id), "
            "CONSTRAINT fk_ecl_agent_id "
            "FOREIGN KEY (agent_id) REFERENCES agents(id), "
            "CONSTRAINT fk_ecl_team_id "
            "FOREIGN KEY (team_id) REFERENCES agent_teams(id), "
            "CONSTRAINT fk_ecl_workflow_id "
            "FOREIGN KEY (workflow_id) REFERENCES workflows(id), "
            "CONSTRAINT fk_ecl_workflow_run_id "
            "FOREIGN KEY (workflow_run_id) REFERENCES workflow_runs(id), "
            "CONSTRAINT fk_ecl_knowledge_base_id "
            "FOREIGN KEY (knowledge_base_id) REFERENCES knowledge_bases(id), "
            "CONSTRAINT fk_ecl_model_config_id "
            "FOREIGN KEY (model_config_id) REFERENCES model_configs(id)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        ))


def ensure_soft_delete_columns() -> None:
    """M27: add ``archived_at DATETIME NULL`` to ``llm_call_logs`` (and
    embedding_call_logs if the table already exists with the original
    M27-prerelease schema that lacked it).

    Idempotent — guards on ``_column_exists``. The retention scheduler
    (``app/services/retention_scheduler.py``) flips ``archived_at`` on
    rows 90+ days old and hard-deletes 180+ day rows.

    Spec: docs/superpowers/specs/2026-06-15-embedding-trace-retention.md
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if _table_exists("llm_call_logs") and not _column_exists(
                "llm_call_logs", "archived_at"
            ):
                conn.execute(text(
                    "ALTER TABLE llm_call_logs ADD COLUMN archived_at DATETIME NULL"
                ))
                # Index speeds up the cron's "WHERE archived_at IS NULL"
                # filter when scanning for soft-delete candidates.
                if not _index_exists("llm_call_logs", "idx_lcl_archived"):
                    conn.execute(text(
                        "CREATE INDEX idx_lcl_archived ON llm_call_logs (archived_at)"
                    ))
            if _table_exists("embedding_call_logs") and not _column_exists(
                "embedding_call_logs", "archived_at"
            ):
                conn.execute(text(
                    "ALTER TABLE embedding_call_logs ADD COLUMN archived_at DATETIME NULL"
                ))
                if not _index_exists("embedding_call_logs", "idx_ecl_archived"):
                    conn.execute(text(
                        "CREATE INDEX idx_ecl_archived ON embedding_call_logs (archived_at)"
                    ))
    except Exception:
        logger.exception(
            "ensure_soft_delete_columns failed; will retry on next startup"
        )


def ensure_faq_entries_table() -> None:
    """M31: create the ``faq_entries`` table for the Q&A entry feature.

    Each row is a manually-entered Q&A pair (1 row → 1 virtual
    ``Document`` (doc_type='qa_pair') + 1 ``DocumentChunk``). The
    chunk is what gets embedded into the per-KB vector store; the
    FAQEntry row is the user-facing CRUD handle (question/answer/
    category/tags editable via the API).

    Idempotency: gated on ``_table_exists`` so re-running on every
    uvicorn boot is a clean no-op. We intentionally do NOT use
    ``CREATE TABLE IF NOT EXISTS`` here — the rest of the file's
    ``ensure_*`` helpers all use the INFORMATION_SCHEMA-gate
    pattern, and the test
    ``tests/unit/test_ensure_faq_entries.py`` locks the contract
    that calling this twice never raises.

    Schema notes:
    - ``tenant_id`` is intentionally NOT a column. Tenant isolation
      goes through ``knowledge_bases.tenant_id`` via JOIN at the
      API layer (same convention as ``Document.tenant_id`` — the
      column exists on the row for audit but isn't the source of
      truth for isolation; the parent KB is).
    - ``tags`` is JSON (list of strings) to match the project's
      ``MarketplaceSkill.type_config`` convention.
    - FK actions: ON DELETE CASCADE on the KB / doc / chunk FKs
      so the OS-level cleanup is atomic; ON DELETE RESTRICT on
      ``embedding_model_config_id`` so a ModelConfig can't be
      hard-deleted while FAQs still reference it; SET NULL on
      ``created_by`` so a user deletion doesn't take the FAQ
      with it.
    - Indexes: ``knowledge_base_id`` (the hot filter for list
      endpoints), ``category`` (for the category-filter UI), and
      the composite ``(knowledge_base_id, category)`` to back the
      list-by-KB-and-category query the UI issues.

    Spec: docs/superpowers/specs/2026-06-17-faq-entry.md
    """
    if _table_exists("faq_entries"):
        # Table already exists (probably auto-created by ORM
        # create_all() on a dev DB that pre-dated this ensure
        # helper). Make sure the canonical index names exist —
        # SQLAlchemy's auto-named FK indexes use
        # ``ix_faq_entries_knowledge_base_id`` instead of the
        # shorter ``ix_faq_entries_kb`` we want for hot-path KB
        # filter queries, and we may be missing the composite
        # ``(knowledge_base_id, category)`` index entirely.
        with engine.begin() as conn:
            for idx_name, cols in (
                ("ix_faq_entries_kb", "(knowledge_base_id)"),
                ("ix_faq_entries_category", "(category)"),
                ("ix_faq_entries_kb_category", "(knowledge_base_id, category)"),
            ):
                if not _index_exists("faq_entries", idx_name):
                    conn.execute(text(
                        f"CREATE INDEX {idx_name} ON faq_entries {cols}"
                    ))
        return

    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE faq_entries ("
            "id INT NOT NULL AUTO_INCREMENT PRIMARY KEY, "
            "knowledge_base_id INT NOT NULL, "
            "question TEXT NOT NULL, "
            "answer TEXT NOT NULL, "
            "category VARCHAR(50) NULL, "
            "tags JSON NULL, "
            "vector_id VARCHAR(100) NULL, "
            "document_id INT NOT NULL, "
            "chunk_id INT NOT NULL, "
            "embedding_model_config_id INT NULL, "
            "created_by INT NULL, "
            "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP "
            "ON UPDATE CURRENT_TIMESTAMP, "
            "INDEX ix_faq_entries_kb (knowledge_base_id), "
            "INDEX ix_faq_entries_category (category), "
            "INDEX ix_faq_entries_kb_category (knowledge_base_id, category), "
            "CONSTRAINT fk_faq_entries_kb "
            "FOREIGN KEY (knowledge_base_id) REFERENCES knowledge_bases(id) "
            "ON DELETE CASCADE, "
            "CONSTRAINT fk_faq_entries_document "
            "FOREIGN KEY (document_id) REFERENCES documents(id) "
            "ON DELETE CASCADE, "
            "CONSTRAINT fk_faq_entries_chunk "
            "FOREIGN KEY (chunk_id) REFERENCES document_chunks(id) "
            "ON DELETE CASCADE, "
            "CONSTRAINT fk_faq_entries_mc "
            "FOREIGN KEY (embedding_model_config_id) REFERENCES model_configs(id) "
            "ON DELETE RESTRICT, "
            "CONSTRAINT fk_faq_entries_user "
            "FOREIGN KEY (created_by) REFERENCES users(id) "
            "ON DELETE SET NULL"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
        ))


# ---------------------------------------------------------------------------
# M32: 公众号助手 (WeChat Publisher) — 6 张表 wx_accounts / wx_templates /
# wx_drafts / wx_draft_sections / wx_materials / wx_publish_records
#
# Spec: docs/superpowers/specs/2026-06-17-wx-publisher-design.md §3
#
# Each ensure_* follows the project house pattern:
#   1. ``Base.metadata.create_all`` for the table (idempotent — won't
#      touch an existing table) — this is the preferred path for NEW
#      tables because it picks up FKs, indexes, column types
#      (LONGTEXT/MEDIUMBLOB) and UniqueConstraints from the declarative
#      model in one shot.
#   2. Idempotent ``_index_exists`` guards for any composite/secondary
#      indexes not auto-emitted by ``create_all`` (none here — every
#      index is declared in the model's ``__table_args__``).
# ---------------------------------------------------------------------------


def ensure_wx_accounts_table() -> None:
    """M32: create ``wx_accounts`` table if missing.

    Spec: docs/superpowers/specs/2026-06-17-wx-publisher-design.md §3.1

    All indexes + the ``UNIQUE(tenant_id, app_id)`` constraint are
    declared in ``WxTemplate.__table_args__`` and are emitted by
    ``Base.metadata.create_all`` on a fresh DB, so this helper has
    nothing else to do.
    """
    from lumen_models.wx_publisher import WxAccount  # noqa
    _create_table(WxAccount)


def ensure_wx_templates_table() -> None:
    """M32: create ``wx_templates`` table if missing.

    Spec: docs/superpowers/specs/2026-06-17-wx-publisher-design.md §3.2
    """
    from lumen_models.wx_publisher import WxTemplate  # noqa
    _create_table(WxTemplate)


def ensure_wx_drafts_table() -> None:
    """M32: create ``wx_drafts`` table if missing.

    Spec: docs/superpowers/specs/2026-06-17-wx-publisher-design.md §3.3
    """
    from lumen_models.wx_publisher import WxDraft  # noqa
    _create_table(WxDraft)


def ensure_wx_draft_sections_table() -> None:
    """M32: create ``wx_draft_sections`` table if missing.

    Spec: docs/superpowers/specs/2026-06-17-wx-publisher-design.md §3.4

    The ``UNIQUE(draft_id, order_index)`` constraint is declared in
    ``WxDraftSection.__table_args__`` and emitted automatically.
    """
    from lumen_models.wx_publisher import WxDraftSection  # noqa
    _create_table(WxDraftSection)


def ensure_wx_materials_table() -> None:
    """M32: create ``wx_materials`` table if missing.

    Spec: docs/superpowers/specs/2026-06-17-wx-publisher-design.md §3.5
    """
    from lumen_models.wx_publisher import WxMaterial  # noqa
    _create_table(WxMaterial)


def ensure_wx_publish_records_table() -> None:
    """M32: create ``wx_publish_records`` table if missing.

    Spec: docs/superpowers/specs/2026-06-17-wx-publisher-design.md §3.6
    """
    from lumen_models.wx_publisher import WxPublishRecord  # noqa
    _create_table(WxPublishRecord)


# ---------------------------------------------------------------------------
# M33: 客户管理(CRM) - 3 张新表 customers / customer_follow_ups /
# customer_field_definitions。所有 INDEX + UNIQUE 都在 model.__table_args__
# 里声明,create_all 一次性建好。
# ---------------------------------------------------------------------------

def ensure_customers_table() -> None:
    """M33: create ``customers`` table if missing.

    Spec: docs/superpowers/specs/2026-06-20-customer-management-design.md §3.1
    """
    from lumen_models.customer import Customer  # noqa
    _create_table(Customer)


def ensure_customer_follow_ups_table() -> None:
    """M33: create ``customer_follow_ups`` table if missing.

    Spec: docs/superpowers/specs/2026-06-20-customer-management-design.md §3.2
    """
    from lumen_models.customer import CustomerFollowUp  # noqa
    _create_table(CustomerFollowUp)


def ensure_customer_field_definitions_table() -> None:
    """M33: create ``customer_field_definitions`` table if missing.

    Spec: docs/superpowers/specs/2026-06-20-customer-management-design.md §3.3
    """
    from lumen_models.customer import CustomerFieldDefinition  # noqa
    _create_table(CustomerFieldDefinition)


# --------------------------------------------------------------------------- #
# M33: Text2SQL (智能问数) — 2 张表                                            #
# --------------------------------------------------------------------------- #


def ensure_text2sql_data_sources_table() -> None:
    """M33: create ``text2sql_data_sources`` table if missing.

    Spec: docs/superpowers/specs/2026-06-20-text2sql-design.md §3.1
    """
    from lumen_models.text2sql import Text2SqlDataSource  # noqa
    _create_table(Text2SqlDataSource)


def ensure_text2sql_queries_table() -> None:
    """M33: create ``text2sql_queries`` table if missing.

    Must run AFTER ``ensure_text2sql_data_sources_table`` because
    ``text2sql_queries.data_source_id`` has a FK to
    ``text2sql_data_sources.id``.

    Idempotency: ``create_all`` is a no-op for tables that already
    exist with matching column types. The composite index
    ``ix_text2sql_queries_tenant_status_created`` is part of the
    model ``__table_args__`` so ``create_all`` creates it on a fresh
    DB; on an existing DB the helper is a no-op.
    """
    from lumen_models.text2sql import Text2SqlQuery  # noqa
    _create_table(Text2SqlQuery)


# --------------------------------------------------------------------------- #
# M34: Platform-wide system KV config (skill_http_allowed_domains + future) #
# --------------------------------------------------------------------------- #


# Default HTTP allowlist seeded into SystemConfig on first startup.
# Mirrors the 3 free public APIs the marketplace ships by default in the
# same PR (weather / forex / short-URL). Operators may add/remove
# domains via SQL; this seed only fires when the row is missing, so it
# never clobbers a manually-edited list.
_DEFAULT_SKILL_HTTP_ALLOWED_DOMAINS = [
    "api.open-meteo.com",
    "api.frankfurter.app",
    "is.gd",
]


def ensure_system_configs_table() -> None:
    """M34: create ``system_configs`` table if missing.

    Used by ``HttpExecutor._resolve_allowed_domains`` to gate M16 HTTP
    skills against an SSRF allowlist. Also seeds the default
    ``skill_http_allowed_domains`` row on first startup when the row is
    absent (idempotent: existing rows are left untouched so manual
    operator edits survive a backend restart).

    Idempotency: ``create_all`` is a no-op when the table + columns
    already exist with matching types. The seed uses an
    ``INSERT ... ON DUPLICATE KEY UPDATE`` style guard at the Python
    layer (check-then-insert) because the value payload is JSON and we
    don't want it to drift if an operator ever hand-edits.
    """
    from lumen_models.system_config import SystemConfig  # noqa

    _create_table(SystemConfig)

    db = SessionLocal()
    try:
        existing = (
            db.query(SystemConfig)
            .filter(SystemConfig.key == "skill_http_allowed_domains")
            .first()
        )
        if existing is None:
            db.add(SystemConfig(
                key="skill_http_allowed_domains",
                value=list(_DEFAULT_SKILL_HTTP_ALLOWED_DOMAINS),
            ))
            db.commit()
    finally:
        db.close()


def ensure_skills_tenant_id() -> None:
    """Skill 表添加 tenant_id 列（nullable）+ 索引。

    - tenant_id = NULL  → 内置技能，平台可见，各租户只能读不能写
    - tenant_id = N     → 租户 N 的自定义技能，只有 N 能读写

    幂等：列已存在时为 no-op。
    已安装的自定义技能（名字含 _{数字} 结尾）从名字解析 tenant_id；
    内置技能保持 tenant_id = NULL。
    """
    with engine.connect() as conn:
        if not _column_exists("skills", "tenant_id"):
            conn.execute(text("ALTER TABLE skills ADD COLUMN tenant_id INT NULL"))
            conn.execute(text("CREATE INDEX ix_skills_tenant_id ON skills(tenant_id)"))
            conn.commit()

        # 回填已安装自定义技能的 tenant_id（名字如 xxx_5 → tenant_id=5）
        # 加 2147483647 (INT signed max) 上限防御:test fixture 残留的名字
        # 可能含毫秒时间戳后缀(> 2^31),CAST 会抛 1264 Out of range。
        # 那些是测试污染行,不应该破坏 uvicorn 启动 — 跳过即可,
        # tenant_id 留 NULL 不会破坏业务(只代表无法追溯租户来源)。
        conn.execute(text("""
            UPDATE skills
            SET tenant_id = CAST(SUBSTRING_INDEX(name, '_', -1) AS UNSIGNED)
            WHERE tenant_id IS NULL
              AND is_builtin = FALSE
              AND name REGEXP '_[0-9]+$'
              AND SUBSTRING_INDEX(name, '_', -1) REGEXP '^[0-9]+$'
              AND CAST(SUBSTRING_INDEX(name, '_', -1) AS UNSIGNED) <= 2147483647
        """))
        conn.commit()


def ensure_skill_type_column() -> None:
    """Skill 表添加 type 列（默认 'prompt'）。

    - prompt = LLM 调用型技能（渲染后送 LLM）
    - script = Python 脚本型技能（SkillScriptExecutor 执行）

    幂等：列已存在时为 no-op。现有行的 type 默认填 'prompt'。
    """
    with engine.connect() as conn:
        if not _column_exists("skills", "type"):
            conn.execute(text(
                "ALTER TABLE skills ADD COLUMN type VARCHAR(20) NOT NULL DEFAULT 'prompt'"
            ))
            conn.commit()


def ensure_eval_datasets_table() -> None:
    """M37.1: create the eval_datasets + eval_dataset_items tables for the
    RAG evaluation suite.

    Mirrors the M22/M35/M36.2.1 ensure_* pattern — Base.metadata.create_all
    is idempotent, so re-running on every uvicorn boot is a clean no-op.

    Why ``Base.metadata.create_all(bind=engine)`` (no ``tables=[...]``):

    ``EvalDataset`` carries FKs to ``knowledge_bases`` / ``tenants`` /
    ``users``, and ``EvalDatasetItem`` FKs to ``eval_datasets``. When
    ``tables=[...]`` is passed, SQLAlchemy's FK resolver only sees the
    explicitly-listed tables and raises
    ``NoReferencedTableError: Foreign key ... could not find table
    'knowledge_bases'`` even if the referenced model is already
    registered on ``Base.metadata``. The existing ``create_tables()``
    helper (line 18) already runs ``create_all(bind=engine)`` with no
    ``tables`` arg as the canonical "make sure every declared model
    exists" entry point; calling the same here keeps the behaviour
    consistent (idempotent: ``CREATE TABLE IF NOT EXISTS`` for each
    declared table — no-op for the ~50 existing tables, real DDL for
    the two new M37 tables). It does require the caller to have
    imported all ORM modules before calling — ``lumen_main.py``
    imports them at lines 67-110.

    Schema notes:

    - ``eval_datasets`` is the parent table; ``eval_dataset_items`` is
      the child (one dataset → N items). FK CASCADE so deleting a
      dataset sweeps its items, and deleting a KB sweeps its datasets
      (golden queries become meaningless without the underlying KB).
    - ``expected_doc_ids`` (JSON list of int) lets the user express
      partial relevance: "doc 42 must be in top-3, doc 17 must be in
      top-10". The runner materialises this into a binary relevance
      set for Hit@K / MRR / NDCG.
    - ``answer_keywords`` is for the cheap ``keyword_hit_rate`` answer
      metric; LLM judge (faithfulness / answer_relevancy) kicks in only
      when ``expected_answer`` is set.
    - The composite indexes ``ix_eval_datasets_kb_active`` and
      ``ix_eval_dataset_items_ds_category`` are declared on the model
      ``__table_args__`` and created automatically by create_all —
      they back the list-by-KB and slice-by-category dashboard queries.

    Spec: docs-internal/superpowers/specs/m37-rag-evaluation.md §4.1
    """
    from lumen_models.eval_dataset import EvalDataset, EvalDatasetItem  # noqa
    Base.metadata.create_all(bind=engine)


def ensure_eval_runs_table() -> None:
    """M37.2: create the eval_runs + eval_run_results tables for the
    RAG evaluation runner.

    Mirrors the M22/M35/M36.2.1/M37.1 ensure_* pattern — Base.metadata.create_all
    is idempotent. Same FK resolution caveat as ``ensure_eval_datasets_table``:
    we call ``create_all(bind=engine)`` (no ``tables=[...]``) so all referenced
    tables (eval_datasets, users, eval_dataset_items) get included in the FK
    resolver's view, regardless of whether they're explicitly listed.

    Schema notes (per spec §4.2):

    - ``eval_runs`` holds one row per evaluation run; ``eval_run_results``
      holds one row per item that the runner touches (including failed
      ones — we keep the row + ``error_message`` so the dashboard can
      surface partial completion).
    - FK ``run_id → eval_runs.id ON DELETE CASCADE`` so deleting a run
      sweeps its results; ``item_id → eval_dataset_items.id ON DELETE
      CASCADE`` so deleting an item (rare; usually via dataset CASCADE)
      doesn't leave orphan result rows pointing at dead item ids.
    - ``created_by → users.id ON DELETE SET NULL`` — we keep the run even
      if its creator is removed (audit / dashboard view "who ran what"
      tolerates the NULL).
    - ``status`` is ``String(20)`` not MySQL ENUM (project-wide
      convention since video/text2sql/wx_publisher) — adding a new state
      is a no-ALTER change, only the docstring on the ORM lists the
      valid values.
    - ``config_json`` / ``metrics_json`` / ``llm_judge_calls`` are
      ``Column(JSON)``; the API layer validates the shape via Pydantic
      schemas (EvalRunConfig / RetrievalMetrics / AnswerMetrics).
    - ``trace_id`` (VARCHAR(36)) joins to ``llm_call_logs.trace_id`` /
      ``embedding_call_logs.trace_id`` so the M37.3 dashboard can jump
      from a run row to its full LLM/embedding trace.

    Spec: docs-internal/superpowers/specs/m37-rag-evaluation.md §4.2
    Plan: docs-internal/superpowers/plans/m37-plan.md CP3 T8
    """
    # 预加载所有被 FK 引用的父表 —— EvalRun.dataset_id → eval_datasets,
    # EvalRun.created_by → users, EvalRunResult.run_id → eval_runs,
    # EvalRunResult.item_id → eval_dataset_items。裸 import EvalRun /
    # EvalRunResult 时 Base.metadata 看不到父表, SQLAlchemy FK sort 阶段
    # 会 NoReferencedTableError。
    # 同 ensure_eval_datasets_table 的套路 (line 1826-1839)。
    from lumen_models.user import User  # noqa: F401
    from lumen_models.tenant import Tenant  # noqa: F401
    from lumen_models.knowledge import KnowledgeBase  # noqa: F401
    from lumen_models.eval_dataset import EvalDataset, EvalDatasetItem  # noqa: F401
    from lumen_models.eval_run import EvalRun, EvalRunResult  # noqa: F401
    Base.metadata.create_all(bind=engine)


def ensure_agent_memory_blocks_table() -> None:
    """P2-1: create the ``agent_memory_blocks`` table (tiered agent memory).

    镜像 ``ensure_eval_datasets_table`` 的套路 —— 裸
    ``Base.metadata.create_all(bind=engine)``(不传 ``tables=[...]``),
    这样 FK 解析器能看到所有被引用的父表。``create_all`` 本身幂等:
    已存在的表不会重复建,重跑是 no-op。

    Schema notes(per ``lumen_models/memory_block.py``):

    - ``scope`` + ``scope_key`` 定位记忆的作用域(agent / user /
      task_class / session)。**跨 scope 检索是合规事故**,所以检索
      必须同时给这两个条件。
    - ``block_type`` 三层:``core``(永远可见)/ ``recall``(会话历史派生,
      可检索)/ ``archival``(任意事实,可检索)。
    - ``slot_key`` 用 MySQL "多个 NULL 互不相同" 的特性做条件唯一:
      core 行 ``slot_key = label`` → 同一 (tenant, scope, scope_key,
      label, version) 唯一;recall / archival 行 ``slot_key IS NULL``
      → 可以自由追加。配合 ``superseded_by`` 形成版本链。
    - ``invalidated_at`` / ``invalidated_reason``:矛盾时 invalidate 不
      delete,行留着可审计。
    - ``session_id`` / ``turn_id``:lesson 07 的引用契约 —— archival 记录
      必须带来源引用。

    回归测试:``backend/tests/unit/test_database_migrations.py`` 里跑两遍,
    第二遍不许抛。
    """
    from lumen_models.tenant import Tenant  # noqa: F401
    from lumen_models.memory_block import AgentMemoryBlock  # noqa: F401
    Base.metadata.create_all(bind=engine)


def ensure_agent_reflections_tables() -> None:
    """P2-3: create the ``agent_reflections`` + ``agent_reflection_counters`` tables.

    情节记忆(Reflexion 的 episodic memory)—— 一次任务失败后总结出的教训,
    按**试次计数**过期(课程 lesson 03 hard reject:不能按墙钟过期,那样
    没法离线重放)。

    Schema notes(per ``lumen_models/reflection.py``):

    - ``agent_reflections`` —— 一行一条教训。``scope`` + ``scope_key``
      定位作用域(task_class / user;agent 作用域不允许自动写入);
      ``trial_seq`` 是写下这条教训时的作用域内试次序号,``ttl_trials``
      是它还能活多少次试次。
    - ``agent_reflection_counters`` —— 作用域内的试次计数器,每跑完一次
      任务 +1。TTL 的"当前试次"从这里读。

    同样是裸 ``Base.metadata.create_all(bind=engine)``(不传 ``tables=``),
    让 FK 解析器能看到父表;``create_all`` 自带 ``CREATE TABLE IF NOT
    EXISTS``,重跑是 no-op。

    回归测试:``backend/tests/unit/test_database_migrations.py`` 里跑两遍,
    第二遍不许抛。
    """
    from lumen_models.tenant import Tenant  # noqa: F401
    from lumen_models.reflection import (  # noqa: F401
        AgentReflection,
        AgentReflectionCounter,
    )
    Base.metadata.create_all(bind=engine)


def ensure_skill_versions_table() -> None:
    """P2-4: create the ``skill_versions`` table (skill version history).

    技能版本化(课程 phase 14 lesson 10 —— Voyager):一行一个版本的
    **内容快照**(append-only)。每次内容变更写一行,并把
    ``skills.version`` 推进到新版本号。

    唯一索引 ``uq_skill_versions_skill_version`` 是地基:同一个技能的
    同一个版本只能有一条 —— 否则"幂等补基线快照"会写出重复行,回滚时
    不知道该取哪条。

    FK 指向 ``skills.id``,所以用裸
    ``Base.metadata.create_all(bind=engine)``(不传 ``tables=[...]``),
    让 FK 解析器能看到父表;``create_all`` 自带 ``CREATE TABLE IF NOT
    EXISTS``,重跑是 no-op。

    回归测试:``backend/tests/unit/test_database_migrations.py`` 里跑两遍,
    第二遍不许抛。
    """
    from lumen_models.tenant import Tenant  # noqa: F401
    from lumen_models.skill import Skill  # noqa: F401
    from lumen_models.skill_version import SkillVersion  # noqa: F401
    Base.metadata.create_all(bind=engine)


def ensure_skill_dependencies_table() -> None:
    """P2-4: create the ``skill_dependencies`` table (skill dependency edges).

    依赖边 + 版本钉住。唯一索引 ``uq_skill_dependency_edge`` 保证同一对
    (父, 子) 只有一条边(重复声明 = 改钉子,不是加第二条边)。

    同样是裸 ``Base.metadata.create_all(bind=engine)``,让 FK 解析器能
    看到 ``skills`` 父表;``create_all`` 自带 ``CREATE TABLE IF NOT
    EXISTS``,重跑是 no-op。

    回归测试:``backend/tests/unit/test_database_migrations.py`` 里跑两遍,
    第二遍不许抛。
    """
    from lumen_models.tenant import Tenant  # noqa: F401
    from lumen_models.skill import Skill  # noqa: F401
    from lumen_models.skill_dependency import SkillDependency  # noqa: F401
    Base.metadata.create_all(bind=engine)


def ensure_multimodal_embedding_configs_table() -> None:
    """M38.4: create ``multimodal_embedding_configs`` table if missing.

    镜像 ``ensure_workspaces_table`` 的 ``tables=[...]`` 模式 —— 本表
    不引用其他新建表的 FK(``tenant_id`` 没声明为 FK,只是普通 nullable
    Integer 列,跟 ``ModelConfig.tenant_id`` 一样),所以 ``create_all``
    不会撞到 ``NoReferencedTableError``。``Base.metadata.create_all``
    已经会发出 ``__table_args__`` 里的 UNIQUE 索引
    (``uq_mec_tenant_name``) 和组合索引 (``ix_mec_provider_enabled``),
    所以这里不再额外手工加。

    Spec: docs-internal/superpowers/specs/2026-08-26-kb-multimodal-parsing.md § 3.4
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        from lumen_models.multimodal_embedding_config import MultimodalEmbeddingConfig  # noqa: F401
        _create_table(MultimodalEmbeddingConfig)
    except Exception:
        logger.exception(
            "ensure_multimodal_embedding_configs_table failed; will retry on next startup"
        )


def ensure_image_assets_table() -> None:
    """M38.4: create ``image_assets`` table if missing.

    与 ``multimodal_embedding_configs`` 不同:本表带两条 FK
    (``document_id`` CASCADE, ``chunk_id`` SET NULL),所以 FK sort 阶段
    需要父表已在 Base.metadata。``lumen_main.py` 在调用 ensure 之前
    已经 ``from lumen_models.knowledge import Document, DocumentChunk``
    注册好了父表,所以 ``tables=[ImageAsset.__table__]`` 能解析 FK。
    ``Base.metadata.create_all`` 自动发出 ``__table_args__`` 里的
    复合索引 ``idx_image_assets_doc_created``。

    Spec: docs-internal/superpowers/specs/2026-08-26-kb-multimodal-parsing.md § 3.3
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        from lumen_models.knowledge import Document, DocumentChunk  # noqa: F401
        from lumen_models.image_asset import ImageAsset  # noqa: F401
        _create_table(ImageAsset)
    except Exception:
        logger.exception(
            "ensure_image_assets_table failed; will retry on next startup"
        )


def ensure_documents_multimodal_columns() -> None:
    """M38.4: add ``doc_type`` / ``sheet_count`` / ``page_count`` to
    ``documents`` if missing.

    - ``doc_type``: 主类别 ``document / image / audio / video``(spec
      §3.5)。``document`` 是 legacy 默认(每个旧 row ALTER 后自动拿到),
      所以"零 backfill cost":旧文档 UI 上仍显示"文档"
    - ``sheet_count``: Excel sheet 数,NULL = 非 Excel doc
    - ``page_count``: PPT/PDF 页数,NULL = 非 paged doc

    Idempotent:每列 ``_column_exists`` 守卫。安全在每个 uvicorn 启动
    重跑。

    Spec: docs-internal/superpowers/specs/2026-08-26-kb-multimodal-parsing.md § 3.5
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("documents", "doc_type"):
                conn.execute(text(
                    "ALTER TABLE documents "
                    "ADD COLUMN doc_type VARCHAR(20) NOT NULL "
                    "DEFAULT 'document' "
                    "COMMENT 'M38.4: document / image / audio / video'"
                ))
            if not _column_exists("documents", "sheet_count"):
                conn.execute(text(
                    "ALTER TABLE documents "
                    "ADD COLUMN sheet_count INT NULL "
                    "COMMENT 'M38.4: Excel sheet count; NULL for non-Excel'"
                ))
            if not _column_exists("documents", "page_count"):
                conn.execute(text(
                    "ALTER TABLE documents "
                    "ADD COLUMN page_count INT NULL "
                    "COMMENT 'M38.4: PPT/PDF page count; NULL for unpaged'"
                ))
    except Exception:
        logger.exception(
            "ensure_documents_multimodal_columns failed; will retry on next startup"
        )


def ensure_document_chunks_multimodal_columns() -> None:
    """M38.4: add ``modality`` / ``sheet_name`` / ``page_number`` /
    ``image_caption`` to ``document_chunks`` if missing.

    - ``modality``: text / image / audio / video(spec §3.6)。``text``
      是 legacy 默认,所以旧 row ALTER 后自动得到,零 backfill
    - ``sheet_name``: Excel chunk 关联的 sheet,NULL = 非 Excel
    - ``page_number``: PPT/PDF chunk 关联的页码,NULL = 非 paged
    - ``image_caption``: multimodal embedder 输入文本(``modality='image'``
      时非空,``modality='text'`` 时 NULL)

    ``modality`` / ``sheet_name`` / ``page_number`` 的单列索引在每个
    ``Column(index=True)`` 上声明 → ``Base.metadata.create_all``
    自动发出。复合索引 ``idx_doc_chunks_doc_sheet`` / ``idx_doc_chunks_doc_page``
    在 ``DocumentChunk.__table_args__`` 声明 → 同上自动发。这里不重
    复发。

    Spec: docs-internal/superpowers/specs/2026-08-26-kb-multimodal-parsing.md § 3.6
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("document_chunks", "modality"):
                conn.execute(text(
                    "ALTER TABLE document_chunks "
                    "ADD COLUMN modality VARCHAR(20) NOT NULL "
                    "DEFAULT 'text' "
                    "COMMENT 'M38.4: text / image / audio / video'"
                ))
            if not _column_exists("document_chunks", "sheet_name"):
                conn.execute(text(
                    "ALTER TABLE document_chunks "
                    "ADD COLUMN sheet_name VARCHAR(100) NULL "
                    "COMMENT 'M38.4: Excel sheet name; NULL for non-Excel'"
                ))
            if not _column_exists("document_chunks", "page_number"):
                conn.execute(text(
                    "ALTER TABLE document_chunks "
                    "ADD COLUMN page_number INT NULL "
                    "COMMENT 'M38.4: PPT/PDF page number; NULL for unpaged'"
                ))
            if not _column_exists("document_chunks", "image_caption"):
                conn.execute(text(
                    "ALTER TABLE document_chunks "
                    "ADD COLUMN image_caption TEXT NULL "
                    "COMMENT 'M38.4: caption used as multimodal embedder input'"
                ))
    except Exception:
        logger.exception(
            "ensure_document_chunks_multimodal_columns failed; will retry on next startup"
        )


def ensure_knowledge_bases_multimodal_columns() -> None:
    """M38.4: add ``multimodal_enabled`` / ``multimodal_config_id`` to
    ``knowledge_bases`` if missing.

    - ``multimodal_enabled``: 0 = text-only(走原 nomic-embed-text),
      1 = multimodal(走 ``multimodal_config_id`` 引用的 embedder)
    - ``multimodal_config_id``: FK to ``multimodal_embedding_configs.id``
      ON DELETE SET NULL —— 删 config 时清掉 FK 而不是 cascade KB
      (spec §3.5 引用保护)

    Idempotent. 安全在每个 uvicorn 启动重跑。

    Spec: docs-internal/superpowers/specs/2026-08-26-kb-multimodal-parsing.md § 3.5
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("knowledge_bases", "multimodal_enabled"):
                conn.execute(text(
                    "ALTER TABLE knowledge_bases "
                    "ADD COLUMN multimodal_enabled INT NOT NULL "
                    "DEFAULT 0 "
                    "COMMENT 'M38.4: 0 = text-only; 1 = multimodal'"
                ))
            if not _column_exists("knowledge_bases", "multimodal_config_id"):
                conn.execute(text(
                    "ALTER TABLE knowledge_bases "
                    "ADD COLUMN multimodal_config_id INT NULL "
                    "COMMENT 'M38.4: multimodal embedding config id; NULL until selected'"
                ))
            if not _index_exists("knowledge_bases", "idx_kb_multimodal_config"):
                conn.execute(text(
                    "CREATE INDEX idx_kb_multimodal_config "
                    "ON knowledge_bases (multimodal_config_id)"
                ))
            # FK constraint;information_schema 查询防 1052 Duplicate
            fk_exists = conn.execute(text(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'knowledge_bases' "
                "AND CONSTRAINT_NAME = 'fk_kb_multimodal_config'"
            )).scalar()
            if not fk_exists:
                conn.execute(text(
                    "ALTER TABLE knowledge_bases "
                    "ADD CONSTRAINT fk_kb_multimodal_config "
                    "FOREIGN KEY (multimodal_config_id) "
                    "REFERENCES multimodal_embedding_configs(id) "
                    "ON DELETE SET NULL"
                ))
    except Exception:
        logger.exception(
            "ensure_knowledge_bases_multimodal_columns failed; will retry on next startup"
        )


def ensure_failed_tasks_table() -> None:
    """Phase 1 Group A 1.5 (2026-09-03): create ``failed_tasks`` table if missing。

    镜像 ``ensure_workspaces_table`` 的 ``tables=[...]`` 模式 —— 本表
    FK 引用的父表(``tenants`` / ``users``)已经在 Phase 0 ship 之前
    早就存在,所以 ``create_all(tables=[FailedTask.__table__])`` 不会撞
    ``NoReferencedTableError``。Model ``__table_args__`` 已声明 UNIQUE +
    composite index,``create_all`` 自动建。

    失败 fallback:try/except 包死 + ``logger.exception``,uvicorn 启动
    不阻塞(同 M38.4 模式)。下一次 uvicorn boot 重试。
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        from lumen_models.failed_task import FailedTask  # noqa: F401
        _create_table(FailedTask)
    except Exception:
        logger.exception(
            "ensure_failed_tasks_table failed; will retry on next startup"
        )


# ---------------------------------------------------------------------------
# Phase 1 Group A 3.4 (2026-09-04): UNIQUE × soft-delete 冲突修复。
#
# 思路(详见 docs-internal/roadmap/2026-09-04-phase-1-3-4-unique-softdelete-fix.md):
# MySQL 5.7+/8.0 不支持 partial unique index,走 "GENERATED ALWAYS AS
# ... VIRTUAL + UNIQUE on the generated column" trick —— 软删行(``is_active=0`` /
# ``enabled=0``)的 dedup 字段自动为 NULL,MySQL UNIQUE 对多个 NULL 不视为冲突,
# 实现"软删后名字立即可复用"。
#
# 9 张表 10 个 UNIQUE 都按相同模式:加 dedup 列 + 删旧 UNIQUE + 加新 UNIQUE on
# dedup。每个 ensure_* 独立幂等,失败 fallback ``logger.exception`` 不阻塞
# uvicorn 启动(同 M38.4 模式)。
# ---------------------------------------------------------------------------


def _ensure_dedup_unique_index(
    *,
    table: str,
    dedup_column: str,
    dedup_column_ddl: str,
    index_name: str,
    index_columns: list[str],
    label: str,
    lookup_index_name: Optional[str] = None,
    lookup_columns: Optional[list[str]] = None,
) -> None:
    """把某张表的 UNIQUE 约束从基列迁到 dedup 列(软删后可复用)。

    幂等判据是"UNIQUE 索引是否已按预期建在 dedup 列上",**不是**
    "dedup 列是否存在" —— ORM 里也声明了 ``Computed`` dedup 列,
    ``create_tables()`` 建表时就把列建出来了,只看列会永远短路 return,
    UNIQUE 索引一次都建不上(见 ``_unique_index_matches`` 的说明)。

    ``lookup_index_name`` / ``lookup_columns``:基列上的**普通**查询索引。
    原设计是"删基列 UNIQUE,加 dedup UNIQUE" —— 但基列 UNIQUE 同时也是
    查询索引,删掉之后 ``WHERE username = ?``(登录)、``WHERE app_key = ?``
    (外部鉴权)这些热路径会退化成全表扫。UNIQUE 索引建在 dedup 列上,
    MySQL 无法用它服务基列的等值查询,所以必须另建一个普通索引。
    列集合沿用原 UNIQUE 的列(迁移前就是那些列在服务查询)。

    DROP + ADD 合成一条 ALTER:MySQL 的 DDL 不是事务性的,拆成两条会在
    "旧索引已删、新索引还没建"的窗口里留下无约束的表;合成一条由
    MySQL 自己做表重建,不存在中间态。
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        unique_ok = _unique_index_matches(table, index_name, index_columns)
        lookup_ok = True
        if lookup_index_name and lookup_columns:
            lookup_ok = _index_matches(
                table, lookup_index_name, lookup_columns, unique=False
            )
        if unique_ok and lookup_ok:
            return
        # 三个判据都在事务外查,避免 engine.begin() 里再开一条连接。
        dedup_exists = _column_exists(table, dedup_column)
        index_exists = _index_exists(table, index_name)
        cols = ", ".join(index_columns)
        with engine.begin() as conn:
            if not dedup_exists:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {dedup_column_ddl}"))
            # 索引相关的动作合成一条 ALTER,避免中间态。
            actions: list[str] = []
            if index_exists and not unique_ok:
                actions.append(f"DROP INDEX {index_name}")
                actions.append(f"ADD UNIQUE KEY {index_name} ({cols})")
            elif not index_exists:
                actions.append(f"ADD UNIQUE KEY {index_name} ({cols})")
            if lookup_index_name and lookup_columns and not lookup_ok:
                lookup_cols = ", ".join(lookup_columns)
                actions.append(f"ADD INDEX {lookup_index_name} ({lookup_cols})")
            if actions:
                conn.execute(text(f"ALTER TABLE {table} " + ", ".join(actions)))
        logger.info(
            "dedup unique index %s on %s(%s) is ready", index_name, table, cols
        )
    except Exception:
        logger.exception("%s failed; will retry on next startup", label)


def ensure_users_unique_dedup() -> None:
    """``users.email`` + ``users.username`` 跟 ``is_active`` 的冲突修复。

    - 加 ``users_dedup_email`` + ``users_dedup_username`` VIRTUAL GENERATED 列
      (active 行 = 原值,软删行 = NULL)
    - 重建 ``ix_users_email`` + ``ix_users_username`` UNIQUE on dedup 列

    软删行 dedup=NULL,MySQL 的 UNIQUE 对多个 NULL 不视为冲突 —— 实现
    "软删后 email / username 可复用"。
    """
    _ensure_dedup_unique_index(
        table="users",
        dedup_column="users_dedup_email",
        dedup_column_ddl=(
            "users_dedup_email VARCHAR(255) "
            "GENERATED ALWAYS AS ("
            "CASE WHEN is_active = 1 THEN email ELSE NULL END"
            ") VIRTUAL"
        ),
        index_name="ix_users_email",
        index_columns=["users_dedup_email"],
        lookup_index_name="ix_users_email_lookup",
        lookup_columns=["email"],
        label="ensure_users_unique_dedup",
    )
    _ensure_dedup_unique_index(
        table="users",
        dedup_column="users_dedup_username",
        dedup_column_ddl=(
            "users_dedup_username VARCHAR(50) "
            "GENERATED ALWAYS AS ("
            "CASE WHEN is_active = 1 THEN username ELSE NULL END"
            ") VIRTUAL"
        ),
        index_name="ix_users_username",
        index_columns=["users_dedup_username"],
        lookup_index_name="ix_users_username_lookup",
        lookup_columns=["username"],
        label="ensure_users_unique_dedup",
    )


def ensure_model_configs_unique_dedup() -> None:
    """``model_configs(tenant_id, model_type, model_name)`` 跟 ``is_active`` 的冲突修复。

    composite UNIQUE 用 ``CONCAT_WS('|', model_type, model_name)`` 合成一个
    dedup 列(VARCHAR(300) 留余量);新 UNIQUE 仍以 ``tenant_id`` 为首列 +
    dedup 列。dev DB 全 active 时迁移语义不变;软删行(``is_active=0``)
    dedup=NULL,释放槽位。
    """
    _ensure_dedup_unique_index(
        table="model_configs",
        dedup_column="model_configs_dedup_key",
        dedup_column_ddl=(
            "model_configs_dedup_key VARCHAR(300) "
            "GENERATED ALWAYS AS ("
            "CASE WHEN is_active = 1 "
            "THEN CONCAT_WS('|', model_type, model_name) "
            "ELSE NULL END"
            ") VIRTUAL"
        ),
        index_name="uq_model_configs_tenant_type_name",
        index_columns=["tenant_id", "model_configs_dedup_key"],
        lookup_index_name="ix_model_configs_type_name_lookup",
        lookup_columns=["tenant_id", "model_type", "model_name"],
        label="ensure_model_configs_unique_dedup",
    )


def ensure_mec_unique_dedup() -> None:
    """``multimodal_embedding_configs(tenant_id, name)`` 跟 ``enabled`` 的冲突修复。

    本表用 ``enabled`` 而不是 ``is_active`` —— M38.4 step 2 设计如此,不要
    copy-paste 别的表。
    """
    _ensure_dedup_unique_index(
        table="multimodal_embedding_configs",
        dedup_column="mec_dedup_name",
        dedup_column_ddl=(
            "mec_dedup_name VARCHAR(255) "
            "GENERATED ALWAYS AS ("
            "CASE WHEN enabled = 1 THEN name ELSE NULL END"
            ") VIRTUAL"
        ),
        index_name="uq_mec_tenant_name",
        index_columns=["tenant_id", "mec_dedup_name"],
        lookup_index_name="ix_mec_name_lookup",
        lookup_columns=["tenant_id", "name"],
        label="ensure_mec_unique_dedup",
    )


def ensure_external_apps_unique_dedup() -> None:
    """``external_apps(app_key)`` 跟 ``is_active`` 的冲突修复。"""
    _ensure_dedup_unique_index(
        table="external_apps",
        dedup_column="external_apps_dedup_key",
        dedup_column_ddl=(
            "external_apps_dedup_key VARCHAR(64) "
            "GENERATED ALWAYS AS ("
            "CASE WHEN is_active = 1 THEN app_key ELSE NULL END"
            ") VIRTUAL"
        ),
        index_name="app_key",
        index_columns=["external_apps_dedup_key"],
        lookup_index_name="ix_external_apps_app_key_lookup",
        lookup_columns=["app_key"],
        label="ensure_external_apps_unique_dedup",
    )


def ensure_wx_accounts_unique_dedup() -> None:
    """``wx_accounts(tenant_id, app_id)`` 跟 ``is_active`` 的冲突修复。"""
    _ensure_dedup_unique_index(
        table="wx_accounts",
        dedup_column="wx_accounts_dedup_key",
        dedup_column_ddl=(
            "wx_accounts_dedup_key VARCHAR(50) "
            "GENERATED ALWAYS AS ("
            "CASE WHEN is_active = 1 THEN app_id ELSE NULL END"
            ") VIRTUAL"
        ),
        index_name="uk_wx_accounts_tenant_appid",
        index_columns=["tenant_id", "wx_accounts_dedup_key"],
        lookup_index_name="ix_wx_accounts_app_id_lookup",
        lookup_columns=["tenant_id", "app_id"],
        label="ensure_wx_accounts_unique_dedup",
    )


def ensure_skills_unique_dedup() -> None:
    """``skills(name)`` 跟 ``is_active`` 的冲突修复。"""
    _ensure_dedup_unique_index(
        table="skills",
        dedup_column="skills_dedup_key",
        dedup_column_ddl=(
            "skills_dedup_key VARCHAR(100) "
            "GENERATED ALWAYS AS ("
            "CASE WHEN is_active = 1 THEN name ELSE NULL END"
            ") VIRTUAL"
        ),
        index_name="name",
        index_columns=["skills_dedup_key"],
        lookup_index_name="ix_skills_name_lookup",
        lookup_columns=["name"],
        label="ensure_skills_unique_dedup",
    )


def ensure_customer_field_definitions_unique_dedup() -> None:
    """``customer_field_definitions(tenant_id, field_key)`` 跟 ``is_active`` 的冲突修复。"""
    _ensure_dedup_unique_index(
        table="customer_field_definitions",
        dedup_column="cfd_dedup_key",
        dedup_column_ddl=(
            "cfd_dedup_key VARCHAR(50) "
            "GENERATED ALWAYS AS ("
            "CASE WHEN is_active = 1 THEN field_key ELSE NULL END"
            ") VIRTUAL"
        ),
        index_name="uk_customer_fields_tenant_key",
        index_columns=["tenant_id", "cfd_dedup_key"],
        lookup_index_name="ix_customer_fields_field_key_lookup",
        lookup_columns=["tenant_id", "field_key"],
        label="ensure_customer_field_definitions_unique_dedup",
    )


# ---------------------------------------------------------------------------
# M39 T1.7 (2026-09-29):agent_team_runs 表 + Conversation.last_run_id /
# Message.run_id FK 列。Plan-spec 原本走 Alembic autogen,但项目无 alembic
# (alembic.ini / alembic/ 都不存在,见 grep 2026-09-29),沿用项目惯例走
# ensure_* 体系。dev DB schema 已在 T1.6 期间手工 pymysql 建好,本组
# helper 把建表 DDL 收到 ensure_*,DB 重建可重现。
#
# FK 解析依赖关系(T1.6 implementer 在 chat.py:9 留的 workaround 注释):
#   Conversation.last_run_id / Message.run_id 都通过字符串
#   ``"agent_team_runs.id"`` 反指回 AgentRun。SQLAlchemy FK 字符串解析
#   是 lazy 的,只在 query compile 时才要求 Base.metadata 里有 AgentRun
#   Table —— 所以本组的 import 时机很关键:lumen_main.py 必须先 import
#   AgentRun model(已挪到 lumen_main.py:135),然后 chat.py 在 line 136
#   import Conversation/Message 时才能正确 join Base.metadata。
#
# 失败 fallback:跟 M38.4 / Phase 1 一致,try/except + logger.exception
# 包死,uvicorn startup 不阻塞(确保表不存在时还能 boot,只是 query 时报
# ProgrammingError),下次 boot 重试。
# ---------------------------------------------------------------------------


def ensure_agent_team_runs_table() -> None:
    """M39 T1.7: ensure ``agent_team_runs`` table exists (AgentRun ORM, T1.5).

    镜像 M37.2 ``ensure_eval_runs_table`` 模式 —— 预加载所有被 FK 引用的
    父表 model,然后 ``Base.metadata.create_all(bind=engine)`` 一次性建表
    + composite index(``idx_run_thread`` + ``idx_run_team_status``)。
    ``create_all`` 内部走 SQLAlchemy 自带 ``CREATE TABLE IF NOT EXISTS``,
    幂等,二次启动是 no-op。

    FK 拓扑(AgentRun model 字段 43-46):
      - team_id         → agent_teams.id
      - conversation_id → conversations.id
      - user_id        → users.id
      - tenant_id      → tenants.id

    Chat 模型(Conversation.last_run_id / Message.run_id)反向 FK →
    agent_team_runs.id,所以 lumen_main.py 在 lifespan startup 调用本
    helper 之前必须先把 AgentRun model import 到 Base.metadata(已挪到
    lumen_main.py:135)。同 M37.2 套路:不传 ``tables=`` 参数,让
    SQLAlchemy FK sort 阶段能看完整 metadata 图。

    不加 DB-level FK constraint:Project 惯例(参 ensure_conversations_external_fks
    注释 + MEMORY.md 2026-08-26 cp7 ship 记录)。ORM-level FK 字符串够用,
    引用完整性由 service 层把关。

    Spec: docs-internal/superpowers/specs/2026-09-29-multi-agent-team-upgrade-design.md §4.3
    Plan: docs-internal/superpowers/plans/2026-09-29-multi-agent-team-upgrade.md T1.7
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        from lumen_models.user import User  # noqa: F401
        from lumen_models.tenant import Tenant  # noqa: F401
        from lumen_models.agent_team import AgentTeam  # noqa: F401
        from lumen_models.chat import Conversation  # noqa: F401
        from lumen_models.agent_team_run import AgentRun  # noqa: F401
        Base.metadata.create_all(bind=engine)
    except Exception:
        logger.exception(
            "ensure_agent_team_runs_table failed; will retry on next startup"
        )


def ensure_conversations_last_run_id() -> None:
    """M39 T1.7: ensure ``conversations.last_run_id`` FK column exists.

    由 Conversation ORM 字段 32 声明为
    ``Column(Integer, ForeignKey("agent_team_runs.id"), nullable=True)``。
    本 helper 确保 dev/prod DB 都有这一列,DB 重建时不用手动补。dev DB
    已在 T1.6 期间手工建好,本 helper 主要是建表 DDL 的 ensure_* 体系
    收口。

    不加 DB-level FK constraint:同 ``ensure_agent_team_runs_table`` 注释。
    ORM-level FK 字符串 + service 层校验已足够,FK 拓扑(指向刚建的
    agent_team_runs)又涉顺序,加 DB-level constraint 会让本 helper 跟
    ``ensure_agent_team_runs_table`` 强耦合。

    Idempotent:_column_exists 守门。安全在每个 uvicorn boot 重跑。

    Spec: docs-internal/superpowers/specs/2026-09-29-multi-agent-team-upgrade-design.md §4.3
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("conversations", "last_run_id"):
                conn.execute(text(
                    "ALTER TABLE conversations "
                    "ADD COLUMN last_run_id INT NULL "
                    "COMMENT 'M39 T1.7: latest agent_team_runs.id for this "
                    "conversation; NULL = single-Agent legacy'"
                ))
    except Exception:
        logger.exception(
            "ensure_conversations_last_run_id failed; will retry on next startup"
        )


def ensure_messages_run_id() -> None:
    """M39 T1.7: ensure ``messages.run_id`` FK column + index exist.

    由 Message ORM 字段 44 声明为
    ``Column(Integer, ForeignKey("agent_team_runs.id"), nullable=True, index=True)``。
    本 helper 确保 dev/prod DB 有这一列 + 对应 index(用于 time-travel 拉
    某次 run 的全部 messages)。dev DB 已在 T1.6 期间手工建好,index 名
    是 SQLAlchemy 默认 ``ix_messages_run_id``(单列 index)。

    ``Message.run_id`` 跟 ``Conversation.last_run_id`` 是 M39 引入的
    一对双 FK:``run_id`` 精确到"这条 message 来自哪次 run",``last_run_id``
    只是 conv 视角的"最近一次 run"。Dashboard 端按 run_id 拉 messages
    列表(``WHERE run_id = :id ORDER BY created_at``)需要这个 index
    避免全表 scan。

    Idempotent:_column_exists + _index_exists 守门。安全在每个 uvicorn
    boot 重跑。

    Spec: docs-internal/superpowers/specs/2026-09-29-multi-agent-team-upgrade-design.md §4.3
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _column_exists("messages", "run_id"):
                conn.execute(text(
                    "ALTER TABLE messages "
                    "ADD COLUMN run_id INT NULL "
                    "COMMENT 'M39 T1.7: agent_team_runs.id that produced "
                    "this message; NULL = single-Agent legacy'"
                ))
            if not _index_exists("messages", "ix_messages_run_id"):
                conn.execute(text(
                    "CREATE INDEX ix_messages_run_id "
                    "ON messages (run_id)"
                ))
    except Exception:
        logger.exception(
            "ensure_messages_run_id failed; will retry on next startup"
        )


def ensure_agent_team_runs_archived_at() -> None:
    """P2-6: add ``archived_at DATETIME NULL`` to ``agent_team_runs``.

    D2 决策(2026-12-12)定了"agent run/step 保留完整 30 天 + 超期归档",
    P0-2 落地时给 ``agent_runs`` / ``agent_steps`` 加了 ``archived_at``,
    但 P2-5 新增的团队 run 表(``agent_team_runs``)漏了 —— retention
    的软删逻辑依赖这一列,没有它这张表既不会被归档也不会被硬删,只增不减。

    加索引 ``idx_atr_archived (archived_at, created_at)``:retention cron
    的软删扫描是 ``WHERE created_at < :cutoff AND archived_at IS NULL``,
    没有索引就是全表 scan(跟 ``ensure_soft_delete_columns`` 给
    llm_call_logs 加 ``idx_lcl_archived`` 同一个理由)。列序按
    "等值列在前、范围列在后" 排 —— archived_at 是等值条件
    (``IS NULL``),created_at 才是范围条件。

    Idempotent:_column_exists + _index_exists 守门,每次 uvicorn boot 重跑
    是 no-op。回归测试见 ``tests/unit/test_database_migrations.py``。
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _table_exists("agent_team_runs"):
                # 表都不存在时不能 ALTER —— 留给 ensure_agent_team_runs_table
                # 建表(它的 create_all 会带上 ORM 声明的 archived_at 列)。
                logger.info(
                    "ensure_agent_team_runs_archived_at skipped: table missing"
                )
                return
            if not _column_exists("agent_team_runs", "archived_at"):
                conn.execute(text(
                    "ALTER TABLE agent_team_runs "
                    "ADD COLUMN archived_at DATETIME NULL "
                    "COMMENT 'P2-6: retention soft-delete marker; "
                    "NULL = active, set when run is archived past retention window'"
                ))
            if not _index_exists("agent_team_runs", "idx_atr_archived"):
                conn.execute(text(
                    "CREATE INDEX idx_atr_archived "
                    "ON agent_team_runs (archived_at, created_at)"
                ))
    except Exception:
        logger.exception(
            "ensure_agent_team_runs_archived_at failed; "
            "will retry on next startup"
        )


def ensure_agent_team_runs_list_index() -> None:
    """P2-5 复核(中-3): 给 ``agent_team_runs`` 补 run 列表页的查询索引。

    run 列表页的主查询形状是::

        WHERE team_id = ? AND tenant_id = ? AND archived_at IS NULL
        ORDER BY created_at DESC
        LIMIT ? OFFSET ?

    旧有的两个索引都盖不住这个形状:

      - ``idx_run_team_status(team_id, status, created_at)`` —— ``status``
        夹在中间且默认查询**不带** status 条件 → 只能用到 team_id 前缀,
        created_at 排不了序 → filesort + 全量排序;
      - ``idx_atr_archived(archived_at, created_at)`` —— 不含 team/tenant
        → 多租户下退化成全表扫。

    新索引 ``idx_run_team_tenant_arch_created`` 把三个等值列
    (team_id / tenant_id / archived_at) 放前面、排序列(created_at)放最后,
    等值列在前、范围/排序列在后 —— 索引能同时吃掉 WHERE 和 ORDER BY。

    Idempotent:_index_exists 守门,每次 uvicorn boot 重跑是 no-op。
    回归测试见 ``tests/unit/test_database_migrations.py``。
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _table_exists("agent_team_runs"):
                # 表都不存在时不能 CREATE INDEX —— 留给
                # ensure_agent_team_runs_table 建表(它的 create_all
                # 会带上 ORM 声明的新索引)。
                logger.info(
                    "ensure_agent_team_runs_list_index skipped: table missing"
                )
                return
            if not _index_exists(
                "agent_team_runs", "idx_run_team_tenant_arch_created"
            ):
                conn.execute(text(
                    "CREATE INDEX idx_run_team_tenant_arch_created "
                    "ON agent_team_runs "
                    "(team_id, tenant_id, archived_at, created_at)"
                ))
    except Exception:
        logger.exception(
            "ensure_agent_team_runs_list_index failed; "
            "will retry on next startup"
        )


def ensure_agent_team_runs_client_run_id() -> None:
    """P2-5 复核(中-4): 给 ``agent_team_runs`` 加幂等键列 + 唯一索引。

    客户端超时重试是最常见的触发场景:第一个 ``POST /runs`` 其实已经在
    服务端建好了 run,只是响应没回来,客户端重发 → 第二个 run + 第二条
    Conversation,而只有被 stream 的那个会有消息 → 另一条永远空转但污染
    会话列表。

    幂等键列 ``client_run_id VARCHAR(128) NULL`` + 唯一索引
    ``uq_run_tenant_client_run_id (tenant_id, client_run_id)``:
    同一租户内同一个 key 只允许一条 run;没带 key 的请求存 NULL ——
    MySQL 唯一索引里多个 NULL 互不冲突,不影响正常请求。

    Idempotent:_column_exists + _index_exists 守门,每次 uvicorn boot
    重跑是 no-op。回归测试见 ``tests/unit/test_database_migrations.py``。
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _table_exists("agent_team_runs"):
                # 表都不存在时不能 ALTER —— 留给 ensure_agent_team_runs_table
                # 建表(它的 create_all 会带上 ORM 声明的列 + 索引)。
                logger.info(
                    "ensure_agent_team_runs_client_run_id skipped: table missing"
                )
                return
            if not _column_exists("agent_team_runs", "client_run_id"):
                conn.execute(text(
                    "ALTER TABLE agent_team_runs "
                    "ADD COLUMN client_run_id VARCHAR(128) NULL "
                    "COMMENT 'Idempotency-Key header value; "
                    "unique per tenant via uq_run_tenant_client_run_id'"
                ))
            if not _index_exists(
                "agent_team_runs", "uq_run_tenant_client_run_id"
            ):
                conn.execute(text(
                    "CREATE UNIQUE INDEX uq_run_tenant_client_run_id "
                    "ON agent_team_runs (tenant_id, client_run_id)"
                ))
    except Exception:
        logger.exception(
            "ensure_agent_team_runs_client_run_id failed; "
            "will retry on next startup"
        )


def ensure_agent_team_runs_exec_owner() -> None:
    """评审 新发现①: 给 ``agent_team_runs`` 加跨进程执行租约列。

    ``exec_owner VARCHAR(64) NULL`` —— 持有执行权的进程 token,NULL =
    没人执行。

    **为什么需要**:进程内的 ``threading.Lock`` 只挡得住同一个 uvicorn
    worker 进程内的并发;多 worker / 多副本部署时,两个进程可以同时执行
    同一个 run(同一个 ``thread_id`` → checkpoint 互相覆盖 + 重复写
    message + 重复落终态)。这列是 MySQL 层的 CAS 闸门,详见
    ``lumen_services/agents/exec_gate.py``。

    不加索引:CAS 的 WHERE 带 ``id``(主键),索引由主键兜底。

    Idempotent:_column_exists 守门,每次 uvicorn boot 重跑是 no-op。
    回归测试见 ``tests/unit/test_database_migrations.py``。
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _table_exists("agent_team_runs"):
                # 表都不存在时不能 ALTER —— 留给 ensure_agent_team_runs_table
                # 建表(它的 create_all 会带上 ORM 声明的 exec_owner 列)。
                logger.info(
                    "ensure_agent_team_runs_exec_owner skipped: table missing"
                )
                return
            if not _column_exists("agent_team_runs", "exec_owner"):
                conn.execute(text(
                    "ALTER TABLE agent_team_runs "
                    "ADD COLUMN exec_owner VARCHAR(64) NULL "
                    "COMMENT 'Cross-process execution lease holder token; "
                    "NULL = nobody is executing this run'"
                ))
    except Exception:
        logger.exception(
            "ensure_agent_team_runs_exec_owner failed; "
            "will retry on next startup"
        )


def ensure_ollama_base_urls_env_driven() -> None:
    """把 ollama 模型配置里遗留的 seed base_url 归零 —— 让 env 接管。

    **为什么需要**(2026-09-14 incident,commit ``5c96528``)

    Ollama 的地址是**部署环境耦合**的:host 直连是
    ``http://localhost:11434``,docker compose 容器内是
    ``http://ollama:11434``。而 ``model_configs.base_url`` 是每行一份的
    配置 —— 一份库里既有 host 进程又有 celery 容器在跑,按行存地址存哪边
    都不对。

    正确契约:**行里留空(NULL)→ 由 env 决定**
    (``OLLAMA_API_BASE``;host 走 ``.env`` 默认值,容器走
    ``.env.docker`` + compose ``environment:`` 注入)。

    老 seed 脚本把 ``nomic-embed-text`` 的 base_url 写死成
    ``http://localhost:11434`` → docker compose 起的 celery worker
    容器内 localhost 不是 ollama → KB 上传后 embed 阶段全量
    ``ConnectionError``,19 个 chunk 全 failed。

    seed 脚本改成写 NULL 之后**新库**没问题,但**老库**里那行还是
    ``http://localhost:11434`` —— seed 的幂等路径只在
    ``cfg["base_url"] is not None`` 时才覆盖,不会把它 reset 回 NULL。
    于是修法退化成「手动 UPDATE 一条 SQL」(ad-hoc DB edit),
    谁忘了谁踩坑。

    本迁移把那一步固化下来:

    - 只碰 ``model_type='ollama'`` **且** base_url **恰好等于遗留 seed
      字面量**的行(清单见 ``lumen_core.ollama_endpoint.LEGACY_SEED_BASE_URLS``);
    - 置 NULL 之后由 ``settings.OLLAMA_API_BASE`` 接管 —— host 上算出来
      还是 ``http://localhost:11434``(行为逐字节不变),容器里变成
      ``http://ollama:11434``(这才是修好的地方);
    - **不碰**别的值 —— admin 手动填的远端 ollama 地址、非 11434 端口的
      本地实例(``docs/how-to/dev-env.md`` 提到的 ragpandora-ollama
      11435)都不受影响;
    - 幂等:第二次跑没有匹配行,0 行受影响。

    回归测试见 ``tests/unit/test_database_migrations.py``。
    """
    import logging

    from lumen_core.ollama_endpoint import LEGACY_SEED_BASE_URLS

    logger = logging.getLogger(__name__)
    try:
        with engine.begin() as conn:
            if not _table_exists("model_configs"):
                logger.info(
                    "ensure_ollama_base_urls_env_driven skipped: table missing"
                )
                return
            total = 0
            for legacy in LEGACY_SEED_BASE_URLS:
                result = conn.execute(
                    text(
                        "UPDATE model_configs SET base_url = NULL "
                        "WHERE model_type = 'ollama' AND base_url = :url"
                    ),
                    {"url": legacy},
                )
                total += int(result.rowcount or 0)
            if total:
                logger.info(
                    "ensure_ollama_base_urls_env_driven: reset %s legacy "
                    "ollama base_url row(s) to NULL (env now drives the "
                    "endpoint)",
                    total,
                )
    except Exception:
        logger.exception(
            "ensure_ollama_base_urls_env_driven failed; "
            "will retry on next startup"
        )
