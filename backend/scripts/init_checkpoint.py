"""Init LangGraph PostgresSaver checkpoint schema (idempotent).

Why this exists:
    ``lumen_core/checkpointer.py`` builds a psycopg_pool ConnectionPool with
    ``autocommit=False``, but ``PostgresSaver.setup()`` executes
    ``CREATE INDEX CONCURRENTLY`` which PostgreSQL refuses inside a transaction
    block. As a result a *fresh* PostgreSQL database makes the backend exit at
    startup. This script runs ``setup()`` once over an autocommit connection so
    the app's later ``setup()`` call sees the migration version already applied
    and skips the CONCURRENTLY statements.

Idempotency:
    ``PostgresSaver.setup()`` is migration-version based, so re-running this
    script is a no-op once the schema is up to date. Existing checkpoint rows
    are never dropped or rewritten.

Usage (inside the compose network, container already built):
    docker compose run --rm --no-deps -T backend python scripts/init_checkpoint.py

Env:
    POSTGRES_URL  e.g. postgresql://lumen:***@postgres:5432/lumen_checkpoints
"""
from __future__ import annotations

import os
import sys

from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import connect
from psycopg.rows import dict_row

# Tables created by LangGraph's PostgresSaver migrations.
EXPECTED_TABLES = (
    "checkpoints",
    "checkpoint_blobs",
    "checkpoint_writes",
    "checkpoint_migrations",
)

_LIST_TABLES_SQL = """
SELECT tablename
FROM pg_tables
WHERE schemaname = 'public'
  AND tablename IN ('checkpoints', 'checkpoint_blobs',
                    'checkpoint_writes', 'checkpoint_migrations')
ORDER BY tablename
"""


def _redact(dsn: str) -> str:
    """Hide credentials before echoing the DSN."""
    if "@" not in dsn or "://" not in dsn:
        return dsn
    scheme, rest = dsn.split("://", 1)
    creds, host = rest.rsplit("@", 1)
    user = creds.split(":", 1)[0]
    return f"{scheme}://{user}:***@{host}"


def _list_tables(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(_LIST_TABLES_SQL)
        return [row["tablename"] for row in cur.fetchall()]


def _migration_version(conn) -> int | None:
    """Return max(v) in checkpoint_migrations, or None if the table is absent."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT to_regclass('public.checkpoint_migrations') IS NOT NULL AS present"
        )
        if not cur.fetchone()["present"]:
            return None
        cur.execute("SELECT COALESCE(max(v), -1) AS version FROM checkpoint_migrations")
        return int(cur.fetchone()["version"])


def main() -> int:
    dsn = (os.getenv("POSTGRES_URL") or "").strip()
    if not dsn:
        print(
            "ERROR: 环境变量 POSTGRES_URL 未设置。\n"
            "       期望值形如 postgresql://<user>:<password>@<host>:5432/<db>,\n"
            "       compose 内可直接用:\n"
            "       docker compose run --rm --no-deps -T backend "
            "python scripts/init_checkpoint.py",
            file=sys.stderr,
        )
        return 2

    print(f"[config] POSTGRES_URL={_redact(dsn)}")

    try:
        conn = connect(dsn, autocommit=True, prepare_threshold=0, row_factory=dict_row)
    except Exception as exc:  # noqa: BLE001 - surface a clear, non-fatal message
        print(f"ERROR: 无法连接 PostgreSQL: {exc}", file=sys.stderr)
        return 2

    try:
        before_tables = _list_tables(conn)
        before_version = _migration_version(conn)
        print(f"[before] tables={before_tables or 'none'} migration_version={before_version}")

        try:
            PostgresSaver(conn).setup()
        except Exception as exc:  # noqa: BLE001 - keep partial state, re-run is safe
            print(f"ERROR: PostgresSaver.setup() 失败: {exc}", file=sys.stderr)
            return 1

        after_tables = _list_tables(conn)
        after_version = _migration_version(conn)
        print(f"[after]  tables={after_tables or 'none'} migration_version={after_version}")

        missing = [name for name in EXPECTED_TABLES if name not in after_tables]
        if missing:
            print(f"ERROR: 建表后仍缺少: {missing}", file=sys.stderr)
            return 1

        if before_version == after_version and set(before_tables) == set(after_tables):
            print("[result] schema 已是最新,本次未做任何变更(幂等)")
        else:
            print(
                f"[result] schema 已更新: version {before_version} -> {after_version}, "
                f"tables {len(before_tables)} -> {len(after_tables)}"
            )
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
