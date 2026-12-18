"""Integration tests for the M39/P2-5 ``/runs`` API surface.

覆盖 ``/agent-teams/{tid}/runs`` 这条新主路径:

  - POST /runs 建 run 记录(per-run thread_id)
  - GET /runs/{rid}/stream SSE 执行流(关 HiTL → 一次跑完)
  - HiTL:开中断 → interrupt 事件 → POST /resume 决策 → 重新订阅续跑
  - reject / retry_worker / 状态机错误 / 跨租户 IDOR
  - GET /runs/{rid}/checkpoints 时间旅行

**真 checkpointer**:这些测试打的是真的 PostgresSaver(LANGGRAPH_CHECKPOINT_ENABLED
才有),跟 CI 的 postgres service container 对齐。PG 不可用时整体 skip ——
不能因为环境缺 PG 就假装测试通过。
"""
import json
import os
import sys
import uuid
from datetime import datetime
from typing import List, Optional

import pytest
from fastapi.testclient import TestClient
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from tests.conftest import delete_fk_dependents  # noqa: E402

# Transitive SQLAlchemy imports — FK 目标要注册进 Base.metadata。
from lumen_models.external_app import ExternalApp, ExternalVisitor  # noqa: F401


def _parse_sse_events(text: str) -> List[dict]:
    """把 SSE 响应文本解析成 ``[{event, data}, ...]``。"""
    events: List[dict] = []
    cur_event: Optional[str] = None
    cur_data_lines: List[str] = []
    for line in text.splitlines():
        if line.startswith("event: "):
            if cur_event is not None and cur_data_lines:
                events.append({
                    "event": cur_event,
                    "data": json.loads("\n".join(cur_data_lines)),
                })
            cur_event = line[len("event: "):]
            cur_data_lines = []
        elif line.startswith("data: "):
            cur_data_lines.append(line[len("data: "):])
        elif line == "":
            if cur_event is not None and cur_data_lines:
                events.append({
                    "event": cur_event,
                    "data": json.loads("\n".join(cur_data_lines)),
                })
            cur_event = None
            cur_data_lines = []
    if cur_event is not None and cur_data_lines:
        events.append({
            "event": cur_event,
            "data": json.loads("\n".join(cur_data_lines)),
        })
    return events


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module", autouse=True)
def _require_checkpointer():
    """checkpointer 不可用就整份 skip(而不是让测试假绿)。"""
    from lumen_core.checkpointer import CheckpointerService
    from lumen_core.config import settings

    if not settings.LANGGRAPH_CHECKPOINT_ENABLED:
        pytest.skip("LANGGRAPH_CHECKPOINT_ENABLED=false — 跳过 checkpointer 测试")
    try:
        CheckpointerService.get()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"checkpointer 不可用: {exc}")


@pytest.fixture
def client():
    from lumen_main import app

    return TestClient(app)


@pytest.fixture
def auth_header(tmp_user):
    from lumen_services.auth_service import create_access_token

    token = create_access_token(
        data={"sub": tmp_user.username, "user_id": tmp_user.id}
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def team_setup():
    """建一个 team(manager + 2 worker),tenant=1。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent import Agent
    from lumen_models.agent_team import AgentTeam, AgentTeamMember

    db = SessionLocal()
    manager = worker_a = worker_b = team = ma = mb = None
    try:
        suffix = uuid.uuid4().hex[:8]
        manager = Agent(
            name=f"runs-mgr-{suffix}", description="manager",
            prompt_template="You manage.", model_name="qwen2.5:0.5b",
            tenant_id=1, is_active=True,
        )
        worker_a = Agent(
            name=f"runs-a-{suffix}", description="worker A",
            prompt_template="You are A.", model_name="qwen2.5:0.5b",
            tenant_id=1, is_active=True,
        )
        worker_b = Agent(
            name=f"runs-b-{suffix}", description="worker B",
            prompt_template="You are B.", model_name="qwen2.5:0.5b",
            tenant_id=1, is_active=True,
        )
        db.add_all([manager, worker_a, worker_b])
        db.commit()
        for a in (manager, worker_a, worker_b):
            db.refresh(a)

        team = AgentTeam(
            name=f"runs-team-{suffix}", description="runs test team",
            manager_agent_id=manager.id, tenant_id=1, is_active=True,
            route_policy="manager_decides",
        )
        db.add(team)
        db.commit()
        db.refresh(team)

        ma = AgentTeamMember(
            team_id=team.id, agent_id=worker_a.id, role="a", is_active=True,
        )
        mb = AgentTeamMember(
            team_id=team.id, agent_id=worker_b.id, role="b", is_active=True,
        )
        db.add_all([ma, mb])
        db.commit()
        for m in (ma, mb):
            db.refresh(m)

        yield {
            "team": team, "manager": manager,
            "worker_a": worker_a, "worker_b": worker_b,
            "member_a": ma, "member_b": mb,
        }
    finally:
        try:
            _cleanup(team.id, [manager.id, worker_a.id, worker_b.id])
        finally:
            db.close()


def _cleanup(team_id: int, agent_ids: Optional[List[int]] = None) -> None:
    """删掉测试产生的 run / conversation / member / team / agent。

    **删除顺序是被 FK 逼出来的,不能改**(:mod:`lumen_models.chat` +
    :mod:`lumen_models.agent_team_run` 之间有一个环):

    1. ``messages`` —— 两种 FK 都指外面(``run_id`` → agent_team_runs,
       ``conversation_id`` → conversations),先删干净;
    2. ``conversations.last_run_id`` **置 NULL** —— 这一列反指
       ``agent_team_runs.id``,不置 NULL 的话下一步删 run 会撞 MySQL 1451
       (Cannot delete or update a parent row);
    3. ``agent_team_runs``;
    4. ``conversations``;
    5. ``agent_team_routes`` / ``agent_team_members`` —— 都指
       ``agents.id`` 和 ``agent_teams.id``,必须在删 agent 前清掉;
    6. ``agent_teams``;
    7. ``agents`` —— manager / worker。

    异常**不再吞**:清理失败意味着这轮测试把垃圾写进了 dev DB,必须让
    测试红掉(而不是静默地把垃圾留在库里越堆越多)。

    PG 侧的 LangGraph checkpoint 按 ``thread_id`` 存,MySQL 删干净了它
    还在 —— 一并用 ``delete_thread`` 清掉。
    """
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team import (
        AgentTeam,
        AgentTeamMember,
        AgentTeamRoute,
    )
    from lumen_models.agent_team_run import AgentRun
    from lumen_models.chat import Conversation, Message

    db = SessionLocal()
    try:
        runs = db.query(AgentRun).filter(AgentRun.team_id == team_id).all()
        run_ids = [r.id for r in runs]
        conv_ids = {r.conversation_id for r in runs}
        thread_ids = [r.thread_id for r in runs if r.thread_id]
        agent_id_set = set(agent_ids or [])

        # 0. 先清**引用** conversations / messages / agents / agent_teams 的
        #    日志与附属表 —— 它们都有 FK 指向上面那些表,不先删的话删
        #    conversation / agent 会撞 MySQL 1451(Cannot delete or update
        #    a parent row),清理直接失败,垃圾就留在 dev DB 里了。
        delete_fk_dependents(
            db,
            conv_ids=conv_ids,
            run_ids=run_ids,
            agent_ids=agent_id_set,
            team_id=team_id,
        )

        # 1. messages
        if run_ids:
            db.query(Message).filter(Message.run_id.in_(run_ids)).delete(
                synchronize_session=False
            )
        if conv_ids:
            db.query(Message).filter(
                Message.conversation_id.in_(conv_ids)
            ).delete(synchronize_session=False)

        # 2. conversations.last_run_id 反指 agent_team_runs —— 必须先解引用
        if conv_ids:
            db.query(Conversation).filter(
                Conversation.id.in_(conv_ids)
            ).update(
                {Conversation.last_run_id: None}, synchronize_session=False
            )

        # 3. runs
        if run_ids:
            db.query(AgentRun).filter(AgentRun.id.in_(run_ids)).delete(
                synchronize_session=False
            )

        # 4. conversations
        if conv_ids:
            db.query(Conversation).filter(
                Conversation.id.in_(conv_ids)
            ).delete(synchronize_session=False)

        # 5. team 的附属表(agent_id / team_id 双向指向 agent 与 team)
        db.query(AgentTeamRoute).filter(
            AgentTeamRoute.team_id == team_id
        ).delete(synchronize_session=False)
        db.query(AgentTeamMember).filter(
            AgentTeamMember.team_id == team_id
        ).delete(synchronize_session=False)

        # 6. team
        db.query(AgentTeam).filter(AgentTeam.id == team_id).delete(
            synchronize_session=False
        )

        # 7. agents(manager / worker)
        #    先删两张从表(agent_tools / agent_knowledge_bases)—— 批量 delete
        #    绕过了 ORM 的 cascade="all, delete-orphan",不手动删会撞 FK。
        if agent_ids:
            from lumen_models.agent import (
                Agent,
                AgentKnowledgeBase,
                AgentTool,
            )

            ids = list(agent_ids)
            db.query(AgentTool).filter(AgentTool.agent_id.in_(ids)).delete(
                synchronize_session=False
            )
            db.query(AgentKnowledgeBase).filter(
                AgentKnowledgeBase.agent_id.in_(ids)
            ).delete(synchronize_session=False)
            db.query(Agent).filter(Agent.id.in_(ids)).delete(
                synchronize_session=False
            )

        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    _cleanup_checkpoints(thread_ids)


def _cleanup_checkpoints(thread_ids: List[str]) -> None:
    """删掉 PG 侧的 LangGraph checkpoint(按 thread_id)。

    MySQL 的 run 行删了不代表 PG 的 checkpoint 没了 —— 那是两套存储。
    PG 不可用时只记 warning(测试主体不依赖 PG 清理成功)。
    """
    if not thread_ids:
        return
    try:
        from lumen_core.checkpointer import CheckpointerService

        saver = CheckpointerService.get()
        for tid in thread_ids:
            saver.delete_thread(tid)
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: checkpoint cleanup failed for {thread_ids}: {exc}")


def _mock_llm(chosen_agent_ids):
    """patch 掉 ManagerDecider + AgentService,避免真调 LLM。"""
    decider = patch("lumen_services.agents.state_graph.ManagerDecider")
    service = patch("lumen_services.agents.state_graph.AgentService")
    d = decider.start()
    d.return_value.ask.return_value = MagicMock(
        chosen_agent_ids=chosen_agent_ids,
        reasoning="stub reasoning", aggregator_prompt=None,
    )
    s = service.start()
    s.return_value.chat.return_value = "stub answer"
    return decider, service


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_post_runs_建run并分配per_run_thread_id(client, auth_header, team_setup):
    """POST /runs 建 run 记录,thread_id 是 per-run 的(不是 per-conversation)。"""
    resp = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
        json={"message": "hello", "enable_hil": False},
        headers=auth_header,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["code"] == 200
    run = body["data"]
    assert run["status"] == "running"
    assert run["thread_id"].startswith(
        f"team-{team_setup['team'].id}-conv-"
    )
    assert run["thread_id"].endswith(f"-run-{run['id']}")
    # thread_id 里带 run id → 同对话的不同 run 不共用 checkpoint
    assert f"-run-{run['id']}" in run["thread_id"]


def test_run跑完后interrupt_payload被清空(client, auth_header, team_setup):
    """中-5:run 跑完后 ``interrupt_payload`` 必须清空。

    语义统一为"decision 只在 awaiting 期间有值"。之前跑完的 run 身上
    还挂着审批 payload(plan + proposed_workers + decision)→ 前端
    ``handleSelectRun`` 拿到非空的 ``interrupt_payload`` 就渲染审批
    面板,一个**已经跑完**的 run 又显示"等你审批"。

    decision 本身不丢 —— 挪进 ``msg_metadata`` 存档(审计要用)。
    """
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello"},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        # 第一次 stream → 停在 plan 中断(awaiting 时 payload 有值)
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/resume",
            json={"action": "approve"},
            headers=auth_header,
        )
        # 第二次 stream → 跑完
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        assert run.status == "completed"
        assert run.interrupt_payload is None, (
            f"跑完的 run 不该还挂着 interrupt_payload: {run.interrupt_payload}"
        )
        # decision 挪进 msg_metadata,没丢
        assert run.msg_metadata["decision"]["action"] == "approve"
    finally:
        db.close()


def test_run失败后interrupt_payload被清空(client, auth_header, team_setup):
    """中-5:run 失败后 ``interrupt_payload`` 同样要清。

    失败也是终态 —— 审批面板不该再出现。让 ``persist`` 节点抛异常来
    触发失败路径(worker 的异常被节点自己吞掉了,不会让整张图失败)。
    """
    decider, service = _mock_llm([team_setup["worker_a"].id])

    def _boom(state, config):
        raise RuntimeError("persist 故意炸")

    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello"},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/resume",
            json={"action": "approve"},
            headers=auth_header,
        )
        # 让 persist 节点抛异常 → 整张图失败 → run 落 failed
        with patch("lumen_services.agents.state_graph.persist", _boom):
            client.get(
                f"/api/v1/agent-teams/{team_setup['team'].id}"
                f"/runs/{run_id}/stream",
                headers=auth_header,
            )
    finally:
        decider.stop()
        service.stop()

    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        assert run.status == "failed", f"预期 failed,实际 {run.status}"
        assert run.interrupt_payload is None, (
            f"失败的 run 不该还挂着 interrupt_payload: {run.interrupt_payload}"
        )
    finally:
        db.close()


def test_run失败后不留孤儿user_message(client, auth_header, team_setup):
    """中-8:run 失败 → 那条"没有回答"的 user message 也要清掉。

    ``load_context`` 在图的**开头**就 commit 了 user message,
    ``persist`` 在图的**末尾**才 commit assistant message —— 两次独立
    的事务。中间失败(这里让 persist 抛异常)就会留下一条**没有回答**
    的 user message:会话列表里多出半截轮次,用户看着像"消息发出去了
    但没人理"。

    失败是终态 → 那条孤儿 message 一起清掉(跟状态落在同一事务里)。
    **用户输入没丢** —— 还在 run 的 ``msg_metadata`` 里。
    """
    decider, service = _mock_llm([team_setup["worker_a"].id])

    def _boom(state, config):
        raise RuntimeError("persist 故意炸")

    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello", "enable_hil": False},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        with patch("lumen_services.agents.state_graph.persist", _boom):
            client.get(
                f"/api/v1/agent-teams/{team_setup['team'].id}"
                f"/runs/{run_id}/stream",
                headers=auth_header,
            )
    finally:
        decider.stop()
        service.stop()

    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun
    from lumen_models.chat import Message

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        assert run.status == "failed", f"预期 failed,实际 {run.status}"
        assert run.error_message

        msgs = db.query(Message).filter(Message.run_id == run_id).all()
        assert msgs == [], (
            f"失败的 run 不该留下孤儿 message:{[(m.role, m.content) for m in msgs]}"
        )
        # 用户输入没丢 —— 在 run 的 msg_metadata 里。
        assert run.msg_metadata["request"]["user_message"] == "hello"
    finally:
        db.close()


def test_有assistant消息时孤儿清理不动user_message(
    client, auth_header, team_setup
):
    """中-8:assistant message 在 → user message 不是孤儿,不能删。

    那一轮其实写完了(失败发生在更后面的收尾步骤),删掉 user message
    反而会让对话少半截。
    """
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello", "enable_hil": False},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun
    from lumen_models.chat import Message
    from lumen_services.agents.run_cleanup import drop_orphan_user_message

    db = SessionLocal()
    try:
        before = db.query(Message).filter(Message.run_id == run_id).all()
        assert {m.role for m in before} == {"user", "assistant"}

        # 2026-12-18:清理逻辑搬到 ``lumen_services.agents.run_cleanup``
        # (runner 和兜底 reaper 共用),从实例方法变成模块级函数。
        drop_orphan_user_message(db, run_id)

        after = db.query(Message).filter(Message.run_id == run_id).all()
        assert {m.role for m in after} == {"user", "assistant"}, (
            "assistant 在的时候 user message 不能被当成孤儿删掉"
        )
    finally:
        db.close()


def test_post_runs_带幂等键重复提交返回同一条run(
    client, auth_header, team_setup, tmp_user
):
    """同一个 ``Idempotency-Key`` 重复提交 → 返回**同一条** run,不新建。

    触发场景:客户端超时重试。第一个请求其实已经在服务端建好了 run,
    只是响应没回来 → 客户端重发。如果服务端不认幂等键,就会留下
    **第二个 run + 第二条空对话**,而只有被 stream 的那个会有消息 ——
    另一条永远空转但污染会话列表。

    契约:
      - 第一次 → 201;
      - 第二次 → 200 + 响应头 ``Idempotent-Replay: true``;
      - run id / conversation id 完全一样。
    """
    key = f"idem-{uuid.uuid4().hex}"
    headers = {**auth_header, "Idempotency-Key": key}

    resp1 = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
        json={"message": "hello", "enable_hil": False},
        headers=headers,
    )
    assert resp1.status_code == 201, resp1.text
    run1 = resp1.json()["data"]

    resp2 = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
        json={"message": "hello", "enable_hil": False},
        headers=headers,
    )
    # 重放不是"新建" → 200 而不是 201
    assert resp2.status_code == 200, resp2.text
    assert resp2.headers.get("Idempotent-Replay") == "true"
    run2 = resp2.json()["data"]

    assert run2["id"] == run1["id"]
    assert run2["conversation_id"] == run1["conversation_id"]
    assert run2["thread_id"] == run1["thread_id"]

    # 库里只能有一条 run + 一条对话
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun
    from lumen_models.chat import Conversation

    db = SessionLocal()
    try:
        runs = db.query(AgentRun).filter(
            AgentRun.team_id == team_setup["team"].id,
            AgentRun.client_run_id == key,
        ).all()
        assert len(runs) == 1, f"幂等键重复建了 {len(runs)} 条 run"

        convs = db.query(Conversation).filter(
            Conversation.team_id == team_setup["team"].id,
            Conversation.user_id == tmp_user.id,
        ).all()
        # 只建了一条对话(重放没有再 resolve 一次)
        assert len(convs) == 1, f"幂等重放多建了对话:{len(convs)}"
    finally:
        db.close()


def test_post_runs_不带幂等键每次都新建run(client, auth_header, team_setup):
    """没带 ``Idempotency-Key`` → 老行为:每次都是新 run。"""
    resp1 = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
        json={"message": "hello", "enable_hil": False},
        headers=auth_header,
    )
    resp2 = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
        json={"message": "hello", "enable_hil": False},
        headers=auth_header,
    )
    assert resp1.status_code == 201, resp1.text
    assert resp2.status_code == 201, resp2.text
    assert resp1.json()["data"]["id"] != resp2.json()["data"]["id"]


def test_post_runs_幂等键超长返回400(client, auth_header, team_setup):
    """幂等键超过列宽(VARCHAR(128))→ 400,不是 DB 的 1062。"""
    resp = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
        json={"message": "hello", "enable_hil": False},
        headers={**auth_header, "Idempotency-Key": "x" * 200},
    )
    assert resp.status_code == 400, resp.text
    assert resp.status_code != 500, resp.text


def test_post_runs_幂等键跨团队复用返回409(client, auth_header, team_setup):
    """同一个幂等键被用到**别的团队** → 409(fail closed)。

    不 fail closed 的话,客户端拿 A 团队的 key 去建 B 团队的 run,服务端
    会把 A 团队那条 run 原样返回 —— 跨团队的数据泄漏。
    """
    from lumen_core.database import SessionLocal
    from lumen_models.agent import Agent
    from lumen_models.agent_team import AgentTeam

    db = SessionLocal()
    other_team_id = None
    other_agent_id = None
    try:
        suffix = uuid.uuid4().hex[:8]
        other_agent = Agent(
            name=f"idem-other-{suffix}", description="other",
            prompt_template="You manage.", model_name="qwen2.5:0.5b",
            tenant_id=1, is_active=True,
        )
        db.add(other_agent)
        db.commit()
        db.refresh(other_agent)

        other_team = AgentTeam(
            name=f"idem-other-team-{suffix}", description="other team",
            manager_agent_id=other_agent.id, tenant_id=1, is_active=True,
            route_policy="manager_decides",
        )
        db.add(other_team)
        db.commit()
        db.refresh(other_team)
        other_team_id = other_team.id
        other_agent_id = other_agent.id
    finally:
        db.close()

    key = f"idem-xteam-{uuid.uuid4().hex}"
    headers = {**auth_header, "Idempotency-Key": key}
    try:
        resp1 = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello", "enable_hil": False},
            headers=headers,
        )
        assert resp1.status_code == 201, resp1.text

        resp2 = client.post(
            f"/api/v1/agent-teams/{other_team_id}/runs",
            json={"message": "hello", "enable_hil": False},
            headers=headers,
        )
        assert resp2.status_code == 409, resp2.text
    finally:
        if other_team_id is not None:
            _cleanup(other_team_id, [other_agent_id] if other_agent_id else None)


def test_post_runs_对话被软删后返回400(client, auth_header, team_setup, tmp_user):
    """conversation_id 指向一条已被软删的对话 → 400(fail closed)。

    前端的真实触发路径:用户在侧边栏把当前对话删了,又拿着旧的
    conversation_id 发了一条消息。``resolve_team_conversation`` 抛的
    ValueError 不映射的话会一路冒到 FastAPI 变成 500,前端只看到
    "Internal Server Error",分不清「对话没了」和「服务炸了」。
    """
    from lumen_core.database import SessionLocal
    from lumen_models.chat import Conversation

    db = SessionLocal()
    conv_id = None
    try:
        conv = Conversation(
            title="runs-soft-deleted-conv",
            user_id=tmp_user.id,
            tenant_id=tmp_user.tenant_id,
            team_id=team_setup["team"].id,
        )
        db.add(conv)
        db.commit()
        db.refresh(conv)
        conv_id = conv.id
        # conversations 走软删(有 deleted_at 列)。
        db.query(Conversation).filter(Conversation.id == conv_id).update(
            {Conversation.deleted_at: datetime.utcnow()},
            synchronize_session=False,
        )
        db.commit()
    finally:
        db.close()

    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={
                "message": "hello",
                "conversation_id": conv_id,
                "enable_hil": False,
            },
            headers=auth_header,
        )
        assert resp.status_code == 400, resp.text
        # 不能是 500 —— 那是没做异常映射的表现。
        assert resp.status_code != 500, resp.text
    finally:
        # 软删的对话不会进 _cleanup(它只清 run 关联到的 conv)—— 自己删。
        db = SessionLocal()
        try:
            if conv_id is not None:
                db.query(Conversation).filter(
                    Conversation.id == conv_id
                ).delete(synchronize_session=False)
                db.commit()
        finally:
            db.close()


def test_stream_关掉hil一次跑到完成(client, auth_header, team_setup):
    """enable_hil=false → 一次 stream 走完,run 落 completed。"""
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello", "enable_hil": False},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]

        resp = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert resp.status_code == 200
    events = _parse_sse_events(resp.text)
    names = [e["event"] for e in events]
    assert "run_started" in names
    assert "run_done" in names
    assert "interrupt" not in names
    assert names[-1] == "run_done"

    done = events[-1]["data"]
    assert done["status"] == "completed"
    assert done["final_answer"]

    # run 行落库
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        assert run.status == "completed"
        assert run.final_answer
        assert run.latest_checkpoint_id
        # 消息带 run_id
        from lumen_models.chat import Message

        msgs = db.query(Message).filter(Message.run_id == run_id).all()
        assert len(msgs) == 2  # user + assistant
    finally:
        db.close()


def test_stream_开hil停在plan中断(client, auth_header, team_setup):
    """enable_hil=true(默认)→ plan_review 处中断,run 落 awaiting_plan。"""
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello"},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        resp = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert resp.status_code == 200
    events = _parse_sse_events(resp.text)
    names = [e["event"] for e in events]
    assert "interrupt" in names
    assert "run_done" not in names

    interrupt = [e for e in events if e["event"] == "interrupt"][0]["data"]
    assert interrupt["phase"] == "plan"
    assert interrupt["payload"]["proposed_workers"] == [
        team_setup["member_a"].id
    ]

    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        assert run.status == "awaiting_plan"
        assert run.awaiting_since_at is not None
        assert run.interrupt_payload["phase"] == "plan"
    finally:
        db.close()


def test_stream_未resume不会自动放行审批(client, auth_header, team_setup):
    """回归:awaiting 状态下再连 stream **不能**自动跑图(HiTL 审批门)。

    之前没有闸门 —— status 是 awaiting 时 checkpoint 里 ``state.next``
    非空,直接命中"从 checkpoint 续跑"分支;``plan_review`` 读不到
    decision 就 ``return {}``,图继续扇出跑 worker → **审批被静默自动
    放行**。触发路径全是日常操作(刷新页面 / run 列表页点"查看执行
    过程" / SSE 断线重连 / 第二个标签页),不需要调 POST /resume。

    断言两件事:
      1. 第二次 stream 只回放 ``interrupt``,不出现任何执行类事件;
      2. 库里只有 load_context 写的那条 user message —— 没有
         persist 节点写的 assistant message,说明图真没往下跑。
    """
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello"},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]

        # 第一次 stream → 停在 plan 中断
        resp1 = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        # 第二次 stream —— **不调 resume**
        resp2 = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert resp1.status_code == 200
    assert resp2.status_code == 200

    names1 = [e["event"] for e in _parse_sse_events(resp1.text)]
    assert "interrupt" in names1
    assert "run_done" not in names1

    names2 = [e["event"] for e in _parse_sse_events(resp2.text)]
    assert names2 == ["interrupt"], f"第二次 stream 不该推进图,实际:{names2}"
    assert "node_start" not in names2
    assert "run_done" not in names2

    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun
    from lumen_models.chat import Message

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        # 状态没被自动放行
        assert run.status == "awaiting_plan"
        assert run.final_answer is None

        # 只有 load_context 写的那条 user message;persist 节点没跑 →
        # 没有 assistant message。
        roles = [
            m.role
            for m in db.query(Message).filter(Message.run_id == run_id).all()
        ]
        assert roles == ["user"], f"图不该继续跑,实际消息角色:{roles}"
    finally:
        db.close()


def test_resume_approve_后续跑完成(client, auth_header, team_setup):
    """approve → run 回 running → 重新订阅 stream → 跑完。"""
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello"},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )

        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/resume",
            json={"action": "approve"},
            headers=auth_header,
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["status"] == "running"

        resp = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    events = _parse_sse_events(resp.text)
    names = [e["event"] for e in events]
    assert "run_done" in names
    assert events[-1]["data"]["status"] == "completed"


def test_resume_modify_把决策写进interrupt_payload(client, auth_header, team_setup):
    """modify → 决策落库(重选 worker + 换聚合 prompt)。"""
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello"},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/resume",
            json={
                "action": "modify",
                "payload": {
                    "workers": [team_setup["member_b"].id],
                    "aggregator_prompt": "custom prompt",
                },
            },
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert resp.status_code == 200, resp.text
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        decision = run.interrupt_payload["decision"]
        assert decision["action"] == "modify"
        assert decision["workers"] == [team_setup["member_b"].id]
        assert decision["aggregator_prompt"] == "custom prompt"
    finally:
        db.close()


def test_resume_reject_取消run(client, auth_header, team_setup):
    """reject → run 直接 cancelled,不再续跑。"""
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello"},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/resume",
            json={"action": "reject"},
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["status"] == "cancelled"


def test_resume_非等待状态报409(client, auth_header, team_setup):
    """对 running 状态的 run 调 resume → 409。"""
    resp = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
        json={"message": "hello", "enable_hil": False},
        headers=auth_header,
    )
    run_id = resp.json()["data"]["id"]
    resp = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/resume",
        json={"action": "approve"},
        headers=auth_header,
    )
    assert resp.status_code == 409, resp.text


def test_resume_retry_worker_未实现_fail_closed(client, auth_header, team_setup):
    """retry_worker 明确报错(fail closed),不假装重试。"""
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello"},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/resume",
            json={"action": "retry_worker"},
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert resp.status_code == 400, resp.text
    assert "retry_worker" in resp.json()["detail"]


def test_跨团队run返回404(client, auth_header, team_setup):
    """别的团队的 run → 404(不泄露存在性)。"""
    resp = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
        json={"message": "hello", "enable_hil": False},
        headers=auth_header,
    )
    run_id = resp.json()["data"]["id"]
    resp = client.get(
        f"/api/v1/agent-teams/{team_setup['team'].id + 99999}/runs/{run_id}",
        headers=auth_header,
    )
    assert resp.status_code == 404, resp.text


def test_checkpoints_列出run的checkpoint(client, auth_header, team_setup):
    """跑完之后 checkpoints 端点能列出 checkpoint(时间旅行的数据源)。"""
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello", "enable_hil": False},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        resp = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/checkpoints",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["code"] == 200
    items = body["data"]
    assert len(items) >= 1
    assert items[0]["checkpoint_id"]


# ---------------------------------------------------------------------------
# 高-2 —— resume 的 checkpointer 预检(fail closed)
# ---------------------------------------------------------------------------

def _pg_down(monkeypatch) -> None:
    """把 checkpointer 预检改成"PG 挂着"。

    ``ensure_checkpointer_healthy`` 是 async 方法 —— patch 成一个 async
    函数(签名带 ``self``,因为 patch 在类上)。
    """
    from lumen_services.agents.runner import CheckpointUnavailableError

    async def _boom(self):  # type: ignore[no-untyped-def]
        raise CheckpointUnavailableError(
            "checkpoint 服务(PG)不可用 —— 请稍后重试"
        )

    monkeypatch.setattr(
        "lumen_services.agents.runner.TeamRunner.ensure_checkpointer_healthy",
        _boom,
    )


def test_resume_PG不可用返回503(client, auth_header, team_setup, monkeypatch):
    """高-2:PG 挂了还放行 resume → run 永远卡在 running。

    resume 把 run 放回 ``running``,但图的推进靠前端再连一次
    ``GET /stream``(那里也会预检 → 503)。PG 挂了还放行,前端拿到 503
    就再也订阅不上了 → run 永远停在 running,只能等 reaper 兜底
    (默认 30 分钟)。所以入口就该挡住。
    """
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello"},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        _pg_down(monkeypatch)
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/resume",
            json={"action": "approve"},
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert resp.status_code == 503, resp.text
    # run 必须还停在"等审批" —— 不能被放回 running 然后没人管
    run_resp = client.get(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}",
        headers=auth_header,
    )
    assert run_resp.json()["data"]["status"] == "awaiting_plan"


def test_resume_reject_不预检PG(client, auth_header, team_setup, monkeypatch):
    """reject 是纯 DB 写 —— 不该被 PG 故障挡住。

    拒绝一个 run 只需要把 status 置 ``cancelled``,根本不碰 checkpointer。
    PG 挂着的时候用户也必须能取消 run,否则就卡在那儿动不了了。
    """
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello"},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        _pg_down(monkeypatch)
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/resume",
            json={"action": "reject"},
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["status"] == "cancelled"


# ---------------------------------------------------------------------------
# 中-2 —— checkpoints 的 limit
# ---------------------------------------------------------------------------

def test_checkpoints_limit生效(client, auth_header, team_setup):
    """limit 必须真的进 SQL(``saver.list(config, limit=N)``)。"""
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello", "enable_hil": False},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        full = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/checkpoints",
            headers=auth_header,
        )
        limited = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}"
            "/checkpoints?limit=1",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert limited.status_code == 200, limited.text
    full_items = full.json()["data"]
    limited_items = limited.json()["data"]
    assert len(limited_items) == min(1, len(full_items))
    assert len(limited_items) <= len(full_items)


def test_checkpoints_limit超上限返回422(client, auth_header, team_setup):
    """limit 有硬上限 —— 超了直接 422,别把"几十万条"传下去。"""
    resp = client.get(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs/1"
        "/checkpoints?limit=999999",
        headers=auth_header,
    )
    assert resp.status_code == 422, resp.text


# ---------------------------------------------------------------------------
# 低-1 —— 指标语义:启动计数 vs 终态计数
# ---------------------------------------------------------------------------

def test_post_runs_打启动计数(client, auth_header, team_setup):
    """启动计数在**建 run 记录**时打,不是等到终态才打。

    原来 ``team_run_started_total`` 只在终态打点 —— 名字叫 started,
    实际数的是"跑到终态的 run":还在跑的、还没被 stream 的一个都不计。
    """
    from lumen_core.metrics import get_metric_value, reset_metrics_for_test

    reset_metrics_for_test()
    resp = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
        json={"message": "hello", "enable_hil": False},
        headers=auth_header,
    )
    assert resp.status_code == 201, resp.text

    started = get_metric_value(
        "lumen_team_run_started_total", {"status": "running"}
    )
    assert started == 1, f"启动计数应为 1,实际 {started}"


def test_post_runs_幂等重放不重复打启动计数(client, auth_header, team_setup):
    """幂等重放不能再打一次启动计数 —— 否则启动数虚高。"""
    from lumen_core.metrics import get_metric_value, reset_metrics_for_test

    reset_metrics_for_test()
    headers = dict(auth_header)
    headers["Idempotency-Key"] = "metrics-idem-key"
    body = {"message": "hello", "enable_hil": False}
    url = f"/api/v1/agent-teams/{team_setup['team'].id}/runs"

    first = client.post(url, json=body, headers=headers)
    second = client.post(url, json=body, headers=headers)
    assert first.status_code == 201, first.text
    assert second.status_code == 200, second.text

    started = get_metric_value(
        "lumen_team_run_started_total", {"status": "running"}
    )
    assert started == 1, f"幂等重放不该再打启动计数,实际 {started}"


def test_run失败后有latency_ms(client, auth_header, team_setup):
    """失败路径也要记耗时 —— 否则 errored 的耗时样本全是 0,均值失真。"""
    decider, service = _mock_llm([team_setup["worker_a"].id])

    def _boom(state, config):
        raise RuntimeError("persist 故意炸")

    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello"},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/resume",
            json={"action": "approve"},
            headers=auth_header,
        )
        with patch("lumen_services.agents.state_graph.persist", _boom):
            client.get(
                f"/api/v1/agent-teams/{team_setup['team'].id}"
                f"/runs/{run_id}/stream",
                headers=auth_header,
            )
    finally:
        decider.stop()
        service.stop()

    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        assert run.status == "failed", f"预期 failed,实际 {run.status}"
        assert run.latency_ms is not None and run.latency_ms > 0, (
            f"失败的 run 也该有耗时,实际 {run.latency_ms}"
        )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 低-3 —— SSE 反缓冲头
# ---------------------------------------------------------------------------

def test_stream_响应带反缓冲头(client, auth_header, team_setup):
    """SSE 响应必须带 ``Cache-Control: no-cache`` + ``X-Accel-Buffering: no``。

    少了它们,经过 nginx 时事件帧会被缓冲 —— 前端看不到"节点一完成就出
    一帧",只在整个 run 结束时一次性收到。
    """
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello", "enable_hil": False},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        resp = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert resp.status_code == 200, resp.text
    assert resp.headers.get("cache-control") == "no-cache", dict(resp.headers)
    assert resp.headers.get("x-accel-buffering") == "no", dict(resp.headers)


# ---------------------------------------------------------------------------
# 低-4 —— status 取值校验
# ---------------------------------------------------------------------------

def test_list_runs_status非法返回400(client, auth_header, team_setup):
    """非法 status → 400,而不是静默返回空列表。

    静默空列表会让前端的分页器以为"这页没数据",而不是"参数写错了"。
    """
    resp = client.get(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs?status=bogus",
        headers=auth_header,
    )
    assert resp.status_code == 400, resp.text
    assert "status" in resp.json()["detail"]


def test_list_runs_status合法能过滤(client, auth_header, team_setup):
    """合法 status 仍然正常过滤(别把校验写太严)。"""
    resp = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
        json={"message": "hello", "enable_hil": False},
        headers=auth_header,
    )
    run_id = resp.json()["data"]["id"]
    resp = client.get(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs?status=running",
        headers=auth_header,
    )
    assert resp.status_code == 200, resp.text
    ids = [r["id"] for r in resp.json()["data"]]
    assert run_id in ids


# ---------------------------------------------------------------------------
# 低-5 —— get_checkpoint 脱敏
# ---------------------------------------------------------------------------

def test_get_checkpoint_脱敏掉prompt原文(client, auth_header, team_setup):
    """state 里的 agent 系统提示词不能原样摊到 API 响应上。

    同租户内本来也能从 agent API 拿到,不是跨租户泄露;问题在于原样
    摊出来等于把内部 prompt 变成公开 API 契约的一部分(前端一旦依赖上,
    以后想改就得走 breaking change)。
    """
    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello", "enable_hil": False},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        cps = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/checkpoints",
            headers=auth_header,
        )
        items = cps.json()["data"]
        assert items, "至少要有一个 checkpoint"
        cp_id = items[0]["checkpoint_id"]
        resp = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}"
            f"/checkpoints/{cp_id}",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert resp.status_code == 200, resp.text
    text = resp.text
    # worker A 的系统提示词原文不能出现
    assert "You are A." not in text, "prompt 原文漏出来了"
    assert "<redacted>" in text, "应该看到脱敏标记"


# ---------------------------------------------------------------------------
# 新发现① —— 跨进程执行闸门(MySQL CAS 租约)
# ---------------------------------------------------------------------------

def test_stream_别人持有租约时返回409(client, auth_header, team_setup):
    """别的进程持有执行租约 → 409,不是"悄悄跑第二张图"。

    进程内的 ``threading.Lock`` 只挡得住同一个 worker 进程内的并发;
    多 worker / 多副本部署时,两个进程可以同时执行同一个 run ——
    同一个 thread_id → checkpoint 互相覆盖 + 重复写 message。
    这里模拟"另一个进程抢到了租约"。
    """
    from lumen_core.database import SessionLocal
    from lumen_services.agents.exec_gate import acquire_exec_lease

    resp = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
        json={"message": "hello", "enable_hil": False},
        headers=auth_header,
    )
    assert resp.status_code == 201, resp.text
    run_id = resp.json()["data"]["id"]

    db = SessionLocal()
    try:
        assert acquire_exec_lease(db, run_id, "other-process-token") is True
    finally:
        db.close()

    resp = client.get(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
        headers=auth_header,
    )
    assert resp.status_code == 409, resp.text
    assert "正在执行中" in resp.json()["detail"]


def test_run跑完后租约被清空(client, auth_header, team_setup):
    """终态的 run 不该再显示"有人在执行"。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun

    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello", "enable_hil": False},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        assert run.status == "completed", run.status
        assert run.exec_owner is None, (
            f"终态 run 的执行租约应该被清空,实际 {run.exec_owner!r}"
        )
    finally:
        db.close()


def test_run中断等审批时租约被清空(client, auth_header, team_setup):
    """HiTL 中断 = 这一轮执行结束 → 租约必须释放。

    不释放的话,用户 resume 之后重新订阅流时新订阅者拿不到租约 →
    409 → 这条 run 永远续跑不了。
    """
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun

    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello", "enable_hil": True},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        assert run.status in ("awaiting_plan", "awaiting_result"), run.status
        assert run.exec_owner is None, (
            f"等审批的 run 不该占着执行租约,实际 {run.exec_owner!r}"
        )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 中-8 根因:消息写入与 run 状态更新原子化
# ---------------------------------------------------------------------------

def test_托管run的图不自己提交assistant消息(
    client, auth_header, team_setup, monkeypatch
):
    """托管 run:assistant message 由 ``_finalize_run`` 跟终态一起提交。

    图的 ``persist`` 节点只 flush 不 commit —— 消息跟 run 终态落在**同
    一个事务**里。以前这里是独立 commit,两次提交之间进程一挂就留下
    「对话里有回答、run 却还是 running」的半截状态。

    这里 spy 住 ``write_assistant_message``,看它拿到的 ``commit`` 标志。
    """
    from lumen_services.agents import state_graph

    calls = []
    real_write = state_graph.write_assistant_message

    def _spy(db, **kwargs):
        calls.append(kwargs.get("commit"))
        return real_write(db, **kwargs)

    monkeypatch.setattr(state_graph, "write_assistant_message", _spy)

    decider, service = _mock_llm([team_setup["worker_a"].id])
    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello", "enable_hil": False},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
    finally:
        decider.stop()
        service.stop()

    assert calls == [False], (
        f"托管 run 的图不该自己 commit assistant message,实际 {calls}"
    )


def test_run收尾失败时assistant消息不落库(client, auth_header, team_setup):
    """收尾那步炸了 → 消息跟 run 终态**一起回滚**,不留半截状态。

    ``_finalize_run`` 是落终态的那一步(跟 assistant message 同一个
    事务)。它抛异常 → 整个事务回滚 → run 落 failed、对话里没有回答。

    修复前:assistant message 已经被 ``persist`` 独立提交了,run 却落成
    failed —— 对话里有回答、状态说失败,前端两个面板互相打架。
    """
    decider, service = _mock_llm([team_setup["worker_a"].id])

    def _boom(self, db, run_id, final_state):
        raise RuntimeError("finalize 故意炸")

    try:
        resp = client.post(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
            json={"message": "hello", "enable_hil": False},
            headers=auth_header,
        )
        run_id = resp.json()["data"]["id"]
        with patch(
            "lumen_services.agents.runner.TeamRunner._finalize_run", _boom
        ):
            client.get(
                f"/api/v1/agent-teams/{team_setup['team'].id}"
                f"/runs/{run_id}/stream",
                headers=auth_header,
            )
    finally:
        decider.stop()
        service.stop()

    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun
    from lumen_models.chat import Message

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        assert run.status == "failed", f"预期 failed,实际 {run.status}"
        assert run.error_message and "finalize" in run.error_message

        msgs = db.query(Message).filter(Message.run_id == run_id).all()
        assert msgs == [], (
            "run 说失败就不该留下回答 —— "
            f"{[(m.role, m.content) for m in msgs]}"
        )
    finally:
        db.close()
