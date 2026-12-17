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


def store_get(db, *, tenant_id, block_id):
    """按 id 取一条记忆行(测试辅助)。"""
    from lumen_models.memory_block import AgentMemoryBlock

    return (
        db.query(AgentMemoryBlock)
        .filter(
            AgentMemoryBlock.id == block_id,
            AgentMemoryBlock.tenant_id == tenant_id,
        )
        .first()
    )


def list_rows(db, *, tenant_id, scope_key):
    """列出某个作用域下的全部记忆行(测试辅助)。"""
    from lumen_models.memory_block import AgentMemoryBlock

    return (
        db.query(AgentMemoryBlock)
        .filter(
            AgentMemoryBlock.tenant_id == tenant_id,
            AgentMemoryBlock.scope_key == scope_key,
        )
        .order_by(AgentMemoryBlock.id.asc())
        .all()
    )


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


def test_render_retrieved_blocks_truncates_long_content(db, store, scope_key):
    """单条太长要截断 —— recall 层存的是原始对话轮次,可能很长。"""
    from lumen_services.memory_context import MAX_SNIPPET_CHARS

    store.append(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        block_type="archival", label="fact", content="长" * (MAX_SNIPPET_CHARS + 200),
    )
    hits = store.search(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        query="长", top_k=3,
    )
    text = render_retrieved_blocks(hits)
    assert "…" in text
    assert text.count("长") == MAX_SNIPPET_CHARS


def test_render_retrieved_blocks_respects_total_budget(db, store, scope_key):
    """整体预算是硬上限 —— 不能把 prompt 撑爆。"""
    from lumen_services.memory_context import MAX_TOTAL_CHARS

    for i in range(20):
        store.append(
            db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
            block_type="archival", label="fact", content=f"事实 {i} " + "x" * 400,
        )
    hits = store.search(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        query="事实", top_k=20,
    )
    text = render_retrieved_blocks(hits)
    # 抬头 + 引用提示 + 内容 ≤ 预算 + 少量余量
    assert len(text) < MAX_TOTAL_CHARS + 200
    # 超预算的部分不再注入 —— 命中的条数少于召回条数
    assert text.count(f"[{CITATION_PREFIX}") < len(hits)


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
    # S3:默认带一份空健康快照(不报错、不是 None)。
    assert ctx.health.core_slots == 0
    assert ctx.health.recall_attempts == 0


def test_build_memory_context_reports_memory_health(db, store, scope_key):
    """S3:装配完要带一份健康快照,并上报到 Prometheus。

    快照的口径:
    - ``core_slots`` = 读到的生效常驻槽位数;
    - ``recall_attempts`` = 1(这一轮确实发起了召回);
    - ``recall_hits`` = 召回条数。
    """
    from lumen_core.metrics import get_metric_value

    store.write_core(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        label="persona", content="你是门店运营助理",
    )
    store.append(
        db, tenant_id=1, scope=MemoryScope.AGENT, scope_key=scope_key,
        block_type="archival", label="fact", content="本月销售额 120 万",
    )

    before_requests = get_metric_value("lumen_memory_recall_requests_total") or 0
    before_hits = get_metric_value("lumen_memory_recall_hits_total") or 0

    ctx = build_memory_context(
        db,
        tenant_id=1,
        scopes=[(MemoryScope.AGENT, scope_key)],
        query="销售额",
    )

    assert ctx.health.core_slots == 1
    assert ctx.health.recall_attempts == 1
    assert ctx.health.recall_hits == 1
    assert ctx.health.stale_hits == 0
    # Prometheus 那边也涨了。
    assert get_metric_value("lumen_memory_recall_requests_total") == before_requests + 1
    assert get_metric_value("lumen_memory_recall_hits_total") == before_hits + 1


def test_build_memory_context_without_scopes_does_not_count_recall(db):
    """没搜索过作用域 = 没发起召回 —— 不能进分母。"""
    from lumen_core.metrics import get_metric_value

    before = get_metric_value("lumen_memory_recall_requests_total") or 0

    ctx = build_memory_context(db, tenant_id=1, scopes=[])

    assert ctx.health.recall_attempts == 0
    assert get_metric_value("lumen_memory_recall_requests_total") == before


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


# ---------------------------------------------------------------------------
# 写路径(P2-1c):raw write
# ---------------------------------------------------------------------------


def test_record_turn_writes_recall_row(db, scope_key, cleanup):
    """raw write:用户这一轮落进 recall 层(session 作用域)。"""
    from lumen_services.memory_context import record_turn

    block_id = record_turn(
        db,
        tenant_id=1,
        conversation_id=scope_key,
        turn_id="42",
        role="user",
        content="我家门店在杭州,销售额 120 万",
    )
    assert block_id is not None
    block = store_get(db, tenant_id=1, block_id=block_id)
    assert block is not None
    assert block.block_type == "recall"
    assert block.scope == MemoryScope.SESSION
    assert block.scope_key == scope_key
    assert block.label == "user_turn"
    assert block.content == "我家门店在杭州,销售额 120 万"
    assert block.session_id == scope_key
    assert block.turn_id == "42"
    # S2:source 规范化成「写入者身份」—— 用户说的话记 "user"。
    assert block.source == "user"


def test_record_turn_labels_assistant_turn(db, scope_key, cleanup):
    from lumen_services.memory_context import record_turn

    block_id = record_turn(
        db, tenant_id=1, conversation_id=scope_key, turn_id="43",
        role="assistant", content="好的,已记录",
    )
    block = store_get(db, tenant_id=1, block_id=block_id)
    assert block.label == "assistant_turn"
    # S2:模型自己说的话记 "agent" —— 跟 "user" 区分开。
    assert block.source == "agent"


def test_record_turn_skips_empty_content(db, scope_key, cleanup):
    from lumen_services.memory_context import record_turn

    assert record_turn(
        db, tenant_id=1, conversation_id=scope_key, turn_id="1",
        role="user", content="   ",
    ) is None


def test_record_turn_prunes_old_rows(db, scope_key, cleanup):
    """raw write 层可再生 —— 超量就删最老的。"""
    from lumen_services.memory_context import record_turn

    for i in range(5):
        record_turn(
            db, tenant_id=1, conversation_id=scope_key, turn_id=str(i),
            role="user", content=f"第 {i} 轮", keep=3,
        )
    rows = list_rows(db, tenant_id=1, scope_key=scope_key)
    assert len(rows) == 3  # keep=3
    assert rows[-1].content == "第 4 轮"  # 最新的一条还在


def test_record_turn_survives_store_failure(db, scope_key, cleanup):
    """写炸了不能拖垮聊天 —— 返回 None,不抛。"""
    from lumen_services.memory_context import record_turn

    class BrokenStore:
        def append(self, *args, **kwargs):
            raise RuntimeError("db down")

        def prune(self, *args, **kwargs):
            return 0

    assert record_turn(
        db, tenant_id=1, conversation_id=scope_key, turn_id="1",
        role="user", content="x", store=BrokenStore(),
    ) is None


def test_written_turn_is_readable_back(db, scope_key, cleanup):
    """端到端:写进去 → 下一轮能召回。"""
    from lumen_services.memory_context import record_turn

    record_turn(
        db, tenant_id=1, conversation_id=scope_key, turn_id="1",
        role="user", content="我家门店在杭州,销售额 120 万",
    )
    ctx = build_memory_context(
        db,
        tenant_id=1,
        scopes=[(MemoryScope.SESSION, scope_key)],
        query="门店 杭州",
    )
    assert ctx.has_retrieved
    assert "我家门店在杭州" in ctx.retrieved_text
    assert len(ctx.citation_ids) == 1
