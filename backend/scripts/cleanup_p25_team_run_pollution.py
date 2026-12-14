"""Dev-only cleanup script — P2-5 集成测试残留。

背景:``tests/integration/test_agent_team_runs.py`` 会在 dev DB 里造
team / agent / conversation / agent_team_runs 行。第一版 fixture 的
teardown 因 FK 环(``conversations.last_run_id`` ↔ ``agent_team_runs``)
删不掉,异常又被静默吞掉,于是每跑一次测试文件就往 dev DB 倒一批垃圾
(实测跑 5 次文件 → 34 个 run / 34 个 conv / 67 条 message / 96 个 agent /
32 个 team)。

本脚本按**名字前缀**识别测试产物(fixture 里 agent 名带 uuid 后缀,
team 名带 ``runs-team-`` / ``p25-team-`` 前缀),精确删除,不碰真实数据。

删除范围:
  - agent_teams        名 LIKE 'runs-team-%' 或 'p25-team-%'
  - agents             名 LIKE 'runs-mgr-%' / 'runs-a-%' / 'runs-b-%'
                       或 'p25-mgr-%' / 'p25-a-%' / 'p25-b-%'
  - conversations      属于上述 team 的,外加手工冒烟测试留下的孤儿 conv
  - agent_team_runs    属于上述 team 的,外加手工冒烟测试留下的孤儿 run
  - messages / llm_call_logs  上述 conversation / agent 的二级引用

**保留**:正常团队(如 ``x-team``)、它们的 manager agent、以及正常对话。

PG 侧的 LangGraph checkpoint(按 thread_id 存)另由 ``--pg`` 分支清理 ——
MySQL 删干净不代表 PG 的 checkpoint 没了,那是两套存储。

用法:
    python scripts/cleanup_p25_team_run_pollution.py            # 只清 MySQL
    python scripts/cleanup_p25_team_run_pollution.py --pg       # 连 PG checkpoint 一起清
    python scripts/cleanup_p25_team_run_pollution.py --dry-run  # 只打印不删
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from urllib.parse import urlparse

import pymysql


# 测试产物的名字前缀 —— 与 tests/integration/test_agent_team_runs.py 的
# team_setup fixture 对齐。改 fixture 时这里要同步改。
TEAM_NAME_LIKE = ["runs-team-%", "p25-team-%"]
AGENT_NAME_LIKE = [
    "runs-mgr-%", "runs-a-%", "runs-b-%",
    "p25-mgr-%", "p25-a-%", "p25-b-%",
]
# 手工冒烟测试(不经 fixture)留下的行:挂在正常团队 x-team 上,不能靠
# team 名字筛,只能靠"agent 名带 runs-/p25- 前缀"或显式 id。
# 手工冒烟是在 x-team(224)上跑的,manager agent 叫 x-team-manager(不带
# 前缀)→ 它的 run 只能靠 conversation 标题 + 时间戳认,风险高,改成
# 只删"属于测试 team 的 run"+ 显式列出的孤儿 id。
ORPHAN_RUN_IDS = [14]
ORPHAN_CONVERSATION_IDS = [2827]

DELETE_SQL = [
    # 1. 二级引用先清:messages 有两个 FK(run_id / conversation_id),
    #    llm_call_logs 指向 conversation_id / agent_id / team_id。
    (
        "DELETE FROM messages WHERE conversation_id IN ("
        " SELECT id FROM conversations WHERE team_id IN ("
        "  SELECT id FROM agent_teams WHERE name LIKE 'runs-team-%' OR name LIKE 'p25-team-%'"
        " ) OR id IN ({orphan_conv}))",
        "messages(test)",
    ),
    (
        "DELETE FROM llm_call_logs WHERE conversation_id IN ("
        " SELECT id FROM conversations WHERE team_id IN ("
        "  SELECT id FROM agent_teams WHERE name LIKE 'runs-team-%' OR name LIKE 'p25-team-%'"
        " ) OR id IN ({orphan_conv}))",
        "llm_call_logs(conv)",
    ),
    (
        "DELETE FROM llm_call_logs WHERE agent_id IN ("
        " SELECT id FROM agents WHERE {agent_like})",
        "llm_call_logs(agent)",
    ),

    # 2. conversations.last_run_id 反指 agent_team_runs.id —— 必须先解引用,
    #    否则下一步删 run 会撞 MySQL 1451。
    #    子查询要套一层派生表:MySQL 不允许 UPDATE 的目标表同时出现在
    #    自己的 FROM 子句里(1093)。
    (
        "UPDATE conversations SET last_run_id = NULL WHERE id IN ("
        " SELECT id FROM ("
        "  SELECT id FROM conversations WHERE team_id IN ("
        "   SELECT id FROM agent_teams WHERE name LIKE 'runs-team-%' OR name LIKE 'p25-team-%'"
        "  ) OR id IN ({orphan_conv})"
        " ) AS conv_sub)",
        "conversations.unlink_run",
    ),

    # 3. runs
    (
        "DELETE FROM agent_team_runs WHERE team_id IN ("
        " SELECT id FROM agent_teams WHERE name LIKE 'runs-team-%' OR name LIKE 'p25-team-%'"
        ") OR id IN ({orphan_run})",
        "agent_team_runs",
    ),

    # 4. conversations
    (
        "DELETE FROM conversations WHERE team_id IN ("
        " SELECT id FROM agent_teams WHERE name LIKE 'runs-team-%' OR name LIKE 'p25-team-%'"
        ") OR id IN ({orphan_conv})",
        "conversations",
    ),

    # 5. team 的附属表(agent_id + team_id 双指向)
    (
        "DELETE FROM agent_team_routes WHERE team_id IN ("
        " SELECT id FROM agent_teams WHERE name LIKE 'runs-team-%' OR name LIKE 'p25-team-%')",
        "agent_team_routes",
    ),
    (
        "DELETE FROM agent_team_members WHERE team_id IN ("
        " SELECT id FROM agent_teams WHERE name LIKE 'runs-team-%' OR name LIKE 'p25-team-%')",
        "agent_team_members",
    ),

    # 6. team
    (
        "DELETE FROM agent_teams WHERE name LIKE 'runs-team-%' OR name LIKE 'p25-team-%'",
        "agent_teams",
    ),

    # 7. agents(manager / worker)
    (
        "DELETE FROM agents WHERE {agent_like}",
        "agents",
    ),
]


def parse_db_url(url: str) -> dict:
    """``mysql+pymysql://user:pass@host:port/db`` → 凭据 dict。"""
    url = url.replace("mysql+pymysql://", "mysql://")
    p = urlparse(url)
    return {
        "host": p.hostname, "port": p.port, "user": p.username,
        "password": p.password, "database": p.path.lstrip("/"),
    }


def load_db_creds(env_path: str) -> dict:
    """从 .env 读 DATABASE_URL(不打印密码)。"""
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            m = re.match(r"DATABASE_URL\s*=\s*(\S+)", line.strip())
            if m:
                return parse_db_url(m.group(1))
    raise RuntimeError("DATABASE_URL not found in .env")


def _agent_like_clause() -> str:
    """把 AGENT_NAME_LIKE 拼成 SQL 的 ``name LIKE 'x' OR name LIKE 'y'``。"""
    return " OR ".join(f"name LIKE '{p}'" for p in AGENT_NAME_LIKE)


def _collect_live_thread_ids(cur) -> list:
    """收集 MySQL 里**存活**的 run 的 thread_id(PG 清理的白名单)。

    白名单口径:PG 里不在这个集合的 thread 就是无主数据 —— 对应的
    run 行在 MySQL 已经没了。
    """
    cur.execute("SELECT thread_id FROM agent_team_runs WHERE thread_id != ''")
    return [r[0] for r in cur.fetchall() if r[0]]


def cleanup_mysql(dry_run: bool = False) -> tuple:
    """在 dev DB 里删掉 P2-5 测试残留。

    返回 ``(exit_code, live_thread_ids)`` —— live_thread_ids 是清理**后**
    仍然存活的 run 的 thread_id,留给 PG 侧当白名单。
    """
    creds = load_db_creds(".env")
    print(
        f"[connect] host={creds['host']} port={creds['port']} "
        f"db={creds['database']}"
    )

    agent_like = _agent_like_clause()
    orphan_conv = ", ".join(str(i) for i in ORPHAN_CONVERSATION_IDS)
    orphan_run = ", ".join(str(i) for i in ORPHAN_RUN_IDS)

    conn = pymysql.connect(
        host=creds["host"], port=creds["port"], user=creds["user"],
        password=creds["password"], database=creds["database"],
        autocommit=False, connect_timeout=10,
    )
    live_threads: list = []
    try:
        with conn.cursor() as cur:
            if dry_run:
                for sql, label in DELETE_SQL:
                    cur.execute(
                        sql.format(
                            agent_like=agent_like,
                            orphan_conv=orphan_conv,
                            orphan_run=orphan_run,
                        )
                    )
                    print(f"[dry-run] {label:28s} -> {cur.rowcount:6d} rows")
                conn.rollback()
                live_threads = _collect_live_thread_ids(cur)
                return 0, live_threads

            cur.execute("START TRANSACTION")
            cur.execute("SET FOREIGN_KEY_CHECKS = 0")
            for i, (sql, label) in enumerate(DELETE_SQL, 1):
                cur.execute(
                    sql.format(
                        agent_like=agent_like,
                        orphan_conv=orphan_conv,
                        orphan_run=orphan_run,
                    )
                )
                print(f"[{i:02d}/{len(DELETE_SQL)}] {label:28s} -> {cur.rowcount:6d} rows")
            cur.execute("SET FOREIGN_KEY_CHECKS = 1")
            cur.execute("COMMIT")
            print("\n[ok] committed.")

            print("\n=== 验证 ===")
            for tbl in (
                "agent_team_runs", "agent_teams", "agent_team_members",
                "conversations", "messages", "agents", "llm_call_logs",
            ):
                cur.execute(f"SELECT COUNT(*) FROM {tbl}")
                print(f"  {tbl:22s} remain: {cur.fetchone()[0]}")
            live_threads = _collect_live_thread_ids(cur)
    except Exception as e:
        conn.rollback()
        print(f"\n[fail] rolled back: {e}", file=sys.stderr)
        return 1, []
    finally:
        conn.close()
    return 0, live_threads


def cleanup_pg(
    thread_ids: list,
    dry_run: bool = False,
    include_non_team: bool = False,
) -> int:
    """删掉 PG 侧的 LangGraph checkpoint。

    MySQL 的 run 行删了不代表 PG 的 checkpoint 没了 —— 那是两套存储,
    各自的生命周期独立。

    判定口径:**MySQL 里还活着的 run 的 thread_id 是白名单,PG 里其余
    ``team-*`` thread 一律是孤儿**,删掉。

    为什么用「白名单取补集」而不是「按测试名字前缀筛」:
      - 前缀只认得测试 fixture 造的 run,认不得**手工冒烟**跑出来的
        run(名字随机,挂在正常团队上);
      - 白名单口径覆盖所有情况 —— 只要 MySQL 那边 run 行没了,PG 这边
        对应的 checkpoint 就是无主数据。
    ``probe-*`` 这种非 run 形态的 thread(调试用)不在白名单判定范围内,
    由 ``--all-orphan`` 显式带上。
    """
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    try:
        from lumen_core.checkpointer import CheckpointerService
        from lumen_core.config import settings
    except Exception as exc:  # noqa: BLE001
        print(f"[pg-skip] 无法导入 checkpointer: {exc}")
        return 0

    try:
        saver = CheckpointerService.get()
    except Exception as exc:  # noqa: BLE001
        print(f"[pg-skip] PG 不可用: {exc}")
        return 0

    # 白名单:MySQL 里活着的 run
    live_threads = set(thread_ids)
    try:
        import psycopg

        with psycopg.connect(settings.POSTGRES_URL) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT DISTINCT thread_id FROM checkpoints"
                )
                all_threads = [r[0] for r in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001
        print(f"[pg-skip] 读 checkpoint thread_id 失败: {exc}")
        return 0

    orphans = [
        t for t in all_threads
        if t not in live_threads and t.startswith("team-")
    ]
    other = [t for t in all_threads if t not in live_threads and not t.startswith("team-")]

    print(f"[pg] PG thread 总数: {len(all_threads)}")
    print(f"[pg] 孤儿(team-* 无主): {len(orphans)}")
    if other:
        print(f"[pg] 非 team-* 形态: {other}")
        if include_non_team:
            orphans.extend(other)

    if dry_run:
        for tid in orphans[:20]:
            print(f"  [dry-run] {tid}")
        if len(orphans) > 20:
            print(f"  ... 还有 {len(orphans) - 20} 条")
        return 0

    failed = 0
    for tid in orphans:
        try:
            saver.delete_thread(tid)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  [pg-fail] {tid}: {exc}")
    print(f"[pg] 清理完成({len(orphans) - failed}/{len(orphans)})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pg", action="store_true",
        help="同时清理 PG 侧的 LangGraph checkpoint",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="只打印将要删除的行数,不真删",
    )
    parser.add_argument(
        "--all-orphan", action="store_true",
        help="连非 team-* 形态的孤儿 thread(如 probe-*)一起删",
    )
    args = parser.parse_args()

    rc, thread_ids = cleanup_mysql(dry_run=args.dry_run)
    if rc != 0:
        return rc
    if args.pg:
        return cleanup_pg(
            thread_ids,
            dry_run=args.dry_run,
            include_non_team=args.all_orphan,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
