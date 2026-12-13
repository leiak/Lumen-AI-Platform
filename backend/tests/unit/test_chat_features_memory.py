"""Tests for the memory injection seam in ChatFeatureService (P2-1b).

覆盖读路径接线的三条硬要求:

- **core 常驻** —— core 层永远进 system prompt,且**不打 source tag**
  (信任级别等同 agent 自己的 system prompt);
- **recall / archival 召回** —— 按本轮提问检索,打 ``retrieved_memory``
  标签(P1-4 来源约定),并且触发"内容来源约定"前置提示;
- **引用契约** —— 召回结果带 block id,``PreparedContext.memory_citations``
  把它透出来给前端溯源。

外加 **scope 隔离**:别的作用域的记忆一条都不能进上下文。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from lumen_models.memory_block import MemoryScope
from lumen_services.memory_blocks import MemoryBlockStore


#: 故意用不存在的 agent id —— 这样 KB RAG 那条路径必然空转,
#: 测的就只有记忆这一层,不受知识库状态干扰。
AGENT_ID = 987654321
#: user / session 作用域的 key(这两个作用域只当字符串键用,不做存在性校验)。
USER_ID = "55555"
SESSION_ID = "66666"

#: 测试期间用到的全部 scope_key —— teardown 时一并清掉。
USED_SCOPE_KEYS = (str(AGENT_ID), USER_ID, SESSION_ID)


@pytest.fixture
def db():
    """数据库会话(dev DB)。"""
    from lumen_core.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def cleanup(db):
    """测试结束清掉本次写进去的行(dev DB 不能留垃圾)。"""
    yield
    from lumen_models.memory_block import AgentMemoryBlock

    db.query(AgentMemoryBlock).filter(
        AgentMemoryBlock.scope_key.in_(USED_SCOPE_KEYS)
    ).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def store(db, cleanup):
    """MemoryBlockStore。"""
    return MemoryBlockStore()


@pytest.fixture
def request_obj():
    """一条最小的 ChatRequest。"""
    from lumen_schemas.chat import ChatRequest

    return ChatRequest(message="本月销售额怎么样")


def _service(db, user_id=None):
    from lumen_services.chat_features import ChatFeatureService

    user = SimpleNamespace(id=user_id) if user_id is not None else None
    return ChatFeatureService(db=db, tenant_id=1, user=user)


def _sys_contents(ctx):
    """所有 system message 的正文。"""
    from langchain_core.messages import SystemMessage

    return [m.content for m in ctx.messages if isinstance(m, SystemMessage)]


# ---------------------------------------------------------------------------
# core 常驻
# ---------------------------------------------------------------------------


def test_core_memory_is_always_injected(db, store, request_obj):
    store.write_core(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=str(AGENT_ID),
        label="persona", content="你是门店运营助理",
    )
    ctx = _service(db).prepare(
        history=[], request=request_obj, agent_id=AGENT_ID, conversation_id=None
    )
    assert any("你是门店运营助理" in c for c in _sys_contents(ctx))


def test_core_memory_is_not_source_tagged(db, store, request_obj):
    """core 的信任级别等同 system prompt —— 打 tag 会被来源约定降级。"""
    store.write_core(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=str(AGENT_ID),
        label="persona", content="你是门店运营助理",
    )
    ctx = _service(db).prepare(
        history=[], request=request_obj, agent_id=AGENT_ID, conversation_id=None
    )
    core_msgs = [c for c in _sys_contents(ctx) if "你是门店运营助理" in c]
    assert core_msgs
    assert "<lumen-source" not in core_msgs[0]


# ---------------------------------------------------------------------------
# recall / archival 召回
# ---------------------------------------------------------------------------


def test_recalled_memory_is_injected_with_source_tag(db, store, request_obj):
    store.append(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=str(AGENT_ID),
        block_type="archival", label="fact", content="本月销售额 120 万",
    )
    ctx = _service(db).prepare(
        history=[], request=request_obj, agent_id=AGENT_ID, conversation_id=None
    )
    recalled = [c for c in _sys_contents(ctx) if "本月销售额 120 万" in c]
    assert recalled
    assert 'source="retrieved_memory"' in recalled[0]


def test_recalled_memory_triggers_source_guardrail(db, store, request_obj):
    """召回内容是不可信数据 —— 前面必须插"内容来源约定"。"""
    store.append(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=str(AGENT_ID),
        block_type="archival", label="fact", content="本月销售额 120 万",
    )
    ctx = _service(db).prepare(
        history=[], request=request_obj, agent_id=AGENT_ID, conversation_id=None
    )
    from langchain_core.messages import SystemMessage

    assert isinstance(ctx.messages[0], SystemMessage)
    assert "内容来源约定" in ctx.messages[0].content


def test_core_memory_alone_does_not_trigger_source_guardrail(db, store, request_obj):
    """只有 core(可信配置)时不该多此一举插来源约定。"""
    store.write_core(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=str(AGENT_ID),
        label="persona", content="你是门店运营助理",
    )
    ctx = _service(db).prepare(
        history=[], request=request_obj, agent_id=AGENT_ID, conversation_id=None
    )
    assert not any("内容来源约定" in c for c in _sys_contents(ctx))


def test_recalled_memory_carries_citation_id(db, store, request_obj):
    """引用契约:召回内容带 [记忆#<block_id>],并透出 citations。"""
    block = store.append(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=str(AGENT_ID),
        block_type="archival", label="fact", content="本月销售额 120 万",
    )
    ctx = _service(db).prepare(
        history=[], request=request_obj, agent_id=AGENT_ID, conversation_id=None
    )
    recalled = [c for c in _sys_contents(ctx) if "本月销售额 120 万" in c]
    assert f"[记忆#{block.id}]" in recalled[0]
    assert len(ctx.memory_citations) == 1
    assert ctx.memory_citations[0]["block_id"] == block.id


# ---------------------------------------------------------------------------
# scope 隔离
# ---------------------------------------------------------------------------


def test_memory_from_another_scope_is_not_injected(db, store, request_obj):
    """别的作用域的记忆一条都不能进上下文。"""
    store.append(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=USER_ID,
        block_type="archival", label="fact", content="别的作用域的秘密 999",
    )
    ctx = _service(db).prepare(
        history=[], request=request_obj, agent_id=AGENT_ID, conversation_id=None
    )
    assert not any("别的作用域的秘密 999" in c for c in _sys_contents(ctx))
    assert ctx.memory_citations == []


def test_user_scope_memory_is_injected_for_that_user(db, store, request_obj):
    store.append(
        db, tenant_id=1, scope=MemoryScope.USER, scope_key=USER_ID,
        block_type="archival", label="fact", content="用户偏好中文回复",
    )
    ctx = _service(db, user_id=USER_ID).prepare(
        history=[], request=request_obj, agent_id=None, conversation_id=None
    )
    assert any("用户偏好中文回复" in c for c in _sys_contents(ctx))


def test_session_scope_memory_is_injected_for_that_session(db, store, request_obj):
    store.append(
        db, tenant_id=1, scope=MemoryScope.SESSION, scope_key=SESSION_ID,
        block_type="archival", label="fact", content="本次会话的上下文要点",
    )
    ctx = _service(db).prepare(
        history=[], request=request_obj, agent_id=None, conversation_id=SESSION_ID
    )
    assert any("本次会话的上下文要点" in c for c in _sys_contents(ctx))


# ---------------------------------------------------------------------------
# 降级
# ---------------------------------------------------------------------------


def test_no_db_means_no_memory(request_obj):
    """没有 DB 会话(widget visitor / 单测)—— 直接跳过记忆。"""
    ctx = _service(None).prepare(
        history=[], request=request_obj, agent_id=None, conversation_id=None
    )
    assert ctx.memory_citations == []
    assert len(ctx.messages) == 1


def test_broken_store_degrades_to_no_memory(db, request_obj, monkeypatch):
    """记忆读炸了不能拖垮聊天 —— 降级成"没有记忆"。"""

    def boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(
        "lumen_services.chat_features.build_memory_context", boom
    )
    ctx = _service(db).prepare(
        history=[], request=request_obj, agent_id=AGENT_ID, conversation_id=None
    )
    assert ctx.memory_citations == []
    assert len(ctx.messages) == 1
