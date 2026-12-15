"""回归测试:可观测性写入的 call_id 唯一性。

**Bug(2026-12-15 定位并修复)**:同一次请求里的第 2+ 次 LLM 调用行被静默丢弃。

``llm_call_logs.call_id`` 上有 UNIQUE 索引,而 request-level 的
``LLMCallContext`` 会被复用给请求里的每一次 LLM 调用(tool loop 多轮 /
agent 多步 / workflow 工具轮)。第 2 次写入撞 MySQL 1062(Duplicate entry),
而 ``log_call`` 的兜底 except 把异常吞掉 —— 那一次调用在可观测性里彻底消失,
一次请求只剩第一行留痕。

修复方式见 ``lumen_core/call_log_writer.py``:
- 第一次写入保留 ``ctx.call_id``(代码库里所有 ``parent_call_id=ctx.call_id``
  的引用、wx-publisher 的跳转链接都还指向真实存在的行);
- 后续写入自动换一个新 uuid4,并挂在第一次调用下面。

embedding 侧本来就由 ``LoggingEmbeddings`` 代理给每次调用换新 uuid4
(M27.1),这里一并把两个写入方接到同一个 helper 上,保证同一条不变量。
"""
import os
import sys
import uuid
from datetime import datetime
from typing import Any, List
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import HumanMessage

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

# FK 目标表必须先注册,SQLAlchemy 才能解析 metadata。
from lumen_models.image_generation import GeneratedImage  # noqa: F401
from lumen_models.agent import Agent  # noqa: F401
from lumen_models.agent_team import AgentTeam  # noqa: F401
from lumen_models.workflow import Workflow, WorkflowRun  # noqa: F401
from lumen_models.chat import Conversation, Message  # noqa: F401
from lumen_models.model_config import ModelConfig  # noqa: F401

from lumen_core.database import SessionLocal
from lumen_core.embedding_call_context import EmbeddingCallContext
from lumen_core.llm_call_context import (
    LLMCallContext, set_call_context, reset_call_context,
)
from lumen_models.embedding_call_log import EmbeddingCallLog
from lumen_models.llm_call_log import LLMCallLog
from lumen_services.embedding_logging import get_embedding_logging_service
from lumen_services.llm_call_logging import get_llm_call_logging_service
from lumen_services.model_loader import LoggingChatModel


def _llm_ctx(**overrides) -> LLMCallContext:
    base = dict(
        call_id=str(uuid.uuid4()),
        trace_id=str(uuid.uuid4()),
        parent_call_id=None,
        call_type="chat",
        call_index=0,
        tenant_id=None,
        user_id=None,
        username="tester",
        client_app="dashboard",
    )
    base.update(overrides)
    return LLMCallContext(**base)


def _write_llm_row(ctx: LLMCallContext, response_content: str):
    db = SessionLocal()
    try:
        return get_llm_call_logging_service().log_call(
            db,
            ctx=ctx,
            model_type="ollama",
            model_name="qwen2.5:7b",
            temperature=None,
            max_tokens=None,
            system_messages=None,
            user_message="hi",
            messages=[{"role": "user", "content": "hi"}],
            extra_params=None,
            response_content=response_content,
            finish_reason="stop",
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow(),
            duration_ms=1,
            status="success",
        )
    finally:
        db.close()


def _write_embedding_row(ctx: EmbeddingCallContext):
    db = SessionLocal()
    try:
        return get_embedding_logging_service().log_call(
            db,
            ctx=ctx,
            model_type="ollama",
            model_name="bge-m3",
            model_config_id=None,
            text_preview="hello",
            text_chars=5,
            is_batch=False,
            batch_size=None,
            embedding_dim=1024,
            embedding_bytes=4096,
            started_at=datetime.utcnow(),
            finished_at=datetime.utcnow(),
            duration_ms=3,
            status="success",
        )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# LLM 调用日志
# ---------------------------------------------------------------------------

def test_same_context_multiple_llm_calls_all_land_in_db():
    """同一个 context 连写 3 次 —— 3 行都得落库(以前第 2、3 次被 1062 吞掉)。"""
    ctx = _llm_ctx()
    rows = [_write_llm_row(ctx, f"round {i}") for i in range(3)]

    try:
        assert all(r is not None for r in rows), f"有行被丢弃: {rows}"
        call_ids = [r.call_id for r in rows]
        assert len(set(call_ids)) == 3, f"call_id 必须互不相同: {call_ids}"
        # 三行属于同一条 trace
        assert {r.trace_id for r in rows} == {ctx.trace_id}
        # 第一次写入保留 ctx.call_id —— wx-publisher 的跳转链接 /
        # parent_call_id=ctx.call_id 的引用都指着它
        assert rows[0].call_id == ctx.call_id
        # 后续行挂在第一次调用下面
        assert rows[1].parent_call_id == ctx.call_id
        assert rows[2].parent_call_id == ctx.call_id

        db = SessionLocal()
        try:
            persisted = (
                db.query(LLMCallLog)
                .filter(LLMCallLog.trace_id == ctx.trace_id)
                .count()
            )
        finally:
            db.close()
        assert persisted == 3, f"库里应有 3 行,实际 {persisted}"
    finally:
        db = SessionLocal()
        try:
            db.query(LLMCallLog).filter(LLMCallLog.trace_id == ctx.trace_id).delete()
            db.commit()
        finally:
            db.close()


def test_llm_log_call_keeps_ctx_call_id_on_first_write():
    """单次调用时 call_id 仍然是 ctx.call_id(既有契约,不能被改掉)。"""
    ctx = _llm_ctx()
    row = _write_llm_row(ctx, "only once")
    try:
        assert row is not None
        assert row.call_id == ctx.call_id
        assert row.parent_call_id is None
    finally:
        db = SessionLocal()
        try:
            db.query(LLMCallLog).filter(LLMCallLog.call_id == ctx.call_id).delete()
            db.commit()
        finally:
            db.close()


def test_llm_log_call_non_duplicate_error_is_not_retried():
    """非 call_id 唯一键冲突(比如 FK 违约)不能被当成重复键重试。"""
    ctx = _llm_ctx(conversation_id=99999999)  # 不存在的 conversation → FK 违约
    row = _write_llm_row(ctx, "should fail")
    assert row is None, "FK 违约必须照常失败(返回 None),不能被重试成一行"


@pytest.mark.asyncio
async def test_tool_loop_rounds_all_land_in_db():
    """端到端:同一个 context 下跑两轮模型调用 —— 两行都得落库。

    这就是 dashboard chat 带工具时的真实形状:tool loop 每轮调一次模型,
    全部共用同一个 request-level context。以前第 2 轮撞 UNIQUE 索引被吞掉。
    """
    ctx = _llm_ctx(call_type="chat")
    token = set_call_context(ctx)
    try:
        inner = MagicMock()

        async def fake_astream(messages, **kwargs):
            chunk = MagicMock()
            chunk.content = "ok"
            chunk.tool_calls = []
            chunk.response_metadata = {"finish_reason": "stop"}
            chunk.usage_metadata = None
            yield chunk

        inner.astream = fake_astream
        proxy = LoggingChatModel(
            inner, model_type="ollama", model_name="qwen2.5:7b", temperature=0.7,
        )

        for _ in range(2):
            async for _chunk in proxy.astream([HumanMessage(content="hi")]):
                pass

        db = SessionLocal()
        try:
            rows = (
                db.query(LLMCallLog)
                .filter(LLMCallLog.trace_id == ctx.trace_id)
                .all()
            )
            assert len(rows) == 2, f"两轮调用应有两行,实际 {len(rows)}"
            assert len({r.call_id for r in rows}) == 2, "call_id 必须互不相同"
            assert rows[0].call_id == ctx.call_id, "第一轮保留 ctx.call_id"
        finally:
            db.close()
    finally:
        reset_call_context(token)
        db = SessionLocal()
        try:
            db.query(LLMCallLog).filter(LLMCallLog.trace_id == ctx.trace_id).delete()
            db.commit()
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Embedding 调用日志
# ---------------------------------------------------------------------------

def test_embedding_log_call_actually_writes_a_row():
    """embedding_call_logs 以前一行都写不进去(AttributeError 被吞)。"""
    ctx = EmbeddingCallContext(
        call_id=str(uuid.uuid4()),
        trace_id=str(uuid.uuid4()),
        parent_call_id=None,
        call_type="kb_retrieval",
        call_index=0,
        tenant_id=None,
        knowledge_base_id=None,
    )
    row = _write_embedding_row(ctx)
    try:
        assert row is not None, "embedding 日志行必须真的落库"
        assert row.call_id == ctx.call_id
        assert row.trace_id == ctx.trace_id
        assert row.knowledge_base_id is None
        assert row.embedding_dim == 1024
    finally:
        db = SessionLocal()
        try:
            db.query(EmbeddingCallLog).filter(
                EmbeddingCallLog.call_id == ctx.call_id
            ).delete()
            db.commit()
        finally:
            db.close()


def test_same_context_multiple_embedding_calls_all_land_in_db():
    """同一个 embedding context 连写两次 —— 两行都得落库。"""
    ctx = EmbeddingCallContext(
        call_id=str(uuid.uuid4()),
        trace_id=str(uuid.uuid4()),
        parent_call_id=None,
        call_type="kb_retrieval",
        call_index=0,
        tenant_id=None,
        knowledge_base_id=None,
    )
    rows = [_write_embedding_row(ctx) for _ in range(2)]
    try:
        assert all(r is not None for r in rows), f"有行被丢弃: {rows}"
        assert len({r.call_id for r in rows}) == 2
    finally:
        db = SessionLocal()
        try:
            db.query(EmbeddingCallLog).filter(
                EmbeddingCallLog.trace_id == ctx.trace_id
            ).delete()
            db.commit()
        finally:
            db.close()
