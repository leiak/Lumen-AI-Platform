"""Tests for the memory read path (P2-1b).

覆盖课程(phase 14)对**读路径**的硬要求:

- lesson 08 —— core 常驻、recall/archival 按需召回,两条注入路径分开;
- lesson 07 —— **引用契约**:召回必须带 block id,渲染出来要带引用号;
- lesson 09 —— scope 隔离:读哪个 scope 就只能看到哪个 scope 的记忆。

不测 LLM —— 装配是确定性的(lesson 38)。
"""
from __future__ import annotations

import uuid

import pytest

from lumen_models.memory_block import MemoryScope
from lumen_services.memory_blocks import MemoryBlockStore, MemoryHit
from lumen_services.memory_context import (
    CITATION_PREFIX,
    MemoryContext,
    build_memory_context,
    render_core_blocks,
    render_retrieved_blocks,
)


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
def scope_key():
    """每次测试独享的 scope_key —— 避免互相串数据。"""
    return f"mc-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def cleanup(db, scope_key):
    """测试结束清掉本次写进去的行(dev DB 不能留垃圾)。"""
    yield
    from lumen_models.memory_block import AgentMemoryBlock

    db.query(AgentMemoryBlock).filter(
        AgentMemoryBlock.scope_key == scope_key
    ).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def store(db, scope_key, cleanup):
    """MemoryBlockStore + 隔离的 scope_key。"""
    return MemoryBlockStore()


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------


def test_render_core_blocks_keeps_label(db, store, scope_key):
    store.write_core(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        label="persona", content="你是门店运营助理",
    )
    blocks = store.read_core(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key
    )
    text = render_core_blocks(blocks)
    assert "[persona]" in text
    assert "你是门店运营助理" in text
    assert "长期记忆" in text


def test_render_core_blocks_empty_returns_empty_string():
    assert render_core_blocks([]) == ""


def test_render_retrieved_blocks_includes_citation_marker(db, store, scope_key):
    block = store.append(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        block_type="archival", label="fact", content="本月销售额 120 万",
    )
    hits = store.search(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        query="销售额", top_k=3,
    )
    text = render_retrieved_blocks(hits)
    # 引用契约:必须带 block id,模型才能引用。
    assert f"[{CITATION_PREFIX}{block.id}]" in text
    assert "本月销售额 120 万" in text
    assert "溯源" in text


def test_render_retrieved_blocks_empty_returns_empty_string():
    assert render_retrieved_blocks([]) == ""


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------


def test_build_memory_context_with_no_scopes_is_empty(db):
    ctx = build_memory_context(db, tenant_id=1, scopes=[])
    assert ctx.is_empty
    assert ctx.citation_ids == []
    assert ctx.citations == []


def test_build_memory_context_reads_core_and_retrieved(db, store, scope_key):
    store.write_core(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        label="persona", content="你是门店运营助理",
    )
    store.append(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        block_type="archival", label="fact", content="本月销售额 120 万",
    )
    ctx = build_memory_context(
        db,
        tenant_id=1,
        scopes=[(MemoryScope.AGENT, scope_key)],
        query="销售额",
    )
    assert ctx.has_core
    assert ctx.has_retrieved
    assert "你是门店运营助理" in ctx.core_text
    assert "本月销售额 120 万" in ctx.retrieved_text
    assert len(ctx.citation_ids) == 1
    assert ctx.citations[0]["scope"] == MemoryScope.AGENT
    assert ctx.citations[0]["block_id"] == ctx.citation_ids[0]


def test_build_memory_context_does_not_leak_across_scopes(db, store, scope_key):
    """读别的 scope 时,这条记忆一条都不能出现。"""
    store.append(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        block_type="archival", label="fact", content="销售额 120 万",
    )
    ctx = build_memory_context(
        db,
        tenant_id=1,
        scopes=[(MemoryScope.USER, "424242")],
        query="销售额",
    )
    assert ctx.is_empty
    assert ctx.citation_ids == []


def test_build_memory_context_reads_multiple_scopes(db, store, scope_key):
    """一次可以读多个作用域 —— 每个都是显式过滤过的。"""
    other = f"{scope_key}-user"
    store.append(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        block_type="archival", label="fact", content="门店销售额 120 万",
    )
    store.append(
        db, tenant_id=1, scope=MemoryScope.USER, scope_key=other,
        block_type="archival", label="fact", content="用户偏好中文回复",
    )
    ctx = build_memory_context(
        db,
        tenant_id=1,
        scopes=[(MemoryScope.AGENT, scope_key), (MemoryScope.USER, other)],
        query="销售额 中文",
    )
    assert len(ctx.citation_ids) == 2
    scopes = {c["scope"] for c in ctx.citations}
    assert scopes == {MemoryScope.AGENT, MemoryScope.USER}


def test_build_memory_context_top_k_is_shared_across_scopes(db, store, scope_key):
    """top_k 预算跨作用域共享 —— 不是每个 scope 各给 top_k。"""
    other = f"{scope_key}-user"
    for i in range(4):
        store.append(
            db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
            block_type="archival", label="fact", content=f"门店事实 {i}",
        )
        store.append(
            db, tenant_id=1, scope=MemoryScope.USER, scope_key=other,
            block_type="archival", label="fact", content=f"用户事实 {i}",
        )
    ctx = build_memory_context(
        db,
        tenant_id=1,
        scopes=[(MemoryScope.AGENT, scope_key), (MemoryScope.USER, other)],
        query="事实",
        top_k=3,
    )
    assert len(ctx.citation_ids) == 3


def test_build_memory_context_skips_inactive_core_versions(db, store, scope_key):
    """core 只取生效版本 —— 旧版本不能同时注入。"""
    store.write_core(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        label="persona", content="v1",
    )
    store.write_core(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        label="persona", content="v2",
    )
    ctx = build_memory_context(
        db, tenant_id=1, scopes=[(MemoryScope.AGENT, scope_key)]
    )
    assert "v2" in ctx.core_text
    assert "v1" not in ctx.core_text


def test_build_memory_context_ignores_invalidated_retrieval(db, store, scope_key):
    block = store.append(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        block_type="archival", label="fact", content="销售额 120 万",
    )
    store.invalidate(db, tenant_id=1, block_id=block.id, reason="过期")
    ctx = build_memory_context(
        db,
        tenant_id=1,
        scopes=[(MemoryScope.AGENT, scope_key)],
        query="销售额",
    )
    assert ctx.citation_ids == []
    assert not ctx.has_retrieved


def test_build_memory_context_survives_store_failure(db):
    """某个作用域读炸了不能拖垮整轮 —— 降级为空。"""

    class BrokenStore:
        def read_core(self, *args, **kwargs):
            raise RuntimeError("db down")

        def search(self, *args, **kwargs):
            raise RuntimeError("db down")

    ctx = build_memory_context(
        db,
        tenant_id=1,
        scopes=[(MemoryScope.AGENT, "1")],
        store=BrokenStore(),
    )
    assert ctx.is_empty


def test_memory_context_defaults_are_empty():
    ctx = MemoryContext()
    assert ctx.is_empty
    assert ctx.has_core is False
    assert ctx.has_retrieved is False


def test_hit_block_id_is_used_as_citation_id(db, store, scope_key):
    """引用号取自 block id —— 不是随便编的序号。"""
    block = store.append(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        block_type="archival", label="fact", content="销售额 120 万",
    )
    hits = store.search(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        query="销售额", top_k=3,
    )
    assert isinstance(hits[0], MemoryHit)
    assert hits[0].block_id == block.id
