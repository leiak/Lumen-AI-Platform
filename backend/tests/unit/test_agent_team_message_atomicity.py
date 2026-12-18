"""消息写入与 run 状态更新的原子性(评审 中-8 根因修复)。

**修复前** —— ``state_graph.persist`` 节点自己 commit assistant message,
run 的终态在**另一个**事务里写(``TeamRunner._finalize_run``)。两次提交
之间进程一挂、或者收尾那步抛异常,就留下半截状态:

    对话里有 assistant message,但 run 还写着 running / failed。

**修复后** —— 托管 run 的图只 flush 不 commit,assistant message 跟 run
终态在**同一个事务**里提交。

这里把四条契约钉死:

  - 托管模式(``defer_commit=True``)下 persist 节点**不提交** —— 消息
    对别的 session 不可见;
  - legacy 模式(没有 run 记录的 ``/chat`` 老路径)照旧自己 commit ——
    老接口行为不变;
  - 崩溃恢复路径(``_mark_completed``)会补写缺失的 assistant message ——
    保证「run 说 completed ⇒ 对话里一定有回答」;
  - 补写是幂等的(恢复路径可能被两个订阅者同时触发)。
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
    """建一条最小可用的 run 依赖链(team / agent / conversation / run)。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent import Agent
    from lumen_models.agent_team import AgentTeam
    from lumen_models.agent_team_run import AgentRun
    from lumen_models.chat import Conversation

    db = SessionLocal()
    agent = team = conv = None
    created: List[int] = []
    try:
        suffix = uuid.uuid4().hex[:8]
        agent = Agent(
            name=f"atomic-agent-{suffix}", description="atomicity test",
            prompt_template="You are a test agent.", model_name="qwen2.5:0.5b",
            tenant_id=tmp_user.tenant_id, is_active=True,
        )
        db.add(agent)
        db.commit()
        db.refresh(agent)

        team = AgentTeam(
            name=f"atomic-team-{suffix}", description="atomicity test team",
            manager_agent_id=agent.id, tenant_id=tmp_user.tenant_id,
            is_active=True, route_policy="manager_decides",
        )
        db.add(team)
        db.commit()
        db.refresh(team)

        conv = Conversation(
            title="atomicity conv", user_id=tmp_user.id,
            tenant_id=tmp_user.tenant_id, team_id=team.id,
        )
        db.add(conv)
        db.commit()
        db.refresh(conv)

        run = AgentRun(
            team_id=team.id,
            conversation_id=conv.id,
            user_id=tmp_user.id,
            tenant_id=tmp_user.tenant_id,
            thread_id=f"atomic-thread-{suffix}-{uuid.uuid4().hex[:6]}",
            checkpoint_ns="",
            status="running",
        )
        db.add(run)
        db.commit()
        db.refresh(run)
        created.append(run.id)

        yield {
            "team_id": team.id,
            "agent_id": agent.id,
            "conversation_id": conv.id,
            "run_id": run.id,
            "user_id": tmp_user.id,
            "tenant_id": tmp_user.tenant_id,
        }
    finally:
        _cleanup(
            db, team.id if team else None, conv.id if conv else None,
            agent.id if agent else None, created,
        )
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
            db.query(Agent).filter(Agent.id == agent_id).delete(
                synchronize_session=False
            )
        db.commit()
    except Exception:
        db.rollback()
        raise


def _state(run_env, final_answer: str = "最终答案") -> dict:
    """拼一份能直接喂给 ``persist`` 节点的 state。"""
    return {
        "conversation": {"id": run_env["conversation_id"]},
        "worker_outputs": [{
            "member_id": 1,
            "agent_id": run_env["agent_id"],
            "agent_name": "worker",
            "response": "worker 输出",
        }],
        "policy": "manager_decides",
        "manager_reasoning": "因为",
        "final_answer": final_answer,
        "run_id": run_env["run_id"],
    }


def _assistant_messages(session, run_id: int) -> List:
    from lumen_models.chat import Message

    return (
        session.query(Message)
        .filter(Message.run_id == run_id, Message.role == "assistant")
        .all()
    )


# ---------------------------------------------------------------------------
# persist 节点的提交边界
# ---------------------------------------------------------------------------

def test_托管模式下persist节点不提交(run_env):
    """托管 run:persist 只 flush —— 消息对别的 session 不可见。

    这就是"跟 run 终态同一事务"的前提:消息还没提交,run 也还没落
    终态,两者要么一起落、要么一起没。
    """
    from lumen_core.database import SessionLocal
    from lumen_services.agents.state_graph import persist

    db = SessionLocal()
    other = SessionLocal()
    try:
        config = {
            "configurable": {
                "db": db,
                "defer_commit": True,
            },
        }
        result = persist(_state(run_env), config)

        assert result["final_answer"] == "最终答案"
        # 写线程自己看得到(还在事务里)
        assert len(_assistant_messages(db, run_env["run_id"])) == 1
        # 别的 session 看不到 —— 没提交
        assert _assistant_messages(other, run_env["run_id"]) == []

        # 提交之后才可见
        db.commit()
        other.rollback()  # 结束旧快照,重新读
        assert len(_assistant_messages(other, run_env["run_id"])) == 1
    finally:
        db.close()
        other.close()


def test_legacy模式下persist节点照旧提交(run_env):
    """legacy ``/chat`` 路径没有 run 记录 → 没有"run 终态"要对齐。

    那条路径自己 commit(行为不变),否则请求级 session 一关,assistant
    message 就跟着回滚没了。
    """
    from lumen_core.database import SessionLocal
    from lumen_services.agents.state_graph import persist

    db = SessionLocal()
    other = SessionLocal()
    try:
        config = {"configurable": {"db": db}}
        persist(_state(run_env), config)

        assert len(_assistant_messages(other, run_env["run_id"])) == 1
    finally:
        db.close()
        other.close()


def test_托管run的图配置打开defer_commit(run_env):
    """托管 run 的图必须走"只 flush 不提交"那条路。

    这是上面两条之间的**接线**:``TeamRunner`` 负责把 ``defer_commit``
    打开,``state_graph.persist`` 负责照着做。少一环,assistant message
    就又变成独立事务了(中-8 的根因)。
    """
    from lumen_core.database import SessionLocal
    from lumen_services.agents.runner import TeamRunner

    db = SessionLocal()
    try:
        runner = TeamRunner(db, run_env["tenant_id"], run_env["user_id"])
        spec = {"thread_id": "thread-x", "checkpoint_ns": ""}
        config = runner._graph_config(spec, "trace-x", db)

        assert config["configurable"]["defer_commit"] is True
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 崩溃恢复路径
# ---------------------------------------------------------------------------

def test_恢复路径补写缺失的assistant_message(run_env):
    """进程在 persist(flush)与终态 commit 之间被 kill → 消息没落库。

    恢复路径会用 checkpoint 里的结果把 run 标成 completed —— 必须**同时**
    补写 assistant message,否则就是"run 说完成、对话里没回答"。
    """
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun
    from lumen_services.agents.runner import TeamRunner

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(
            AgentRun.id == run_env["run_id"]
        ).first()
        runner = TeamRunner(db, run_env["tenant_id"], run_env["user_id"])
        values = {
            "final_answer": "恢复出来的答案",
            "conversation_id": run_env["conversation_id"],
            "worker_outputs": [{
                "member_id": 1,
                "agent_id": run_env["agent_id"],
                "agent_name": "worker",
                "response": "worker 输出",
            }],
            "policy": "manager_decides",
            "manager_reasoning": "因为",
        }
        snapshot = runner._mark_completed(run, values, None)

        assert snapshot["status"] == "completed"
        db.expire_all()
        assert run.status == "completed"

        msgs = _assistant_messages(db, run_env["run_id"])
        assert len(msgs) == 1, "恢复路径必须补写 assistant message"
        assert msgs[0].content == "恢复出来的答案"
        assert msgs[0].run_id == run_env["run_id"]
    finally:
        db.close()


def test_恢复路径补写是幂等的(run_env):
    """恢复路径可能被两个订阅者同时触发 → 不能写出两条一样的消息。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun
    from lumen_services.agents.runner import TeamRunner

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(
            AgentRun.id == run_env["run_id"]
        ).first()
        runner = TeamRunner(db, run_env["tenant_id"], run_env["user_id"])
        values = {
            "final_answer": "恢复出来的答案",
            "conversation_id": run_env["conversation_id"],
            "worker_outputs": [],
            "policy": "manager_decides",
            "manager_reasoning": "因为",
        }
        runner._mark_completed(run, values, None)
        runner._mark_completed(run, values, None)

        assert len(_assistant_messages(db, run_env["run_id"])) == 1
    finally:
        db.close()


def test_恢复路径不重复写已有的assistant_message(run_env):
    """已经有 assistant message(正常路径写成功了)→ 恢复路径不动它。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun
    from lumen_services.agents.state_graph import write_assistant_message
    from lumen_services.agents.runner import TeamRunner

    db = SessionLocal()
    try:
        write_assistant_message(
            db,
            conversation_id=run_env["conversation_id"],
            final_answer="原来的答案",
            worker_outputs=[],
            policy="manager_decides",
            manager_reasoning="因为",
            run_id=run_env["run_id"],
            commit=True,
        )
        run = db.query(AgentRun).filter(
            AgentRun.id == run_env["run_id"]
        ).first()
        runner = TeamRunner(db, run_env["tenant_id"], run_env["user_id"])
        runner._mark_completed(
            run,
            {
                "final_answer": "恢复出来的答案",
                "conversation_id": run_env["conversation_id"],
                "worker_outputs": [],
                "policy": "manager_decides",
                "manager_reasoning": "因为",
            },
            None,
        )

        msgs = _assistant_messages(db, run_env["run_id"])
        assert len(msgs) == 1
        assert msgs[0].content == "原来的答案", "已有的消息不能被覆盖"
    finally:
        db.close()
