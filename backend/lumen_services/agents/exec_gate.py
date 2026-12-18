"""跨进程执行闸门 —— MySQL 层的 CAS 租约。

**要挡的问题**:进程内的 ``threading.Lock``(``runner._RUN_LOCKS``)只挡得住
**同一个 uvicorn worker 进程内**的并发。多 worker / 多副本部署时,两个
进程可以同时执行同一个 run:

- 同一个 ``thread_id`` → LangGraph checkpoint 互相覆盖;
- 同一轮 user message 被写两遍;
- 终态被落两遍(``latency_ms`` / ``token_count`` 之类的累加值翻倍)。

**怎么挡**:把"谁在执行这条 run"记在 MySQL 的 ``agent_team_runs.exec_owner``
列上,用一行 UPDATE 做 CAS(compare-and-swap)::

    UPDATE agent_team_runs
       SET exec_owner = :owner
     WHERE id = :run_id
       AND status = 'running'
       AND (exec_owner IS NULL OR exec_owner = :owner)

MySQL 的 UPDATE 本身是原子的(行锁一直持到 commit),所以两个进程同时发
这条 UPDATE 时,**只有一个**能拿到 ``rowcount == 1``。另一个拿到 0 →
说明别人正在执行 → 409。

**为什么不用 Redis 分布式锁**:项目已经有 MySQL,租约状态本来就应该跟
run 记录放在一起(排查"这条 run 是谁在跑"时一眼能看到);多引一个中间件
的运维成本高于收益。方向文档 §9.6 的「不做」清单里也是这么写的。

**租约什么时候释放**:

- run 到达终态(``completed`` / ``failed`` / ``cancelled``)或 HiTL 中断
  (``awaiting_*``)时清空 —— 这两条路径在 ``runner`` 的落库逻辑里做;
- 进程被 kill 时没人清 —— 那条 run 由 reaper 收敛成 ``failed``
  (reaper 也会清这列)。用户重新发起会建**新的一条 run**,不受影响。

**为什么 ``status = 'running'`` 也要进 CAS 条件**:只有 ``running`` 的
run 才允许被执行。``awaiting_*`` 的 run 在等人工审批,谁都不能推进图;
终态的 run 只回放。少了这个条件,一次 CAS 就能把一条已完成的 run 的
租约抢走。
"""
from __future__ import annotations

import logging
import os
import uuid

from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from lumen_models.agent_team_run import AgentRun, AgentRunStatus

logger = logging.getLogger(__name__)

# 允许持租约的状态 —— 只有"可执行"的 run。
# ``running``:图正在跑(或准备跑)。
# ``awaiting_*``:人在等审批 —— 这时候**没有**进程在推进图,租约必须空着,
# 否则 resume 之后新的订阅者拿不到租约(409),用户永远续跑不了。
_EXECUTABLE_STATUSES = (AgentRunStatus.RUNNING,)


def new_exec_owner() -> str:
    """生成一次执行的 owner token。

    组成:``<pid>-<uuid4 前 16 位>`` —— pid 用来事后从日志里认出是哪个
    进程拿的租约;uuid 用来区分**同一进程内**的不同执行尝试(比如同一
    个 run 跑完 → 又被重新发起)。
    """
    return f"{os.getpid()}-{uuid.uuid4().hex[:16]}"


def acquire_exec_lease(
    db: Session,
    run_id: int,
    owner: str,
) -> bool:
    """CAS 拿执行租约 —— 拿到返回 True,别人在跑返回 False。

    **调用方负责 commit 语义**:本函数自己 commit(它跑在独立的短命
    session 上,调用方拿不到那个 session)。

    幂等:同一个 ``owner`` 重复调用总是成功(``exec_owner = owner`` 命中
    自己的行)—— 租约的"续期"语义,不重复执行。
    """
    result = db.execute(
        update(AgentRun)
        .where(
            AgentRun.id == run_id,
            AgentRun.status.in_(_EXECUTABLE_STATUSES),
            or_(
                AgentRun.exec_owner.is_(None),
                AgentRun.exec_owner == owner,
            ),
        )
        .values(exec_owner=owner)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return result.rowcount == 1


def release_exec_lease(db: Session, run_id: int, owner: str) -> bool:
    """释放租约(只释放**自己**持有的那一份)。

    带 ``exec_owner = :owner`` 条件 —— 万一租约已经被别人抢走(比如
    reaper 收敛后又有人接手),我们不能把别人的租约清掉。
    """
    result = db.execute(
        update(AgentRun)
        .where(AgentRun.id == run_id, AgentRun.exec_owner == owner)
        .values(exec_owner=None)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return result.rowcount == 1
