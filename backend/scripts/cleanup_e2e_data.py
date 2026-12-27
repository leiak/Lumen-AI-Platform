"""Scan the dev database for leftover E2E test rows and report / purge them.

上线前审查期间,冒烟脚本、CRUD 闭环脚本和浏览器审计都会往共享 dev DB
写带 ``E2E-`` 前缀的临时数据。这些行会污染列表排序 / 分页断言,让 pytest
出现"看起来像回归"的假失败。

用法::

    python scripts/cleanup_e2e_data.py          # 只报告
    python scripts/cleanup_e2e_data.py --purge   # 真的删

只处理名字类字段(``name`` / ``title`` / ``username`` …)上带 ``E2E-`` /
``E2E-CRUD-`` / ``FIXCHECK`` 前缀的行,不会碰正常业务数据。
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import List, Tuple

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

from sqlalchemy import create_engine, text  # noqa: E402

# 名字类字段 —— 只有这些字段上的临时数据是我们自己写进去的
NAME_COLUMNS = (
    "name",
    "title",
    "username",
    "email",
    "account_name",
    "display_name",
    "nickname",
    "agent_name",
    "skill_name",
    "kb_name",
    "workflow_name",
    "model_name",
    # 客户自定义字段用 field_label / field_key,记忆块用 label ——
    # 之前没列进来,这两张表的 E2E 残留在清理时漏掉了。
    "field_label",
    "field_key",
    "label",
)

# 匹配前缀 —— 全部是本轮审查脚本写进去的
PATTERNS = ("E2E-%", "E2E_%", "e2e-%", "FIXCHECK", "CRUD-%", "SMOKE-%")


def _candidate_columns(conn) -> List[Tuple[str, str]]:
    rows = conn.execute(
        text(
            "SELECT table_name, column_name FROM information_schema.columns "
            "WHERE table_schema = DATABASE() "
            "AND column_name IN ({})".format(
                ",".join(f"'{c}'" for c in NAME_COLUMNS)
            )
        )
    ).fetchall()
    return sorted({(r[0], r[1]) for r in rows})


def _where(col: str) -> str:
    return " OR ".join(f"`{col}` LIKE :p{i}" for i in range(len(PATTERNS)))


def _params() -> dict:
    return {f"p{i}": pat for i, pat in enumerate(PATTERNS)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--purge", action="store_true", help="真删(默认只报告)")
    args = ap.parse_args()

    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL 未设置", file=sys.stderr)
        return 2

    engine = create_engine(url)
    total = 0
    with engine.connect() as conn:
        candidates = _candidate_columns(conn)
        for table, col in candidates:
            sql = f"SELECT COUNT(*) FROM `{table}` WHERE {_where(col)}"
            try:
                n = conn.execute(text(sql), _params()).scalar()
            except Exception:  # noqa: BLE001 — 跳过不兼容的表
                continue
            if not n:
                continue
            total += n
            print(f"{table}.{col}: {n} 行")
            if args.purge:
                conn.execute(
                    text(f"DELETE FROM `{table}` WHERE {_where(col)}"), _params()
                )
                print(f"  -> 已删除 {n} 行")
        if args.purge:
            conn.commit()

    print(f"\n合计: {total} 行{'（已清理）' if args.purge else '（仅报告,加 --purge 才删）'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
