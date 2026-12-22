"""Agent 团队 run 的**用户级**隔离回归测试(2026-12-22 隔离审查)。

**漏洞**:``TeamRunner`` 的 ``get_run`` / ``list_runs`` 只按 ``tenant_id``
过滤。run 记录里存着**发起人的会话内容** —— ``messages`` /
``final_answer`` / 审批历史(谁批准了什么)。同租户的另一个用户只要拿到
``run_id``,就能:

1. ``GET /agent-teams/{tid}/runs/{rid}`` → 读到别人的 final_answer;
2. ``POST .../resume`` → 替别人做 HiTL 审批决策;
3. ``GET .../stream`` → 订阅别人的执行流;
4. run 列表 → 看到整个租户的运行记录。

修法:``get_run`` / ``list_runs`` 补 ``user_id`` 过滤,超管保留租户级视图。

⚠️ **刻意不覆盖** ``find_by_client_run_id``:幂等键的查找必须是租户级的
—— 查到别人用过的 key 时要由 ``_assert_idempotency_replayable`` 抛 409,
而不是当成"不存在"去 INSERT(那会撞唯一索引变成 500)。
"""
from __future__ import annotations

import os
import sys
import uuid
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

# Transitive SQLAlchemy imports —— FK 目标要注册进 Base.metadata。
from lumen_models.external_app import ExternalApp, ExternalVisitor  # noqa: F401


PASSWORD = "runscope-pass-123"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def run_env(tmp_user):
    """建一套 run 隔离测试需要的最小环境。

    yield 的 dict 里有:
      - ``team_id``   —— 租户 1 下的团队
      - ``user_a``    —— run 的发起人(普通用户)
      - ``user_b``    —— 同租户的另一个普通用户(攻击者)
      - ``make_runner(user_id, is_superuser=False)``
    """
    from lumen_core.database import SessionLocal
    from lumen_core.security import get_password_hash
    from lumen_models.agent import Agent
    from lumen_models.agent_team import AgentTeam
    from lumen_models.user import User

    db = SessionLocal()
    agent = team = user_b = None
    created_runs: List[int] = []
    created_convs: List[int] = []
    try:
        suffix = uuid.uuid4().hex[:8]
        agent = Agent(
            name=f"runscope-agent-{suffix}", description="run scope test",
            prompt_template="You are a test agent.", model_name="qwen2.5:0.5b",
            tenant_id=tmp_user.tenant_id, is_active=True,
        )
        db.add(agent)
        db.commit()
        db.refresh(agent)

        team = AgentTeam(
            name=f"runscope-team-{suffix}", description="run scope test team",
            manager_agent_id=agent.id, tenant_id=tmp_user.tenant_id,
            is_active=True, route_policy="manager_decides",
        )
        db.add(team)
        db.commit()
        db.refresh(team)

        user_b = User(
            username=f"runscope-user-b-{suffix}",
            email=f"runscope_b_{suffix}@test.local",
            hashed_password=get_password_hash(PASSWORD),
            tenant_id=tmp_user.tenant_id,
            is_active=True,
            is_superuser=False,
        )
        db.add(user_b)
        db.commit()
        db.refresh(user_b)

        def make_runner(user_id: int, is_superuser: bool = False):
            """造一个绑定指定用户的 TeamRunner(独立 session)。"""
            from lumen_services.agents.runner import TeamRunner

            session = SessionLocal()
            return (
                TeamRunner(
                    session, tmp_user.tenant_id, user_id,
                    is_superuser=is_superuser,
                ),
                session,
            )

        yield {
            "team_id": team.id,
            "user_a": tmp_user.id,
            "user_b": user_b.id,
            "tenant_id": tmp_user.tenant_id,
            "make_runner": make_runner,
            "created_runs": created_runs,
            "created_convs": created_convs,
        }
    finally:
        _cleanup(db, team.id if team else None, agent.id if agent else None,
                 user_b.id if user_b else None, created_runs, created_convs)
        db.close()


def _cleanup(
    db,
    team_id: Optional[int],
    agent_id: Optional[int],
    user_b_id: Optional[int],
    run_ids: List[int],
    conv_ids: List[int],
) -> None:
    """按 FK 依赖顺序删干净(messages ← runs ← conversations ← teams)。

    ``conversations.last_run_id`` 是指向 ``agent_team_runs.id`` 的 FK ——
    **必须先把它置空,再删 run**。清理失败必须炸出来,不能静默吞掉
    (否则 dev DB 被测试残留污染,还没人知道)。
    """
    from lumen_models.agent import Agent
    from lumen_models.agent_team import AgentTeam, AgentTeamMember
    from lumen_models.agent_team_run import AgentRun
    from lumen_models.chat import Conversation, Message
    from lumen_models.user import User

    try:
        if run_ids:
            db.query(Message).filter(Message.run_id.in_(run_ids)).delete(
                synchronize_session=False
            )
            db.query(Conversation).filter(
                Conversation.last_run_id.in_(run_ids)
            ).update({Conversation.last_run_id: None}, synchronize_session=False)
            db.query(AgentRun).filter(AgentRun.id.in_(run_ids)).delete(
                synchronize_session=False
            )
        if conv_ids:
            db.query(Message).filter(
                Message.conversation_id.in_(conv_ids)
            ).delete(synchronize_session=False)
            db.query(Conversation).filter(
                Conversation.id.in_(conv_ids)
            ).delete(synchronize_session=False)
        if team_id:
            db.query(AgentTeamMember).filter(
                AgentTeamMember.team_id == team_id
            ).delete(synchronize_session=False)
            db.query(AgentTeam).filter(AgentTeam.id == team_id).delete(
                synchronize_session=False
            )
        if agent_id:
            db.query(Agent).filter(Agent.id == agent_id).delete(
                synchronize_session=False
            )
        if user_b_id:
            db.query(User).filter(User.id == user_b_id).delete(
                synchronize_session=False
            )
        db.commit()
    except Exception:
        db.rollback()
        raise


def _track(env: Dict[str, Any], result) -> None:
    """把新建的 run / conversation 记下来,teardown 时删。"""
    env["created_runs"].append(result.run.id)
    if result.run.conversation_id:
        env["created_convs"].append(result.run.conversation_id)


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------

def test_发起人能看到自己的run(run_env):
    """正向对照:自己的 run 当然要能取到(别把归属校验写过头)。"""
    from lumen_services.agents.runner import TeamRunner  # noqa: F401

    runner_a, session = run_env["make_runner"](run_env["user_a"])
    try:
        result = runner_a.start_idempotent(
            team_id=run_env["team_id"], message="A 的提问",
        )
        _track(run_env, result)
        got = runner_a.get_run(result.run.id, team_id=run_env["team_id"])
        assert got.id == result.run.id
    finally:
        session.close()


def test_另一个用户取不到别人的run(run_env):
    """核心回归:同租户的另一个用户拿别人的 run_id → RunNotFoundError。"""
    from lumen_services.agents.runner import RunNotFoundError

    runner_a, session_a = run_env["make_runner"](run_env["user_a"])
    runner_b, session_b = run_env["make_runner"](run_env["user_b"])
    try:
        result = runner_a.start_idempotent(
            team_id=run_env["team_id"], message="A 的私密提问",
        )
        _track(run_env, result)

        with pytest.raises(RunNotFoundError):
            runner_b.get_run(result.run.id, team_id=run_env["team_id"])
    finally:
        session_a.close()
        session_b.close()


def test_列表只返回自己的run(run_env):
    """run 列表按用户收窄 —— 租户内共享会让别人的 prompt / 回答可见。"""
    runner_a, session_a = run_env["make_runner"](run_env["user_a"])
    runner_b, session_b = run_env["make_runner"](run_env["user_b"])
    try:
        result = runner_a.start_idempotent(
            team_id=run_env["team_id"], message="A 的私密提问",
        )
        _track(run_env, result)

        rows_a, total_a = runner_a.list_runs(run_env["team_id"])
        rows_b, total_b = runner_b.list_runs(run_env["team_id"])
        assert result.run.id in {r.id for r in rows_a}
        assert result.run.id not in {r.id for r in rows_b}
        assert total_b == 0
    finally:
        session_a.close()
        session_b.close()


def test_超管保留租户级视图(run_env):
    """超管排障 / 审计需要看到全租户的 run。"""
    runner_a, session_a = run_env["make_runner"](run_env["user_a"])
    runner_admin, session_admin = run_env["make_runner"](
        run_env["user_a"], is_superuser=True,
    )
    try:
        result = runner_a.start_idempotent(
            team_id=run_env["team_id"], message="A 的私密提问",
        )
        _track(run_env, result)

        rows, _total = runner_admin.list_runs(run_env["team_id"])
        assert result.run.id in {r.id for r in rows}
        got = runner_admin.get_run(result.run.id, team_id=run_env["team_id"])
        assert got.id == result.run.id
    finally:
        session_a.close()
        session_admin.close()


def test_幂等键查找仍是租户级(run_env):
    """回归护栏:``find_by_client_run_id`` **不能**按用户过滤。

    一旦过滤了,另一个用户复用同一个 key 会走"没查到 → 去 INSERT"的路,
    撞唯一索引 ``uq_run_tenant_client_run_id`` → 500(而不是干净的 409)。
    """
    from lumen_services.agents.runner import RunStateError

    runner_a, session_a = run_env["make_runner"](run_env["user_a"])
    runner_b, session_b = run_env["make_runner"](run_env["user_b"])
    try:
        key = f"runscope-{uuid.uuid4().hex[:8]}"
        first = runner_a.start_idempotent(
            team_id=run_env["team_id"], message="hello", client_run_id=key,
        )
        _track(run_env, first)

        # B 用同一个 key → 必须查到 A 那条(run 是租户级的查找)
        found = runner_b.find_by_client_run_id(key)
        assert found is not None, "幂等键查找被错误地按用户过滤了"
        assert found.id == first.run.id

        # 并且 start_idempotent 要给出干净的 409,而不是 500
        with pytest.raises(RunStateError):
            runner_b.start_idempotent(
                team_id=run_env["team_id"], message="hello", client_run_id=key,
            )
    finally:
        session_a.close()
        session_b.close()
