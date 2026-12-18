"""幂等键的归属校验(``Idempotency-Key`` / ``client_run_id``)。

背景:``POST /runs`` 接受一个 ``Idempotency-Key`` 头,落库成
``AgentRun.client_run_id``。唯一索引
``uq_run_tenant_client_run_id (tenant_id, client_run_id)`` 保证**同一租户
内**同一个 key 只有一条 run —— 重放时直接返那条,不再建第二条。

问题:重放只比 ``team_id``,**不校验 ``user_id``**。同租户的另一个用户
复用 / 猜到别人的 key,就能直接拿到**别人**的 run 记录 —— 里面有
messages / final_answer / 审批历史(谁批准了什么)。这是跨用户的信息
泄露面。

这些用例把契约钉死:

  - 同一用户 + 同一 key → 幂等重放,返回**同一条** run(老行为不变)
  - **同一用户 + 同一 key + 同一团队** → 409(不是 403 / 不是 500)
  - 另一个用户 + 同一 key → 409,不返回别人的 run
  - 另一个用户 + 同一 key + 另一个团队 → 409
  - 另一个用户 + **新** key → 正常建新 run(幂等不该挡住正常并发)
"""
import os
import sys
import uuid
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

# Transitive SQLAlchemy imports — FK 目标要注册进 Base.metadata。
from lumen_models.external_app import ExternalApp, ExternalVisitor  # noqa: F401


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def idem_env(tmp_user):
    """建一套幂等测试需要的最小环境。

    yield 的 dict 里有:
      - ``team_id``      —— 租户 1 下的团队
      - ``other_team_id`` —— 另一个团队(测"换团队"那条)
      - ``user_a`` / ``user_b`` —— 同租户的两个用户
      - ``make_runner(user_id)`` —— 造一个绑定该用户的 TeamRunner
    """
    from lumen_core.database import SessionLocal
    from lumen_core.security import get_password_hash
    from lumen_models.agent import Agent
    from lumen_models.agent_team import AgentTeam
    from lumen_models.user import User

    db = SessionLocal()
    agent = team = other_team = user_b = None
    created_runs: List[int] = []
    created_convs: List[int] = []
    try:
        suffix = uuid.uuid4().hex[:8]
        agent = Agent(
            name=f"idem-agent-{suffix}", description="idempotency test",
            prompt_template="You are a test agent.", model_name="qwen2.5:0.5b",
            tenant_id=tmp_user.tenant_id, is_active=True,
        )
        db.add(agent)
        db.commit()
        db.refresh(agent)

        team = AgentTeam(
            name=f"idem-team-{suffix}", description="idempotency test team",
            manager_agent_id=agent.id, tenant_id=tmp_user.tenant_id,
            is_active=True, route_policy="manager_decides",
        )
        other_team = AgentTeam(
            name=f"idem-team-other-{suffix}", description="idempotency test team 2",
            manager_agent_id=agent.id, tenant_id=tmp_user.tenant_id,
            is_active=True, route_policy="manager_decides",
        )
        db.add_all([team, other_team])
        db.commit()
        db.refresh(team)
        db.refresh(other_team)

        user_b = User(
            username=f"idem-user-b-{suffix}",
            email=f"idem_b_{suffix}@test.local",
            hashed_password=get_password_hash("x"),
            tenant_id=tmp_user.tenant_id,
            is_active=True,
            is_superuser=True,
        )
        db.add(user_b)
        db.commit()
        db.refresh(user_b)

        def make_runner(user_id: int):
            """造一个绑定指定用户的 TeamRunner(独立 session)。"""
            from lumen_services.agents.runner import TeamRunner

            session = SessionLocal()
            return TeamRunner(session, tmp_user.tenant_id, user_id), session

        yield {
            "team_id": team.id,
            "other_team_id": other_team.id,
            "user_a": tmp_user.id,
            "user_b": user_b.id,
            "tenant_id": tmp_user.tenant_id,
            "make_runner": make_runner,
            "created_runs": created_runs,
            "created_convs": created_convs,
        }
    finally:
        _cleanup(db, team.id if team else None,
                 other_team.id if other_team else None,
                 agent.id if agent else None,
                 user_b.id if user_b else None,
                 created_runs, created_convs)
        db.close()


def _cleanup(
    db,
    team_id: Optional[int],
    other_team_id: Optional[int],
    agent_id: Optional[int],
    user_b_id: Optional[int],
    run_ids: List[int],
    conv_ids: List[int],
) -> None:
    """按 FK 依赖顺序删干净(messages ← runs ← conversations ← teams)。

    ``conversations.last_run_id`` 是指向 ``agent_team_runs.id`` 的 FK ——
    **必须先把它置空,再删 run**。反过来删会撞 FK,整个 cleanup 事务
    rollback,dev DB 里就留下一堆孤儿行(测试 fixture 污染 dev DB 的经典
    形态,见 MEMORY.md)。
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
        # 先解掉 conversations → runs 的反向引用
        if run_ids:
            db.query(Conversation).filter(
                Conversation.last_run_id.in_(run_ids)
            ).update({Conversation.last_run_id: None}, synchronize_session=False)
        if run_ids:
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
        for tid in (team_id, other_team_id):
            if tid:
                db.query(AgentTeamMember).filter(
                    AgentTeamMember.team_id == tid
                ).delete(synchronize_session=False)
                db.query(AgentTeam).filter(AgentTeam.id == tid).delete(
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
        # 清理失败必须炸出来 —— 静默吞掉的话,dev DB 会被测试残留污染,
        # 而且没人知道(同 ``test_run_reaper.py``:2026-12-18 那次
        # ``synchronesize_session`` 拼写错误被这里吞掉了两天)。
        raise


def _track(env: Dict[str, Any], result) -> None:
    """把新建的 run / conversation 记下来,teardown 时删。"""
    env["created_runs"].append(result.run.id)
    if result.run.conversation_id:
        env["created_convs"].append(result.run.conversation_id)


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------

def test_同一用户同一key是幂等重放(idem_env):
    """老行为不能被改:同一个用户重发同一个 key → 返同一条 run。"""
    runner, session = idem_env["make_runner"](idem_env["user_a"])
    try:
        key = f"idem-{uuid.uuid4().hex[:8]}"
        first = runner.start_idempotent(
            team_id=idem_env["team_id"],
            message="hello",
            client_run_id=key,
        )
        _track(idem_env, first)
        assert first.replayed is False

        second = runner.start_idempotent(
            team_id=idem_env["team_id"],
            message="hello",
            client_run_id=key,
        )
        assert second.replayed is True
        assert second.run.id == first.run.id
    finally:
        session.close()


def test_另一个用户复用同一个key被拒(idem_env):
    """核心回归:同租户的另一个用户不能拿别人的 run(409)。"""
    from lumen_services.agents.runner import RunStateError

    runner_a, session_a = idem_env["make_runner"](idem_env["user_a"])
    runner_b, session_b = idem_env["make_runner"](idem_env["user_b"])
    try:
        key = f"idem-{uuid.uuid4().hex[:8]}"
        first = runner_a.start_idempotent(
            team_id=idem_env["team_id"],
            message="hello from A",
            client_run_id=key,
        )
        _track(idem_env, first)

        with pytest.raises(RunStateError) as exc:
            runner_b.start_idempotent(
                team_id=idem_env["team_id"],
                message="hello from B",
                client_run_id=key,
            )
        assert exc.value.status_code == 409
        # 不能把别人的 user_id / run 内容带出来
        assert "另一个用户" in str(exc.value)
    finally:
        session_a.close()
        session_b.close()


def test_另一个用户换团队也复用同一个key同样被拒(idem_env):
    """换团队 + 换用户 → 一样 409(团队归属先判)。"""
    from lumen_services.agents.runner import RunStateError

    runner_a, session_a = idem_env["make_runner"](idem_env["user_a"])
    runner_b, session_b = idem_env["make_runner"](idem_env["user_b"])
    try:
        key = f"idem-{uuid.uuid4().hex[:8]}"
        first = runner_a.start_idempotent(
            team_id=idem_env["team_id"],
            message="hello from A",
            client_run_id=key,
        )
        _track(idem_env, first)

        with pytest.raises(RunStateError) as exc:
            runner_b.start_idempotent(
                team_id=idem_env["other_team_id"],
                message="hello from B",
                client_run_id=key,
            )
        assert exc.value.status_code == 409
    finally:
        session_a.close()
        session_b.close()


def test_另一个用户用新key能正常建run(idem_env):
    """幂等校验不能误伤正常路径 —— 换 key 就该正常建。"""
    runner_b, session_b = idem_env["make_runner"](idem_env["user_b"])
    try:
        result = runner_b.start_idempotent(
            team_id=idem_env["team_id"],
            message="hello from B",
            client_run_id=f"idem-{uuid.uuid4().hex[:8]}",
        )
        _track(idem_env, result)
        assert result.replayed is False
        assert result.run.user_id == idem_env["user_b"]
    finally:
        session_b.close()


def test_被拒的重放不留下第二条run(idem_env):
    """409 之后不能凭空多出一条 run(更不能多出一条空对话)。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun
    from lumen_services.agents.runner import RunStateError

    runner_a, session_a = idem_env["make_runner"](idem_env["user_a"])
    runner_b, session_b = idem_env["make_runner"](idem_env["user_b"])
    try:
        key = f"idem-{uuid.uuid4().hex[:8]}"
        first = runner_a.start_idempotent(
            team_id=idem_env["team_id"],
            message="hello from A",
            client_run_id=key,
        )
        _track(idem_env, first)

        with pytest.raises(RunStateError):
            runner_b.start_idempotent(
                team_id=idem_env["team_id"],
                message="hello from B",
                client_run_id=key,
            )
    finally:
        session_a.close()
        session_b.close()

    db = SessionLocal()
    try:
        rows = db.query(AgentRun).filter(
            AgentRun.client_run_id == key
        ).all()
        assert len(rows) == 1, f"期望 1 条 run,实际 {len(rows)}"
        assert rows[0].user_id == idem_env["user_a"]
    finally:
        db.close()
