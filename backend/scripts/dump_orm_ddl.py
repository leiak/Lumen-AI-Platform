"""Dump the DDL that SQLAlchemy would emit for every ORM model (MySQL dialect).

Pure metadata walk — no database connection, no data rows.

**Why this exists**: the ORM models were being migrated from the legacy
``Column()`` style to the annotated declarative style (``Mapped[...] =
mapped_column(...)``). That migration must be *DDL-neutral*: same columns,
same types, same nullability, same indexes, same FK constraints. The only
way to prove that is to diff the generated DDL before and after.

Usage:
    python backend/scripts/dump_orm_ddl.py [output_path]

Default output_path: stdout (pipe into a file to diff).

Example:
    python backend/scripts/dump_orm_ddl.py /tmp/ddl_before.sql
    # ... edit models ...
    python backend/scripts/dump_orm_ddl.py /tmp/ddl_after.sql
    diff /tmp/ddl_before.sql /tmp/ddl_after.sql
"""
import importlib
import os
import pkgutil
import sys
from typing import List

from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateIndex, CreateTable

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def import_all_models() -> None:
    """Import every module under ``lumen_models`` so the metadata fills up.

    ``lumen_models/__init__.py`` is intentionally empty (no eager imports),
    so metadata only has the tables whose module has been imported. We walk
    the package explicitly.

    另有一组日志表(``audit_logs`` / ``operation_logs`` / ``query_logs``)
    定义在 ``lumen_services/logging_service.py`` —— 它们也是真表,也得
    纳入 DDL 快照,否则迁移它们时没有对照基线。
    """
    import lumen_models

    for mod in pkgutil.iter_modules(lumen_models.__path__):
        if mod.name.startswith("_"):
            continue
        importlib.import_module(f"lumen_models.{mod.name}")

    importlib.import_module("lumen_services.logging_service")


def render_ddl() -> str:
    """Render CREATE TABLE + CREATE INDEX for every mapped table."""
    from lumen_core.database import Base

    dialect = mysql.dialect()
    lines: List[str] = []

    for table in Base.metadata.sorted_tables:
        lines.append(str(CreateTable(table).compile(dialect=dialect)).strip() + ";")
        for index in sorted(table.indexes, key=lambda i: i.name or ""):
            if index.name is None:
                continue
            lines.append(
                str(CreateIndex(index).compile(dialect=dialect)).strip() + ";"
            )
        lines.append("")

    return "\n".join(lines)


def main() -> int:
    import_all_models()
    ddl = render_ddl()

    if len(sys.argv) > 1:
        out = sys.argv[1]
        with open(out, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(ddl)
        print(f"ORM DDL 已写入 {out} ({len(ddl)} 字节)")
    else:
        sys.stdout.write(ddl)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
