"""跨进程执行闸门(MySQL CAS 租约)的回归测试(评审 新发现①)。

进程内的 ``threading.Lock`` 只挡得住**同一个 uvicorn worker 进程内**的
并发;多 worker / 多副本部署时,两个进程可以同时执行同一个 run ——
同一个 ``thread_id`` → checkpoint 互相覆盖 + 重复写 message + 重复落终态。

这里用 MySQL 的 ``agent_team_runs.exec_owner`` 列做一行 UPDATE 的 CAS
把这条缝补上。这些用例把契约钉死:

  - 同一个 run 只能被一个 owner 拿到租约;
  - 同一个 owner 重复拿是成功的(续期语义,不是"重复执行");
  - 释放之后别人能拿到;
  - 只释放**自己**的租约(不能把别人的清掉);
  - 只有 ``running`` 的 run 能拿租约 —— 终态 / 等审批的 run 拿不到
    (等审批的 run 没人执行,租约必须空着,否则 resume 之后续跑不了)。
"""
import os
import sys
import uuid
from typing import List

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

# Transitive SQLAlchemy imports — FK 目标要注册进 Base.metadata。
from lumen_models.external_app import ExternalApp, ExternalVisitor  # noqa: F401


@pytest.fixture
def run_env(tmp_user):
    """建一条最小可用的 run 依赖链 + 一个造 run 的工厂。"""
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
            name=f"gate-agent-{suffix}", description="exec gate test",
            prompt_template="You are a test agent.", model_name="qwen2.5:0.5b",
            tenant_id=tmp_user.tenant_id, is_active=True,
        )
        db.add(agent)
        db.commit()
        db.refresh(agent)

        team = AgentTeam(
            name=f"gate-team-{suffix}", description="exec gate test team",
            manager_agent_id=agent.id, tenant_id=tmp_user.tenant_id,
            is_active=True, route_policy="manager_decides",
        )
        db.add(team)
        db.commit()
        db.refresh(team)

        conv = Conversation(
            title="exec gate conv", user_id=tmp_user.id,
            tenant_id=tmp_user.tenant_id, team_id=team.id,
        )
        db.add(conv)
        db.commit()
        db.refresh(conv)

        def make_run(status: str = AgentRunStatus.RUNNING) -> int:
            run = AgentRun(
                team_id=team.id,
                conversation_id=conv.id,
                user_id=tmp_user.id,
                tenant_id=tmp_user.tenant_id,
                thread_id=f"gate-thread-{suffix}-{uuid.uuid4().hex[:6]}",
                checkpoint_ns="",
                status=status,
            )
            db.add(run)
            db.commit()
            db.refresh(run)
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
    """按 FK 依赖顺序删干净。"""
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
            ).delete(synchronize_session=False)
        if team_id:
            db.query(AgentTeamMember).filter(
                AgentTeamMember.team_id == team_id
            ).delete(synchronize_session=False)
            db.query(AgentTeam).filter(
                AgentTeam.id == team_id
            ).delete(synchronize_session=False)
        if agent_id:
            db.query(Agent).filter(
                Agent.id == agent_id
            ).delete(synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
        raise


def _owner(db, run_id: int):
    """读当前租约持有者(测试断言用)。"""
    from lumen_models.agent_team_run import AgentRun

    db.expire_all()
    run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
    return run.exec_owner if run else None


# ---------------------------------------------------------------------------
# 契约
# ---------------------------------------------------------------------------

def test_同一个run只能被一个owner拿到租约(run_env):
    """核心契约:第二个 owner 拿不到 —— 这就是跨进程的那道闸门。"""
    from lumen_core.database import SessionLocal
    from lumen_services.agents.exec_gate import acquire_exec_lease

    run_id = run_env["make_run"]()
    db = SessionLocal()
    try:
        assert acquire_exec_lease(db, run_id, "owner-A") is True
        assert acquire_exec_lease(db, run_id, "owner-B") is False
        assert _owner(db, run_id) == "owner-A"
    finally:
        db.close()


def test_同一个owner重复拿是成功的(run_env):
    """续期语义:同一个 owner 重复 CAS 不该失败(也不该重复执行)。"""
    from lumen_core.database import SessionLocal
    from lumen_services.agents.exec_gate import acquire_exec_lease

    run_id = run_env["make_run"]()
    db = SessionLocal()
    try:
        assert acquire_exec_lease(db, run_id, "owner-A") is True
        assert acquire_exec_lease(db, run_id, "owner-A") is True
        assert _owner(db, run_id) == "owner-A"
    finally:
        db.close()


def test_释放之后别人能拿到(run_env):
    """释放 → 租约回到"没人持有" → 别人能拿。"""
    from lumen_core.database import SessionLocal
    from lumen_services.agents.exec_gate import (
        acquire_exec_lease,
        release_exec_lease,
    )

    run_id = run_env["make_run"]()
    db = SessionLocal()
    try:
        assert acquire_exec_lease(db, run_id, "owner-A") is True
        assert release_exec_lease(db, run_id, "owner-A") is True
        assert _owner(db, run_id) is None
        assert acquire_exec_lease(db, run_id, "owner-B") is True
        assert _owner(db, run_id) == "owner-B"
    finally:
        db.close()


def test_只释放自己的租约(run_env):
    """B 不能把 A 的租约清掉 —— 否则 B 就能抢别人的执行权。"""
    from lumen_core.database import SessionLocal
    from lumen_services.agents.exec_gate import (
        acquire_exec_lease,
        release_exec_lease,
    )

    run_id = run_env["make_run"]()
    db = SessionLocal()
    try:
        assert acquire_exec_lease(db, run_id, "owner-A") is True
        assert release_exec_lease(db, run_id, "owner-B") is False
        assert _owner(db, run_id) == "owner-A"
    finally:
        db.close()


def test_终态run拿不到租约(run_env):
    """终态的 run 只回放,谁都不能"执行"它。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRunStatus
    from lumen_services.agents.exec_gate import acquire_exec_lease

    run_id = run_env["make_run"](status=AgentRunStatus.COMPLETED)
    db = SessionLocal()
    try:
        assert acquire_exec_lease(db, run_id, "owner-A") is False
        assert _owner(db, run_id) is None
    finally:
        db.close()


def test_等审批的run拿不到租约(run_env):
    """``awaiting_*`` 的 run 没人执行 —— 租约必须空着。

    否则用户 resume 之后重新订阅流时,新订阅者拿不到租约(409),
    这条 run 就永远续跑不了。
    """
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRunStatus
    from lumen_services.agents.exec_gate import acquire_exec_lease

    run_id = run_env["make_run"](status=AgentRunStatus.AWAITING_PLAN)
    db = SessionLocal()
    try:
        assert acquire_exec_lease(db, run_id, "owner-A") is False
        assert _owner(db, run_id) is None
    finally:
        db.close()


def test_新owner_token不重复(run_env):
    """每次执行的 owner token 必须唯一 —— 否则两个进程会撞成同一个。"""
    from lumen_services.agents.exec_gate import new_exec_owner

    tokens = {new_exec_owner() for _ in range(100)}
    assert len(tokens) == 100
    assert all(len(t) <= 64 for t in tokens), "exec_owner 列是 VARCHAR(64)"


def test_别人持有租约时runner拒绝执行(run_env, monkeypatch):
    """跨进程闸门在 **runner 层**就要挡住,不能只靠 API 层的预检。

    API 层(``GET /runs/{rid}/stream``)会先看一眼 ``exec_owner`` 是不是
    非空 —— 但那只是个"早点告诉前端"的优化。真正的闸门在 runner 里:
    别的进程拿着租约时,``runner.stream()`` 必须拒绝执行这条 run。

    （锁超时设成 0:等锁语义是"等第一个跑完再回放",跨进程场景下这里
    只需要证明"挡住",不需要真的等 60 秒。）
    """
    import asyncio

    from lumen_core.config import settings
    from lumen_core.database import SessionLocal
    from lumen_services.agents.exec_gate import acquire_exec_lease
    from lumen_services.agents.runner import RunBusyError, TeamRunner

    monkeypatch.setattr(settings, "AGENT_TEAM_RUN_LOCK_TIMEOUT", 0)

    run_id = run_env["make_run"]()
    db = SessionLocal()
    try:
        assert acquire_exec_lease(db, run_id, "other-process-token") is True
        runner = TeamRunner(
            db, run_env["tenant_id"], run_env["user_id"]
        )

        async def _drain():
            async for _event in runner.stream(run_id):
                pass

        with pytest.raises(RunBusyError):
            asyncio.run(_drain())
    finally:
        db.close()


def test_租约释放后runner可以执行(run_env, monkeypatch):
    """释放租约之后,同一条 run 又能拿到执行权(闸门不是一次性封死)。"""
    from lumen_core.database import SessionLocal
    from lumen_services.agents.exec_gate import (
        acquire_exec_lease,
        release_exec_lease,
    )

    run_id = run_env["make_run"]()
    db = SessionLocal()
    try:
        assert acquire_exec_lease(db, run_id, "owner-A") is True
        assert release_exec_lease(db, run_id, "owner-A") is True
        assert acquire_exec_lease(db, run_id, "owner-B") is True
    finally:
        db.close()
