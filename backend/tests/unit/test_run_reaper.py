"""run 兜底 reaper 的回归测试(高-1)。

run 的终态由后台图线程落(``TeamRunner._finalize_run``)。进程被 kill /
OOM / 重启时那个线程来不及落 → run 永远停在 ``running``。reaper 靠
``updated_at``(图每推进一个节点心跳一次)判断"这条 run 还有没有人管",
把长时间没活动的 ``running`` run 收敛成 ``failed``。

这些用例把契约钉死:

  - stale 的 ``running`` run → ``failed`` + 写清原因
  - 新鲜的 ``running`` run → **不动**(正在跑,不能误杀)
  - ``awaiting_*`` 的 run → **不动**(在等人审批,不是卡死)
  - 终态 run → **不动**
  - 心跳能推进 ``updated_at``(心跳本身失效的话 reaper 会误杀正在跑的 run)
"""
import os
import sys
import uuid
from datetime import timedelta
from typing import Any, Dict, List

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

# Transitive SQLAlchemy imports — FK 目标要注册进 Base.metadata。
from lumen_models.external_app import ExternalApp, ExternalVisitor  # noqa: F401


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def run_env(tmp_user):
    """建一条最小可用的 run 依赖链(tenant / user / agent / team / conv)。

    yield 一个 dict,里面的 ``make_run`` 用来造不同状态的 run 行。
    """
    from lumen_core.database import SessionLocal
    from lumen_models.agent import Agent
    from lumen_models.agent_team import AgentTeam
    from lumen_models.agent_team_run import AgentRun, AgentRunStatus
    from lumen_models.chat import Conversation

    db = SessionLocal()
    agent = team = conv = None
    created: List[int] = []
    try:
        suffix = uuid.uuid4().hex[:8]
        agent = Agent(
            name=f"reaper-agent-{suffix}", description="reaper test",
            prompt_template="You are a test agent.", model_name="qwen2.5:0.5b",
            tenant_id=tmp_user.tenant_id, is_active=True,
        )
        db.add(agent)
        db.commit()
        db.refresh(agent)

        team = AgentTeam(
            name=f"reaper-team-{suffix}", description="reaper test team",
            manager_agent_id=agent.id, tenant_id=tmp_user.tenant_id,
            is_active=True, route_policy="manager_decides",
        )
        db.add(team)
        db.commit()
        db.refresh(team)

        conv = Conversation(
            title="reaper conv", user_id=tmp_user.id,
            tenant_id=tmp_user.tenant_id, team_id=team.id,
        )
        db.add(conv)
        db.commit()
        db.refresh(conv)

        def make_run(
            status: str = AgentRunStatus.RUNNING,
            updated_at: Any = None,
            created_at: Any = None,
        ) -> int:
            """造一条 run 行。``updated_at=None`` → 保持"刚建好"的样子。"""
            run = AgentRun(
                team_id=team.id,
                conversation_id=conv.id,
                user_id=tmp_user.id,
                tenant_id=tmp_user.tenant_id,
                thread_id=f"reaper-thread-{suffix}-{uuid.uuid4().hex[:6]}",
                checkpoint_ns="",
                status=status,
            )
            db.add(run)
            db.commit()
            db.refresh(run)
            if created_at is not None:
                run.created_at = created_at
            if updated_at is not None:
                run.updated_at = updated_at
            if created_at is not None or updated_at is not None:
                db.commit()
            created.append(run.id)
            return run.id

        yield {
            "team_id": team.id,
            "conversation_id": conv.id,
            "user_id": tmp_user.id,
            "tenant_id": tmp_user.tenant_id,
            "make_run": make_run,
        }
    finally:
        _cleanup(db, team.id if team else None, conv.id if conv else None,
                 agent.id if agent else None, created)
        db.close()


def _cleanup(db, team_id, conv_id, agent_id, run_ids: List[int]) -> None:
    """按 FK 依赖顺序删干净(agent_team_runs ← conversations ← ...)。"""
    from lumen_models.agent import Agent
    from lumen_models.agent_team import AgentTeam, AgentTeamMember
    from lumen_models.agent_team_run import AgentRun
    from lumen_models.chat import Conversation, Message

    try:
        if run_ids:
            db.query(Message).filter(Message.run_id.in_(run_ids)).delete(
                synchronize_session=False
            )
        if conv_id:
            db.query(Conversation).filter(
                Conversation.id == conv_id
            ).update({Conversation.last_run_id: None}, synchronize_session=False)
        if run_ids:
            db.query(AgentRun).filter(AgentRun.id.in_(run_ids)).delete(
                synchronize_session=False
            )
        if conv_id:
            db.query(Conversation).filter(
                Conversation.id == conv_id
            ).delete(synchronesize_session=False)
        if team_id:
            db.query(AgentTeamMember).filter(
                AgentTeamMember.team_id == team_id
            ).delete(synchronesize_session=False)
            db.query(AgentTeam).filter(AgentTeam.id == team_id).delete(
                synchronize_session=False
            )
        if agent_id:
            db.query(Agent).filter(Agent.id == agent_id).delete(
                synchronize_session=False
            )
        db.commit()
    except Exception:
        db.rollback()


def _db_now():
    """读 MySQL 的 ``NOW()`` —— DB 时间戳的时钟。

    ``agent_team_runs.updated_at`` 是 MySQL 的 ``NOW()`` 写的(server
    时区,本项目是 UTC),而 Python 的 ``datetime.now()`` 是本地时区 ——
    两者差 8 小时。测试要回拨时间戳,必须用 DB 的时钟,否则回拨的
    "45 分钟前"在 DB 看来是"8 小时后"。
    """
    from lumen_core.database import SessionLocal

    db = SessionLocal()
    try:
        from sqlalchemy import text

        return db.execute(text("SELECT NOW()")).scalar()
    finally:
        db.close()


def _read(run_id: int) -> Dict[str, Any]:
    """新 session 读一条 run 行(避开 identity map 的旧值)。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        if run is None:
            return {}
        return {
            "status": run.status,
            "error_message": run.error_message,
            "updated_at": run.updated_at,
            "created_at": run.created_at,
        }
    finally:
        db.close()


def _reap(older_than_minutes: int = 30) -> List[int]:
    from lumen_core.database import SessionLocal
    from lumen_services.agents.run_reaper import reap_stale_runs

    db = SessionLocal()
    try:
        return reap_stale_runs(db, older_than_minutes)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------

def test_stale的running_run被收敛成failed(run_env):
    """核心用例:进程死了 → run 卡在 running → reaper 收敛掉。"""
    old = _db_now() - timedelta(minutes=45)
    run_id = run_env["make_run"](updated_at=old, created_at=old)

    reaped = _reap(30)

    assert run_id in reaped
    row = _read(run_id)
    assert row["status"] == "failed"
    assert row["error_message"]
    assert "回收" in row["error_message"]


def test_新鲜的running_run不被收敛(run_env):
    """正在跑的 run 心跳是新鲜的 → 绝不能被误杀。"""
    run_id = run_env["make_run"](updated_at=_db_now())

    _reap(30)

    row = _read(run_id)
    assert row["status"] == "running"
    assert row["error_message"] is None


def test_等审批的run不被收敛(run_env):
    """``awaiting_*`` 是在等人,不是卡死 —— 哪怕等了一整天也不动。"""
    from lumen_models.agent_team_run import AgentRunStatus

    old = _db_now() - timedelta(minutes=600)
    run_id = run_env["make_run"](
        status=AgentRunStatus.AWAITING_PLAN, updated_at=old, created_at=old
    )

    _reap(30)

    assert _read(run_id)["status"] == AgentRunStatus.AWAITING_PLAN


def test_终态run不被收敛(run_env):
    """已完成的 run 不该被 reaper 改成 failed。"""
    from lumen_models.agent_team_run import AgentRunStatus

    old = _db_now() - timedelta(minutes=600)
    run_id = run_env["make_run"](
        status=AgentRunStatus.COMPLETED, updated_at=old, created_at=old
    )

    _reap(30)

    assert _read(run_id)["status"] == AgentRunStatus.COMPLETED


def test_从未开始执行和执行中失联的文案不同(run_env):
    """两种成因完全不同,排查时能一眼看出来。"""
    old = _db_now() - timedelta(minutes=45)
    # 从未开始执行:建完之后一个字节都没动过(created_at == updated_at)
    never = run_env["make_run"](updated_at=old, created_at=old)
    # 执行到一半失联:updated_at 被推过(created_at != updated_at)
    stuck = run_env["make_run"](
        updated_at=old, created_at=old - timedelta(minutes=5)
    )

    _reap(30)

    never_msg = _read(never)["error_message"] or ""
    stuck_msg = _read(stuck)["error_message"] or ""
    assert "从未开始执行" in never_msg
    assert "长时间无活动" in stuck_msg
    assert never_msg != stuck_msg


def test_阈值为0时是no_op(run_env):
    """``AGENT_TEAM_RUN_STALE_MINUTES=0`` → 关闭回收(只留心跳)。"""
    old = _db_now() - timedelta(minutes=600)
    run_id = run_env["make_run"](updated_at=old, created_at=old)

    assert _reap(0) == []
    assert _read(run_id)["status"] == "running"


def test_touch_run推进updated_at(run_env):
    """心跳是 reaper 的地基 —— 心跳坏了,正在跑的 run 会被误杀。"""
    run_id = run_env["make_run"](updated_at=_db_now() - timedelta(minutes=5))

    from lumen_services.agents.run_reaper import touch_run

    before = _read(run_id)["updated_at"]
    assert touch_run(run_id) is True
    after = _read(run_id)["updated_at"]
    assert after > before


def test_touch_run不影响非running的run(run_env):
    """等审批的 run 不该被心跳推 ``updated_at``(推了会让它看起来还活着)。"""
    from lumen_models.agent_team_run import AgentRunStatus
    from lumen_services.agents.run_reaper import touch_run

    run_id = run_env["make_run"](status=AgentRunStatus.AWAITING_RESULT)

    assert touch_run(run_id) is False


def test_reaper_loop跑一轮就收敛(run_env):
    """后台循环(``run_reaper_loop``)真的会扫 —— 端到端跑一次。"""
    import asyncio

    from lumen_services.agents.run_reaper import run_reaper_loop

    old = _db_now() - timedelta(minutes=45)
    run_id = run_env["make_run"](updated_at=old, created_at=old)

    async def _run() -> None:
        shutdown = asyncio.Event()
        task = asyncio.create_task(
            run_reaper_loop(shutdown, interval=0.2)
        )
        # 等两轮扫描(第一轮要等一个 interval)
        await asyncio.sleep(0.8)
        shutdown.set()
        await asyncio.wait_for(task, timeout=5.0)

    asyncio.run(_run())

    assert _read(run_id)["status"] == "failed"
