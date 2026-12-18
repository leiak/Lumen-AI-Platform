"""兜底 reaper —— 把卡在 ``running`` 的 run 收敛到终态。

**问题**:run 的终态由后台图线程落(见 ``runner.TeamRunner._finalize_run``)。
一旦那个线程没能落成功 —— 进程被 kill / OOM / 机器重启 / worker 线程
在落库前异常退出 —— run 就**永远停在 ``running``**:run 列表页一直转圈,
详情页永远"执行中",而且没有任何人再会碰这行记录。

**修法**:一个后台循环定期扫 ``agent_team_runs``,把 ``running`` 且
**长时间没有活动**的行标成 ``failed``。

判定"没有活动"靠 ``updated_at``:
  - 图每跑完一个节点,后台线程会调一次 :func:`touch_run` 把
    ``updated_at`` 推到当前时间(进度心跳)。
  - 进程死了 → 没人再 touch → ``updated_at`` 停在最后那次心跳。
  - ``updated_at`` 距今超过 ``AGENT_TEAM_RUN_STALE_MINUTES`` → 判定
    这条 run 已经没人管了 → 标 ``failed`` + 写清原因。

心跳用**进度**而不是定时器:定时器只能证明"线程还活着",证明不了
"图还在推进"。用进度心跳的话,单个节点卡死(LLM 调用挂住)也能被
兜住 —— 那条 run 的 ``updated_at`` 同样会停住。

代价:一个**合法但极慢**的单节点(超过 stale 阈值)会被误判成卡死。
阈值默认 30 分钟,正常 LLM 调用远小于这个量级。

**不碰 ``awaiting_*``**:那是在等人审批,人可能几小时后才点"同意",
不是"卡死"。等审批的 run 有 ``awaiting_since_at`` 记录,前端自己会
显示"已等待 X 秒"。

**回收之后还要做终态清理**(2026-12-18 补):光把 ``status`` 改成
``failed`` 不够 —— run 可能是"刚 resume 完就死了",``interrupt_payload``
里还带着 decision(前端会对着一个 failed 的 run 渲染审批面板),
会话里还留着一条没人回答的 user message。清理逻辑跟
``TeamRunner`` 的失败路径共用 ``lumen_services.agents.run_cleanup``
里的两个函数。

**跨进程安全**:判定完全基于 MySQL 里的 ``updated_at``,不依赖进程内的
内存状态 —— uvicorn 起多个 worker 时,每个 worker 的 reaper 扫到的是
同一批行,但只有真正 stale 的行会被改,而 stale 的判定对所有 worker
一致(同一张表、同一列)。多 worker 同时扫到同一行时,后一个的 UPDATE
会覆盖前一个的(幂等:都是标 failed)。
"""
from __future__ import annotations

import asyncio
import logging
from typing import List

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from lumen_models.agent_team_run import AgentRun, AgentRunStatus
from lumen_services.agents.run_cleanup import (
    clear_interrupt_payload,
    drop_orphan_user_message,
)

logger = logging.getLogger(__name__)

# 被 reaper 收敛的 status。只有 ``running`` —— 等审批是正常业务状态。
_REAPABLE_STATUSES = (AgentRunStatus.RUNNING,)

# 收敛时写进 error_message 的文案。分两桶,因为成因完全不同:
#   - 从未开始执行:POST /runs 建了 run 但客户端一直没订阅 /stream。
#     不是"卡死",是"没人要它了"。
#   - 执行中失联:图跑过一半进程就死了(或者某个节点挂住)。
#     这才是真正需要兜底的"永久停在 running"。
_REAP_ERROR_NEVER_STARTED = (
    "run 从未开始执行({minutes}min 内没有客户端订阅),已回收为 failed。"
)
_REAP_ERROR_STUCK = (
    "run 执行中长时间无活动({minutes}min):进程可能在执行期间退出,"
    "或图在单个节点上卡死。已回收为 failed,可重新发起。"
)


def touch_run(run_id: int) -> bool:
    """心跳 —— 把 run 的 ``updated_at`` 推到当前时间。

    由后台图线程在**每个节点事件**时调用(图有进展 = 这条 run 还活着)。

    用**独立**的 session:图跑在 worker 线程自己的 session 上,那个
    session 可能正处在节点事务中间(或者 pending rollback 状态),
    在上面插一次 UPDATE/commit 会把节点的半成品事务一起提交掉。

    失败不影响主流程 —— 心跳只是兜底信号,写不进去顶多多等一轮 reaper。
    """
    from lumen_core.database import SessionLocal

    db = None
    try:
        db = SessionLocal()
        result = db.execute(
            update(AgentRun)
            .where(
                AgentRun.id == run_id,
                AgentRun.status.in_(_REAPABLE_STATUSES),
            )
            .values(updated_at=func.now())
            .execution_options(synchronize_session=False)
        )
        db.commit()
        return bool(result.rowcount)
    except Exception as exc:  # noqa: BLE001
        logger.warning("touch_run(%s) failed: %s", run_id, exc)
        try:
            if db is not None:
                db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def reap_stale_runs(
    db: Session,
    older_than_minutes: int,
) -> List[int]:
    """把 stale 的 ``running`` run 标成 ``failed``,返回被改的 run id。

    ``older_than_minutes <= 0`` → 直接返回空列表(等于关掉这个兜底)。

    **截止时间在 DB 侧算**:``updated_at`` 是 MySQL 的 ``NOW()`` 写的
    (server 时区,本项目是 UTC),而 Python 的 ``datetime.now()`` 是本地
    时区 —— 两者差 8 小时,拿 Python 侧算出来的 cutoff 去比 DB 写的
    时间戳,会把**每一条** running run 都当成 stale(或者反过来一条都
    不命中)。用 ``TIMESTAMPADD(MINUTE, -N, NOW())`` 让同一个时钟既
    写又读,彻底躲开时区偏移。
    """
    if older_than_minutes <= 0:
        return []

    cutoff = func.timestampadd(text("MINUTE"), -older_than_minutes, func.now())

    rows = db.execute(
        select(AgentRun.id, AgentRun.created_at, AgentRun.updated_at).where(
            AgentRun.status.in_(_REAPABLE_STATUSES),
            AgentRun.updated_at.isnot(None),
            AgentRun.updated_at < cutoff,
        )
    ).all()
    if not rows:
        return []

    # 分桶:``updated_at == created_at`` → 建完之后一个字节都没动过 →
    # 从未开始执行。其余 → 执行到一半失联。
    never_started: List[int] = []
    stuck: List[int] = []
    for row_id, created_at, updated_at in rows:
        if created_at is not None and updated_at == created_at:
            never_started.append(int(row_id))
        else:
            stuck.append(int(row_id))

    run_ids = never_started + stuck
    try:
        if never_started:
            db.execute(
                update(AgentRun)
                .where(
                    AgentRun.id.in_(never_started),
                    AgentRun.status.in_(_REAPABLE_STATUSES),
                )
                .values(
                    status=AgentRunStatus.FAILED,
                    error_message=_REAP_ERROR_NEVER_STARTED.format(
                        minutes=older_than_minutes
                    ),
                    awaiting_since_at=None,
                    # 终态:跨进程执行租约清空(评审 新发现①)—— 被回收的
                    # run 不该再显示"有人在执行"。
                    exec_owner=None,
                    updated_at=func.now(),
                )
                .execution_options(synchronize_session=False)
            )
        if stuck:
            db.execute(
                update(AgentRun)
                .where(
                    AgentRun.id.in_(stuck),
                    AgentRun.status.in_(_REAPABLE_STATUSES),
                )
                .values(
                    status=AgentRunStatus.FAILED,
                    error_message=_REAP_ERROR_STUCK.format(
                        minutes=older_than_minutes
                    ),
                    awaiting_since_at=None,
                    # 终态:跨进程执行租约清空(评审 新发现①)。
                    exec_owner=None,
                    updated_at=func.now(),
                )
                .execution_options(synchronize_session=False)
            )
        db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("reap_stale_runs failed for %s", run_ids)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return []

    logger.warning(
        "reaped %s stale running run(s) (older_than=%smin): %s "
        "(never_started=%s stuck=%s)",
        len(run_ids), older_than_minutes, run_ids,
        never_started, stuck,
    )
    # 终态清理 —— 光把 status 改成 failed 不够(新发现②)。
    _cleanup_reaped_runs(db, run_ids)
    _inc_reaped_metric(len(run_ids))
    return run_ids


def _cleanup_reaped_runs(db: Session, run_ids: List[int]) -> None:
    """给刚被回收的 run 做终态清理。

    reaper 把 run 标成 ``failed`` 之后还要补两件事,否则数据是脏的:

    - **清 ``interrupt_payload``**(decision 挪进 ``msg_metadata`` 存档)
      —— run 已经是终态,前端不该再渲染审批面板(中-5)。这个场景真实
      存在:run 刚 resume 完(``status`` 变 running,``interrupt_payload``
      里还带着 decision 等图消费),进程就死了 → 被 reaper 回收 → run 变
      failed,但 decision 还在,前端照样让人"再批一次"。
    - **删掉"没有回答"的 user message**(中-8)—— 失败在数据上要干净,
      不能在会话里留半个轮次。

    这两件事跟 ``TeamRunner`` 的失败路径是同一套逻辑,放在
    ``lumen_services.agents.run_cleanup`` 里共用(那个模块独立出来正是
    为了避开 ``runner`` ↔ ``run_reaper`` 的循环 import)。

    清理失败不影响回收本身 —— run 已经是 failed 了,清理只是锦上添花。
    """
    for run_id in run_ids:
        try:
            run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
            if run is None:
                continue
            clear_interrupt_payload(run)
            drop_orphan_user_message(db, run_id)
            db.commit()
        except Exception:  # noqa: BLE001
            logger.warning(
                "cleanup of reaped run %s failed", run_id, exc_info=True
            )
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass


def _inc_reaped_metric(count: int) -> None:
    """被回收的 run 计数(指标失败不能影响主流程)。

    2026-12-18:终态计数挪到 ``team_run_finished_total``(评审 低-1)——
    启动计数是"建 run 记录"时打的,跟"被回收"不是一回事。
    """
    try:
        from lumen_core.metrics import team_run_finished_total

        team_run_finished_total.labels(status="errored").inc(count)
    except Exception:  # noqa: BLE001
        logger.debug("run reaper metric failed", exc_info=True)


async def run_reaper_loop(
    shutdown: asyncio.Event,
    interval: float = 300.0,
) -> None:
    """后台循环:每 ``interval`` 秒回收一次 stale run。

    lifespan 后台任务。``shutdown`` 是 ``asyncio.Event`` —— lifespan
    shutdown 时 set 它,循环最多等一个 interval 就退出(Event.wait 被
    打断会立刻返回 True)。

    扫描是阻塞的 DB 查询 → 放 ``asyncio.to_thread`` 里跑,不占事件循环。
    """
    from lumen_core.config import settings
    from lumen_core.database import SessionLocal

    while not shutdown.is_set():
        try:
            await asyncio.wait_for(shutdown.wait(), timeout=interval)
            # Event 被 set 了 —— 本轮结束,退出循环。
            continue
        except asyncio.TimeoutError:
            pass

        stale_minutes = settings.AGENT_TEAM_RUN_STALE_MINUTES
        if stale_minutes <= 0:
            logger.info(
                "run reaper disabled by config "
                "(AGENT_TEAM_RUN_STALE_MINUTES=%s)", stale_minutes,
            )
            continue

        db = None
        try:
            db = SessionLocal()
            await asyncio.to_thread(
                reap_stale_runs, db, stale_minutes
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("run reaper loop error: %s", exc)
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:  # noqa: BLE001
                    pass
