"""Tenant row-level scoping for the SQL produced by the text2sql LLM.

**The hole this closes (隔离审查 2026-12-22 P0-4)**

The text2sql engine lets an LLM write a SELECT against the platform's
own ``ai_platform`` database. The SQLGuard only checked *statement
shape* (SELECT-only, table allowlist, field allowlist, LIMIT) — it
never checked **which rows** the query may see. Since the platform is
multi-tenant (60 tables carry a ``tenant_id``), a tenant could simply
ask "列出所有用户" and the LLM would emit ``SELECT * FROM users``,
returning every tenant's user rows.

**The fix**

For every table the generated SQL touches, we inject a *row-level
predicate* that restricts it to the asking tenant:

- **Tenant-owned table** (has a ``tenant_id`` column) →
  ``tenant_id = :tid``. When the column is nullable we also allow
  ``tenant_id IS NULL``, because the platform treats ``NULL`` as
  "global builtin, visible to every tenant" (same convention as the
  ORM queries in ``lumen_api/v1/models.py``).
- **Private table** (no ``tenant_id``; inherits the tenant through a
  parent FK) → follow the FK to the parent and nest the parent's own
  predicate, e.g. ``messages`` →
  ``conversation_id IN (SELECT id FROM conversations WHERE tenant_id = 1)``.
- **Table we cannot prove is tenant-scoped** (no ``tenant_id``, no
  usable FK path — e.g. ``tenants`` / ``system_configs`` / the dead
  ``roles`` schema) → the guard **rejects** the query. Fail closed:
  a table we can't scope is a table we must not read.

The predicate is injected by wrapping each referenced table into a
derived table (``FROM (SELECT * FROM t WHERE <pred>) AS t``) — see
``sql_guard.SQLGuard.inject_tenant_scope`` for the token surgery.
Wrapping (rather than splicing a ``WHERE`` clause) keeps the rewrite
local: joins, sub-selects and UNION branches are all handled by the
same mechanism, and the original alias of the table is preserved so
the LLM's own column references keep working.

Metadata (which tables have ``tenant_id``, which FKs exist) is read
once from ``INFORMATION_SCHEMA`` and cached for the lifetime of the
resolver — two queries total, not two per table.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Dict, List, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from lumen_services.text2sql.schema_inspector import SchemaInspector


logger = logging.getLogger(__name__)


# How many FK hops we are willing to follow when a table has no
# ``tenant_id`` of its own. Depth 3 covers the deepest chain in the
# current schema (``document_chunks`` → ``documents`` →
# ``knowledge_bases`` is 2 hops; ``eval_run_results`` → ``eval_runs``
# → ``eval_datasets`` is 2 hops as well).
MAX_FK_DEPTH = 3


def quote_ident(name: str) -> str:
    """Backtick-quote a MySQL identifier, escaping embedded backticks."""
    return "`" + name.replace("`", "``") + "`"


@dataclass(frozen=True)
class ForeignKeyRef:
    """One foreign key of a table.

    Attributes:
        column: the FK column on the child table.
        parent_table: the table the FK points at.
        parent_column: the referenced column on the parent.
        nullable: True when the FK column allows NULL. Nullable FKs are
            **not** used as a scoping path — a NULL FK carries no
            ownership information, so filtering on it would silently
            drop legitimate rows.
    """

    column: str
    parent_table: str
    parent_column: str
    nullable: bool


class TenantScopeResolver:
    """Builds tenant filter predicates for a given table.

    Args:
        inspector: ``SchemaInspector`` for the same database. The
            resolver reads ``INFORMATION_SCHEMA`` through its session.
    """

    def __init__(self, inspector: SchemaInspector) -> None:
        self.inspector = inspector
        self._loaded = False
        # table -> is its ``tenant_id`` column nullable
        self._tenant_columns: Dict[str, bool] = {}
        # table -> FKs pointing at other tables
        self._foreign_keys: Dict[str, List[ForeignKeyRef]] = {}

    # ------------------------------------------------------------------ #
    # Metadata (loaded once, then cached in memory)                        #
    # ------------------------------------------------------------------ #

    @property
    def db(self) -> Session:
        """The session used for the ``INFORMATION_SCHEMA`` reads."""
        return self.inspector.db

    def _load_metadata(self) -> None:
        """Read the tenant-column + FK metadata in two bulk queries."""
        if self._loaded:
            return
        self._loaded = True
        try:
            rows = self.db.execute(
                text(
                    "SELECT TABLE_NAME, IS_NULLABLE "
                    "FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND COLUMN_NAME = 'tenant_id'"
                )
            ).fetchall()
            self._tenant_columns = {
                str(name).lower(): (str(nullable).upper() == "YES")
                for name, nullable in rows
            }
            fk_rows = self.db.execute(
                text(
                    "SELECT k.TABLE_NAME, k.COLUMN_NAME, "
                    "       k.REFERENCED_TABLE_NAME, k.REFERENCED_COLUMN_NAME, "
                    "       c.IS_NULLABLE "
                    "FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE k "
                    "JOIN INFORMATION_SCHEMA.COLUMNS c "
                    "  ON c.TABLE_SCHEMA = k.TABLE_SCHEMA "
                    " AND c.TABLE_NAME = k.TABLE_NAME "
                    " AND c.COLUMN_NAME = k.COLUMN_NAME "
                    "WHERE k.TABLE_SCHEMA = DATABASE() "
                    "  AND k.REFERENCED_TABLE_NAME IS NOT NULL"
                )
            ).fetchall()
            fks: Dict[str, List[ForeignKeyRef]] = {}
            for table, column, parent, parent_col, nullable in fk_rows:
                fks.setdefault(str(table).lower(), []).append(
                    ForeignKeyRef(
                        column=str(column),
                        parent_table=str(parent),
                        parent_column=str(parent_col),
                        nullable=str(nullable).upper() == "YES",
                    )
                )
            self._foreign_keys = fks
        except Exception:  # pragma: no cover — defensive
            # If the catalog is unreadable we must NOT fall back to
            # "no filtering" — that would silently disable the tenant
            # scoping. Mark everything as unscopable instead.
            logger.exception("TenantScopeResolver: failed to read INFORMATION_SCHEMA")
            self._tenant_columns = {}
            self._foreign_keys = {}

    # ------------------------------------------------------------------ #
    # Public API                                                           #
    # ------------------------------------------------------------------ #

    def has_tenant_column(self, table: str) -> bool:
        """True when ``table`` carries its own ``tenant_id`` column."""
        self._load_metadata()
        return table.lower() in self._tenant_columns

    def foreign_keys(self, table: str) -> List[ForeignKeyRef]:
        """Return the FKs declared on ``table``."""
        self._load_metadata()
        return list(self._foreign_keys.get(table.lower(), []))

    def predicate_for(
        self,
        table: str,
        tenant_id: int,
        depth: int = 0,
    ) -> Optional[str]:
        """Return a SQL boolean expression restricting ``table`` to a tenant.

        Args:
            table: table name (case-insensitive).
            tenant_id: the tenant to restrict the rows to.
            depth: current FK recursion depth (internal).

        Returns:
            A SQL expression (e.g. ``"`tenant_id` = 3"``) or ``None``
            when the table cannot be proven tenant-scoped — the caller
            must then reject the query.
        """
        self._load_metadata()
        key = table.lower()
        tid = int(tenant_id)

        # --- case 1: the table owns a tenant_id column -----------------
        if key in self._tenant_columns:
            nullable = self._tenant_columns[key]
            if nullable:
                # ``NULL`` = global builtin, visible to every tenant —
                # same convention as the ORM tenant filters.
                return (
                    f"({quote_ident('tenant_id')} = {tid} "
                    f"OR {quote_ident('tenant_id')} IS NULL)"
                )
            return f"{quote_ident('tenant_id')} = {tid}"

        # --- case 2: private table — follow a non-nullable FK ---------
        if depth >= MAX_FK_DEPTH:
            return None
        paths: List[str] = []
        for fk in self.foreign_keys(key):
            if fk.nullable:
                # A NULL FK says nothing about ownership; using it would
                # drop legitimate rows (e.g. root folders with no parent).
                continue
            if fk.parent_table.lower() == key:
                # Self-referencing FK — following it would loop.
                continue
            parent_pred = self.predicate_for(
                fk.parent_table, tenant_id, depth + 1
            )
            if parent_pred is None:
                continue
            paths.append(
                f"{quote_ident(fk.column)} IN ("
                f"SELECT {quote_ident(fk.parent_column)} "
                f"FROM {quote_ident(fk.parent_table)} "
                f"WHERE ({parent_pred}))"
            )
        if not paths:
            return None
        return " AND ".join(paths)

    def is_scopable(self, table: str) -> bool:
        """True when a tenant predicate can be built for ``table``."""
        return self.predicate_for(table, tenant_id=0) is not None
