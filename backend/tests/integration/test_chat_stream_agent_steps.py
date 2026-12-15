"""agent 步骤落进 assistant message 的 ``msg_metadata``(P0-3 收尾)。

**问题**:「执行过程」面板(前端 ``AgentStepsPanel``)读的是
``message.metadata.agent_steps``。实时流式时这些步骤是 SSE 事件累积
出来的;但**页面一刷新就没了** —— 后端只把步骤写进了 ``agent_steps``
表,从没写进消息本身。前端契约(``extractAgentSteps`` 读
``metadata.agent_steps``)和后端实际落库的内容对不上。

**修法**:回合结束时把 ``agent_steps`` 表的行按前端 ``AgentStep``
形状重建一份,写进 assistant message 的 ``msg_metadata``。

测试分两层:
1. 单元层 —— ``load_steps_payload`` 的映射(状态 / token / 预览 / 校验)。
2. 端到端层 —— 真打 ``/chat/stream``,再读回消息,断言 metadata 里
   带着 agent_steps。
"""

from __future__ import annotations

import os
import sys
import uuid
from typing import Any, List

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))


# ---------------------------------------------------------------------------
# 单元层:load_steps_payload 的映射
# ---------------------------------------------------------------------------

def _write_steps(run_id: str) -> None:
    """写一条 LLM 步 + 一条工具步。"""
    from lumen_services.agent_trace import AgentTraceWriter

    writer = AgentTraceWriter(
        run_id=run_id,
        tenant_id=1,
        user_id=1,
        conversation_id=None,
        agent_id=None,
        message_id=None,
        trigger="test",
        model_name="fake-model",
        model_type="openai",
        tool_count=1,
    )
    writer.start()
    writer.record_llm_step({
        "index": 0,
        "model": "fake-model",
        "ok": True,
        "duration_ms": 120,
        "messages_count": 3,
        "content_chars": 42,
        "content_preview": "回答正文",
        "tool_calls": [{"id": "tc1", "name": "search"}],
        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    })
    writer.record_tool_step({
        "index": 0,
        "name": "skill_24_text2sql",
        "call_id": "tc1",
        "args": {"sql": "select 1"},
        "ok": True,
        "duration_ms": 30,
        "result_preview": "3 行",
        "verification": {"verdict": "pass", "attempt": 1, "max_rounds": 2},
    })


def _delete_run(run_id: str) -> None:
    from lumen_core.database import SessionLocal
    from lumen_models.agent_run import AgentRunRecord

    db = SessionLocal()
    try:
        db.query(AgentRunRecord).filter(
            AgentRunRecord.run_id == run_id
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def test_load_steps_payload_maps_rows():
    """agent_steps 行 → 前端 AgentStep 形状。"""
    from lumen_services.agent_trace import load_steps_payload

    run_id = str(uuid.uuid4())
    try:
        _write_steps(run_id)
        steps = load_steps_payload(run_id)
        assert len(steps) == 2, steps

        llm, tool = steps
        # --- LLM 步 ---
        assert llm["kind"] == "llm"
        assert llm["name"] == "fake-model"
        assert llm["status"] == "ok"          # DB 的 success → 前端的 ok
        assert llm["duration_ms"] == 120
        assert llm["input_tokens"] == 10
        assert llm["output_tokens"] == 5
        assert llm["total_tokens"] == 15
        assert llm["tool_call_count"] == 1
        assert llm["index"] == 0

        # --- 工具步 ---
        assert tool["kind"] == "tool"
        assert tool["name"] == "skill_24_text2sql"
        assert tool["status"] == "ok"
        assert tool["call_id"] == "tc1"
        assert tool["duration_ms"] == 30
        assert tool["result_preview"] == "3 行"
        assert tool["args_preview"] == "sql='select 1'"
        assert tool["verification"]["verdict"] == "pass"
        assert tool["index"] == 0
    finally:
        _delete_run(run_id)


def test_load_steps_payload_missing_run_returns_empty():
    """查不到 run → 空列表(不是异常)。"""
    from lumen_services.agent_trace import load_steps_payload

    assert load_steps_payload(str(uuid.uuid4())) == []


# ---------------------------------------------------------------------------
# 端到端层:真打 /chat/stream
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _dispose_engine_after_test():
    yield
    from lumen_core.database import engine
    import gc

    gc.collect()
    engine.dispose()


@pytest.fixture
def client():
    from lumen_main import app

    return TestClient(app)


@pytest.fixture
def auth_client(client):
    response = client.post(
        "/api/v1/auth/login",
        data={"username": "admin", "password": "admin123"},
    )
    assert response.status_code == 200, f"login failed: {response.text}"
    token = response.json().get("data", {}).get("access_token")
    assert token, f"no access_token in login response: {response.text}"
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def _fake_stream(chunks=("回答",)):
    """伪造 ``ChatService.stream_chat_messages`` —— 顺带触发步骤回调。

    回调签名跟 ``chat.py`` 里传的一致:``on_llm_step`` / ``on_tool_step``。
    """

    async def _stream(self, messages, **kwargs):  # noqa: ANN001
        on_llm_step = kwargs.get("on_llm_step")
        if on_llm_step is not None:
            on_llm_step({
                "index": 0,
                "model": "fake-model",
                "ok": True,
                "duration_ms": 100,
                "messages_count": 2,
                "content_chars": 10,
                "content_preview": "回答",
                "tool_calls": [{"id": "tc1", "name": "skill_24_text2sql"}],
                "usage": {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
            })
        on_tool_step = kwargs.get("on_tool_step")
        if on_tool_step is not None:
            on_tool_step({
                "index": 0,
                "name": "skill_24_text2sql",
                "call_id": "tc1",
                "args": {"sql": "select 1"},
                "ok": True,
                "duration_ms": 25,
                "result_preview": "1 行",
            })
        for c in chunks:
            yield c

    return _stream


def _messages(auth_client, conv_id: int) -> List[Any]:
    res = auth_client.get(f"/api/v1/chat/conversations/{conv_id}/messages")
    assert res.status_code == 200, res.text
    return res.json()["data"]


def _cleanup(conv_ids: List[int]) -> None:
    from lumen_core.database import SessionLocal
    from lumen_models.agent_run import AgentRunRecord
    from lumen_models.chat import Conversation, Message

    if not conv_ids:
        return
    db = SessionLocal()
    try:
        db.query(AgentRunRecord).filter(
            AgentRunRecord.conversation_id.in_(conv_ids)
        ).delete(synchronize_session=False)
        db.query(Message).filter(
            Message.conversation_id.in_(conv_ids)
        ).delete(synchronize_session=False)
        db.query(Conversation).filter(
            Conversation.id.in_(conv_ids)
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def test_chat_stream_persists_agent_steps_into_message_metadata(
    auth_client, monkeypatch,
):
    """打完一次 /chat/stream,assistant 消息的 metadata 里带着 agent_steps。"""
    from lumen_services import chat_service

    monkeypatch.setattr(
        chat_service.ChatService, "stream_chat_messages", _fake_stream(),
    )

    res = auth_client.post(
        "/api/v1/chat/stream",
        json={"message": f"steps probe {uuid.uuid4().hex[:8]}", "stream": True},
    )
    assert res.status_code == 200, res.text

    # done 事件带 conversation_id
    done_line = [
        line for line in res.text.splitlines()
        if line.startswith("data: ") and '"type": "done"' in line
    ]
    assert done_line, f"没有 done 事件: {res.text[:500]}"
    import json as _json
    done = _json.loads(done_line[-1][len("data: "):])
    conv_id = done.get("conversation_id")
    assert conv_id, done

    try:
        msgs = _messages(auth_client, conv_id)
        assistant = [m for m in msgs if m["role"] == "assistant"]
        assert assistant, msgs
        meta = assistant[-1].get("metadata") or {}
        steps = meta.get("agent_steps")
        assert steps, f"assistant 消息的 metadata 里没有 agent_steps: {meta}"
        kinds = [s["kind"] for s in steps]
        assert "llm" in kinds, steps
        assert "tool" in kinds, steps
        tool_step = [s for s in steps if s["kind"] == "tool"][0]
        assert tool_step["name"] == "skill_24_text2sql"
        assert tool_step["status"] == "ok"
        assert tool_step["result_preview"] == "1 行"
    finally:
        _cleanup([conv_id])
