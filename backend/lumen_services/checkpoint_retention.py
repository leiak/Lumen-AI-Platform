"""P2-6: PG checkpoint retention — 回收无主的 LangGraph checkpoint。

MySQL 与 PG 是两套独立存储:MySQL 的 ``agent_team_runs`` 行被 retention
硬删之后,PG 里的 checkpoint **不会**跟着消失 —— checkpoint 按 thread_id
存在 ``checkpoints`` / ``checkpoint_blobs`` / ``checkpoint_writes`` 三张表里,
跟 MySQL 没有任何外键关系。不主动扫,PG 就是无界增长。

**判据是"孤儿",不是"过期"**:PG 那三张表没有时间戳列(``checkpoints``
只有 thread_id / checkpoint_ns / checkpoint_id / parent_checkpoint_id /
type / checkpoint(jsonb) / metadata(jsonb)),没法按时间判过期。唯一可靠
的判据是**白名单取补集**:

  - 白名单 = MySQL 里还活着的 ``agent_team_runs.thread_id``;
  - PG 里不在白名单的 thread = 无主数据(对应的 run 行已经没了)。

口径统一由 MySQL 决定,两边不会各算各的:

  - MySQL 侧**软删**(archived_at)的 run 仍然占着 thread → checkpoint 留下;
  - MySQL 侧**硬删**(90 天)的 run 行消失 → checkpoint 变孤儿 → 本次清扫回收。

**Fail closed**:白名单算不出来(MySQL 挂了 / 表不存在 / 查询失败)时
**一律不删**。白名单为空 ≠ 全部都是孤儿 —— 万一误判成空集,一次清扫
就能把整个 PG 的 checkpoint 抹掉。宁可漏扫,不可误删。

**注意**:PG 目前只有团队 runner 用(``lumen_services/agents/runner.py``),
所以"PG 里全部 thread 都属于 agent_team_runs"成立。将来若引入第二个
PG 使用方,必须把它的存活判据也加进白名单,否则会被误删。
"""
from __future__ import annotations

import logging
from typing import Dict, List, Set

from sqlalchemy import text

from lumen_core.database import engine

logger = logging.getLogger(__name__)


# LangGraph checkpoint 的三张表 —— 删一个 thread 要三张一起删,
# 与 ``PostgresSaver.delete_thread`` 的实现保持一致。
CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")


def live_thread_ids() -> Set[str]:
    """返回 MySQL 里还活着的 run 的 thread_id(白名单)。

    这里**故意不做过滤**:软删(archived_at)的 run 也要留在白名单里 ——
    它的 checkpoint 还在被 resume 路径读得到。
    """
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT DISTINCT thread_id FROM agent_team_runs WHERE thread_id != ''"
        )).fetchall()
    return {r[0] for r in rows if r[0]}


def pg_thread_ids() -> List[str]:
    """返回 PG 里出现过的所有 thread_id。

    只查 ``checkpoints`` 一张表就够 —— LangGraph 写 checkpoint 时三张表
    是同一个事务,``checkpoints`` 有行而另两张没行的情况不存在。
    """
    import psycopg

    from lumen_core.config import settings

    with psycopg.connect(settings.POSTGRES_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT thread_id FROM checkpoints")
            return [r[0] for r in cur.fetchall() if r[0]]


def find_orphan_threads(
    all_threads: List[str], live_threads: Set[str]
) -> List[str]:
    """返回 ``all_threads`` 里不在白名单的那些(thread 无主)。

    纯函数 —— 抽出来是为了能脱离 DB 单测判据本身。
    """
    return sorted(t for t in all_threads if t not in live_threads)


def _delete_threads(thread_ids: List[str]) -> int:
    """在 PG 里删掉这批 thread 的全部 checkpoint 行。

    三张表一次事务删完 —— 中途失败会整体回滚,不留"删了一半"的
    thread(那种 thread 读起来像是坏的,比留着更麻烦)。
    """
    import psycopg

    from lumen_core.config import settings

    if not thread_ids:
        return 0
    with psycopg.connect(settings.POSTGRES_URL) as conn:
        with conn.cursor() as cur:
            for table in CHECKPOINT_TABLES:
                cur.execute(
                    f"DELETE FROM {table} WHERE thread_id = ANY(%s)",
                    (thread_ids,),
                )
    return len(thread_ids)


def sweep_orphan_checkpoints(dry_run: bool = False) -> Dict[str, int]:
    """删掉 PG 里所有无主的 checkpoint thread。

    返回统计::

        {
          "pg_threads": 37,        # PG 里一共多少 thread
          "live_threads": 5,       # MySQL 白名单多大
          "orphan_threads": 32,    # 无主的有多少
          "deleted_threads": 32,   # 实际删掉多少(dry-run 时是 0)
          "failed_threads": 0,     # 删除失败的有多少
        }

    白名单算不出来时直接返回全 0 并记 error —— fail closed。
    """
    result = {
        "pg_threads": 0,
        "live_threads": 0,
        "orphan_threads": 0,
        "deleted_threads": 0,
        "failed_threads": 0,
    }

    try:
        live = live_thread_ids()
    except Exception:  # noqa: BLE001
        logger.exception(
            "checkpoint retention: 白名单查询失败,跳过本次清扫(fail closed)"
        )
        return result
    result["live_threads"] = len(live)

    try:
        all_threads = pg_thread_ids()
    except Exception:  # noqa: BLE001
        logger.exception(
            "checkpoint retention: PG thread 列表查询失败,跳过本次清扫"
        )
        return result
    result["pg_threads"] = len(all_threads)

    orphans = find_orphan_threads(all_threads, live)
    result["orphan_threads"] = len(orphans)
    if not orphans:
        return result

    if dry_run:
        logger.info(
            "checkpoint retention: dry-run,发现 %d 个无主 thread(不删)",
            len(orphans),
        )
        return result

    try:
        result["deleted_threads"] = _delete_threads(orphans)
        logger.info(
            "checkpoint retention: 删掉 %d/%d 个无主 thread",
            result["deleted_threads"], len(orphans),
        )
    except Exception:  # noqa: BLE001
        result["failed_threads"] = len(orphans)
        logger.exception(
            "checkpoint retention: 删除无主 thread 失败(%d 个)",
            len(orphans),
        )

    return result
