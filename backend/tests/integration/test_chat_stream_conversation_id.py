"""``/chat/stream`` 的 llm_call_logs.conversation_id 落库回归测试。

**Bug(2026-12-15 定位并修复)**:``lumen_api/v1/chat.py`` 在 generator
开头就装好了 ``LLMCallContext`` / ``EmbeddingCallContext``,但那时候
**会话还没创建**,``conversation_id`` 只能是 NULL。于是 dashboard 聊天
产生的每一行 ``llm_call_logs`` 都是 ``conversation_id = NULL`` ——
事后没法把一次 LLM 调用跟具体会话对上(trace 时间线里也少一个维度)。

**修法**:会话 id 确定之后,用 ``patch_call_context`` /
``patch_embedding_context`` 把 ``conversation_id``(+ ``agent_id``)
补进已装好的 context。两个 context 都是 NamedTuple(不可变),只能整体
替换;替换用的 token 记下来,收尾时**逆序** reset。

测试分两层:
1. 单元层 —— ``patch_*_context`` 的语义(替换生效 / 无 context 时返回
   None / 逆序 reset 不留中间态)。
2. 端到端层 —— 真打 ``/api/v1/chat/stream``,断言落库的
   ``llm_call_logs`` 行带着新建会话的 id。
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
# 单元层:patch 语义
# ---------------------------------------------------------------------------

def test_patch_call_context_replaces_fields():
    """patch 之后 get 到的 context 带上了新字段。"""
    from lumen_core.llm_call_context import (
        LLMCallContext, set_call_context, reset_call_context,
        get_call_context, patch_call_context,
    )

    token = set_call_context(LLMCallContext(
        call_id="c1", trace_id="t1", parent_call_id=None,
        call_type="chat", call_index=0,
    ))
    patch_token = None
    try:
        patch_token = patch_call_context(conversation_id=42, agent_id=7)
        assert patch_token is not None
        ctx = get_call_context()
        assert ctx is not None
        assert ctx.conversation_id == 42
        assert ctx.agent_id == 7
        # 没被 patch 的字段保持不变
        assert ctx.call_id == "c1"
        assert ctx.trace_id == "t1"
    finally:
        # 逆序 reset:先 patch token,再原始 token
        if patch_token is not None:
            reset_call_context(patch_token)
        reset_call_context(token)
    assert get_call_context() is None


def test_patch_call_context_without_active_context_returns_none():
    """没有装 context 时 patch 返回 None(没什么可改)。"""
    from lumen_core.llm_call_context import (
        get_call_context, patch_call_context,
    )

    assert get_call_context() is None
    assert patch_call_context(conversation_id=1) is None


def test_patch_embedding_context_replaces_fields():
    """embedding 侧同语义 —— 检索那几行也要带 conversation_id。"""
    from lumen_core.embedding_call_context import (
        EmbeddingCallContext, set_embedding_context, reset_embedding_context,
        get_embedding_context, patch_embedding_context,
    )

    token = set_embedding_context(EmbeddingCallContext(
        call_id="e1", trace_id="t1", parent_call_id="c1",
        call_type="kb_retrieval", call_index=0,
    ))
    patch_token = None
    try:
        patch_token = patch_embedding_context(conversation_id=99)
        ctx = get_embedding_context()
        assert ctx is not None
        assert ctx.conversation_id == 99
        assert ctx.call_id == "e1"
    finally:
        if patch_token is not None:
            reset_embedding_context(patch_token)
        reset_embedding_context(token)
    assert get_embedding_context() is None


# ---------------------------------------------------------------------------
# 端到端层:真打 /chat/stream
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _dispose_engine_after_test():
    """跟其它集成测试一致 —— 用完 dispose,别把 InnoDB 锁留给下一个。"""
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
    """已登录的客户端 —— admin/admin123(默认种子账号)。"""
    response = client.post(
        "/api/v1/auth/login",
        data={"username": "admin", "password": "admin123"},
    )
    assert response.status_code == 200, f"login failed: {response.text}"
    token = response.json().get("data", {}).get("access_token")
    assert token, f"no access_token in login response: {response.text}"
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def _fake_inner(chunks=("你好",)):
    """伪造 inner chat model —— 只实现 astream。"""
    from unittest.mock import MagicMock

    inner = MagicMock()

    async def fake_astream(messages, **kwargs):  # noqa: ANN001
        for c in chunks:
            chunk = MagicMock()
            chunk.content = c
            chunk.tool_calls = []
            chunk.response_metadata = {}
            chunk.usage_metadata = None
            yield chunk

    inner.astream = fake_astream
    return inner


def _max_log_id() -> int:
    from lumen_core.database import SessionLocal
    from lumen_models.llm_call_log import LLMCallLog

    db = SessionLocal()
    try:
        row = db.query(LLMCallLog.id).order_by(LLMCallLog.id.desc()).first()
        return int(row[0]) if row is not None else 0
    finally:
        db.close()


def _new_log_rows(after_id: int) -> List[Any]:
    from lumen_core.database import SessionLocal
    from lumen_models.llm_call_log import LLMCallLog

    db = SessionLocal()
    try:
        return (
            db.query(LLMCallLog)
            .filter(LLMCallLog.id > after_id)
            .order_by(LLMCallLog.id.asc())
            .all()
        )
    finally:
        db.close()


def _cleanup(rows, conv_ids):
    """清掉本次测试留下的行(dev DB 不能留垃圾)。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent_run import AgentRunRecord
    from lumen_models.chat import Conversation, Message
    from lumen_models.llm_call_log import LLMCallLog

    db = SessionLocal()
    try:
        if rows:
            db.query(LLMCallLog).filter(
                LLMCallLog.id.in_([r.id for r in rows])
            ).delete(synchronize_session=False)
        if conv_ids:
            # agent_runs 挂着 message_id 的外键 —— 得先删它,否则 messages
            # 删不掉(FK 1451)。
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


def test_chat_stream_writes_conversation_id(auth_client, monkeypatch):
    """端到端:打完一次 /chat/stream,llm_call_logs 行带着会话 id。"""
    from lumen_services import chat_service
    from lumen_services.model_loader import LoggingChatModel

    monkeypatch.setattr(
        chat_service,
        "create_chat_model",
        lambda **kwargs: LoggingChatModel(
            _fake_inner(), model_type="openai", model_name="fake-model",
        ),
    )

    before_id = _max_log_id()
    res = auth_client.post(
        "/api/v1/chat/stream",
        json={"message": f"conv-id probe {uuid.uuid4().hex[:8]}", "stream": True},
    )
    assert res.status_code == 200, res.text

    rows = _new_log_rows(before_id)
    conv_ids = [r.conversation_id for r in rows]
    try:
        assert rows, "应该至少写一行 llm_call_logs"
        chat_rows = [r for r in rows if r.call_type == "chat"]
        assert chat_rows, "应该至少有一行 call_type=chat 的记录"
        for row in chat_rows:
            assert row.conversation_id is not None, (
                "llm_call_logs.conversation_id 不该是 NULL —— "
                "会话 id 在回合里是已知的"
            )
            assert row.client_app == "dashboard"
    finally:
        _cleanup(rows, [c for c in conv_ids if c is not None])
