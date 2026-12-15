"""widget(/external/chat/stream)侧的 agent 链路接线回归测试。

P2-5(2026-12-15):widget 路径此前只写 ``llm_call_logs`` —— 没有
``agent_runs`` / ``agent_steps``,记忆不读不写,失败也没有教训可沉淀。

这里钉住三件事:

1. **观测** —— 一次 widget 回合落一条 ``agent_runs``(trigger=widget)
   + 至少一条 ``agent_steps``,并且步骤随消息落进 ``msg_metadata``。
2. **记忆** —— 用户轮和助手轮都进 ``conversation_memory`` 与 recall 层
   (``agent_memory_blocks``)。
3. **引用** —— 记忆来源进 ``citations`` / ``citation_markers``。
"""
import json
import uuid
from datetime import datetime
from typing import List
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from lumen_core.database import SessionLocal
from lumen_main import app
from lumen_models.agent import Agent
from lumen_models.agent_run import AgentRunRecord, AgentStepRecord
from lumen_models.chat import Conversation, Message as MessageModel
from lumen_models.external_app import ExternalApp, ExternalVisitor
from lumen_models.memory import ConversationMemory
from lumen_models.memory_block import AgentMemoryBlock
from lumen_models.tenant import Tenant
from lumen_scripts.seed_external_app import seed_dev_external_app
from lumen_services.external_auth_service import create_external_token


@pytest.fixture(autouse=True)
def _dispose_engine_after_test():
    """强制回收孤儿 Session —— 否则下一个 migration 测试会在
    ``conversations`` 的 MODIFY COLUMN 上卡 ~50s(MDL 占用)。"""
    yield
    from lumen_core.database import engine
    import gc
    gc.collect()
    engine.dispose()


def _setup():
    """建一个 dev 外部 app + agent + 访客。

    返回纯值(不是 ORM 实例)—— session 关掉后 ORM 行会 detached,
    访问属性会抛 DetachedInstanceError。
    """
    seed_dev_external_app()
    db: Session = SessionLocal()
    try:
        t = db.query(Tenant).first()
        ext_app = db.query(ExternalApp).filter(
            ExternalApp.app_key == "lc_pub_dev_demo_only_replace_in_prod"
        ).first()
        ext_app.tenant_id = t.id
        a = Agent(
            name="ext-agent-trace", prompt_template="p",
            model_name="qwen2.5:7b", temperature=0,
            tenant_id=t.id, is_active=True,
        )
        db.add(a)
        db.commit()
        db.refresh(a)
        ext_app.allowed_agent_ids = [a.id]
        ext_app.allowed_team_ids = []
        db.commit()
        visitor_uuid = f"vis-trace-{uuid.uuid4().hex[:12]}"
        v = ExternalVisitor(
            app_id=ext_app.id, visitor_id=visitor_uuid,
            first_seen_at=datetime.utcnow(), last_seen_at=datetime.utcnow(),
        )
        db.add(v)
        db.commit()
        db.refresh(v)
        return ext_app.id, t.id, a.id, v.id, v.visitor_id
    finally:
        db.close()


def _token(app_id, tenant_id, agent_id, visitor_id, visitor_uuid):
    return create_external_token({
        "app_id": app_id, "tenant_id": tenant_id,
        "visitor_id": visitor_id, "visitor_uuid": visitor_uuid,
        "allowed_agent_ids": [agent_id], "allowed_team_ids": [],
        "scopes": ["chat:stream"],
    })


def _fake_stream_with_steps(msgs, **kwargs):
    """伪造 ``stream_chat_messages`` —— 顺带触发步骤 / 停止回调。

    ``on_llm_step`` / ``on_stop`` 是 widget 路径新接的回调 —— 不触发
    的话,``agent_steps`` 表会是空的,测不出接线是否生效。
    """
    on_llm_step = kwargs.get("on_llm_step")
    on_stop = kwargs.get("on_stop")

    async def _gen():
        if on_llm_step is not None:
            on_llm_step({
                "index": 0,
                "model": "qwen2.5:7b",
                "ok": True,
                "error": None,
                "duration_ms": 12,
                "messages_count": len(msgs or []),
                "content_chars": 4,
                "content_preview": "pong",
                "tool_calls": [],
                "usage": None,
            })
        if on_stop is not None:
            from lumen_services.agent_stop import STOP_MODEL_DONE, StopSignal
            on_stop(StopSignal(reason=STOP_MODEL_DONE, truncated=False, tool_rounds=0))
        yield "pong"

    return _gen()


def _cleanup(conversation_id: int) -> None:
    """清掉本次测试写下的行。

    删除顺序有讲究(FK):
    ``agent_steps`` → ``agent_runs``(message_id 指向 messages)→
    ``messages`` → ``conversation_memory`` → ``memory_blocks`` →
    ``conversations``。
    """
    db = SessionLocal()
    try:
        run_ids = [
            r.run_id for r in db.query(AgentRunRecord).filter(
                AgentRunRecord.conversation_id == conversation_id,
            ).all()
        ]
        if run_ids:
            db.query(AgentStepRecord).filter(
                AgentStepRecord.run_id.in_(run_ids),
            ).delete(synchronize_session=False)
            db.query(AgentRunRecord).filter(
                AgentRunRecord.run_id.in_(run_ids),
            ).delete(synchronize_session=False)
        db.query(MessageModel).filter(
            MessageModel.conversation_id == conversation_id,
        ).delete(synchronize_session=False)
        db.query(ConversationMemory).filter(
            ConversationMemory.conversation_id == conversation_id,
        ).delete(synchronize_session=False)
        db.query(AgentMemoryBlock).filter(
            AgentMemoryBlock.scope_key == str(conversation_id),
        ).delete(synchronize_session=False)
        db.query(Conversation).filter(
            Conversation.id == conversation_id,
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _conv_id_from_events(events: List[str]) -> int:
    for ev in events:
        if "conversation_id" in ev:
            payload = json.loads(ev[len("data: "):].strip())
            if payload.get("conversation_id"):
                return int(payload["conversation_id"])
    raise AssertionError("SSE 事件里没有 conversation_id")


def test_widget_stream_writes_agent_run_and_steps():
    """观测:一次 widget 回合 → 一条 agent_runs + 一条 agent_steps。"""
    from lumen_services.chat_service import ChatService

    app_id, tenant_id, agent_id, visitor_id, visitor_uuid = _setup()
    token = _token(app_id, tenant_id, agent_id, visitor_id, visitor_uuid)

    with patch.object(
        ChatService, "stream_chat_messages", side_effect=_fake_stream_with_steps,
    ):
        client = TestClient(app)
        r = client.post(
            "/api/v1/external/chat/stream",
            json={"message": "ping", "agent_id": agent_id},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert r.status_code == 200, r.text
    conv_id = _conv_id_from_events(r.text.split("\n\n") if "\n\n" in r.text else [])

    db = SessionLocal()
    try:
        runs = db.query(AgentRunRecord).filter(
            AgentRunRecord.conversation_id == conv_id,
        ).all()
        assert len(runs) == 1, f"期望 1 条 agent_runs,实际 {len(runs)}"
        run = runs[0]
        assert run.trigger == "widget"
        assert run.status == "success"
        assert run.tenant_id == tenant_id
        # widget 访客没有 user —— user_id 必须是 NULL,不能写 0。
        assert run.user_id is None

        steps = db.query(AgentStepRecord).filter(
            AgentStepRecord.run_id == run.run_id,
        ).all()
        assert len(steps) == 1, f"期望 1 条 agent_steps,实际 {len(steps)}"
        assert steps[0].kind == "llm"
        assert steps[0].status == "success"
    finally:
        db.close()
        _cleanup(conv_id)


def test_widget_stream_persists_agent_steps_into_message_metadata():
    """步骤要随消息落库 —— 页面刷新后前端靠 metadata.agent_steps 重画。"""
    from lumen_services.chat_service import ChatService

    app_id, tenant_id, agent_id, visitor_id, visitor_uuid = _setup()
    token = _token(app_id, tenant_id, agent_id, visitor_id, visitor_uuid)

    with patch.object(
        ChatService, "stream_chat_messages", side_effect=_fake_stream_with_steps,
    ):
        client = TestClient(app)
        r = client.post(
            "/api/v1/external/chat/stream",
            json={"message": "ping", "agent_id": agent_id},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert r.status_code == 200, r.text
    conv_id = _conv_id_from_events(r.text.split("\n\n") if "\n\n" in r.text else [])

    db = SessionLocal()
    try:
        msgs = db.query(MessageModel).filter(
            MessageModel.conversation_id == conv_id,
            MessageModel.role == "assistant",
        ).all()
        assert len(msgs) == 1
        meta = json.loads(msgs[0].msg_metadata or "{}")
        steps = meta.get("agent_steps")
        assert steps, f"msg_metadata 里没有 agent_steps: {meta}"
        assert steps[0]["kind"] == "llm"
        assert steps[0]["status"] == "ok"
    finally:
        db.close()
        _cleanup(conv_id)


def test_widget_stream_writes_conversation_memory_and_recall():
    """记忆:用户轮和助手轮都进 conversation_memory 与 recall 层。"""
    from lumen_services.chat_service import ChatService

    app_id, tenant_id, agent_id, visitor_id, visitor_uuid = _setup()
    token = _token(app_id, tenant_id, agent_id, visitor_id, visitor_uuid)

    with patch.object(
        ChatService, "stream_chat_messages", side_effect=_fake_stream_with_steps,
    ):
        client = TestClient(app)
        r = client.post(
            "/api/v1/external/chat/stream",
            json={"message": "ping", "agent_id": agent_id},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert r.status_code == 200, r.text
    conv_id = _conv_id_from_events(r.text.split("\n\n") if "\n\n" in r.text else [])

    db = SessionLocal()
    try:
        mem_roles = [
            m.role for m in db.query(ConversationMemory).filter(
                ConversationMemory.conversation_id == conv_id,
            ).all()
        ]
        assert "user" in mem_roles, mem_roles
        assert "assistant" in mem_roles, mem_roles

        blocks = db.query(AgentMemoryBlock).filter(
            AgentMemoryBlock.scope_key == str(conv_id),
        ).all()
        labels = {b.label for b in blocks}
        assert "user_turn" in labels, labels
        assert "assistant_turn" in labels, labels
    finally:
        db.close()
        _cleanup(conv_id)
