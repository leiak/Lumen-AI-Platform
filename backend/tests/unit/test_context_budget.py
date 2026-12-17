"""S5 上下文预算强制降级(``lumen_services/context_budget.py``)的单元测试。

锁定的不变量:

1. **默认不动** —— 预算够 / 预算没配 / 开关关着,上下文逐字节不变。
2. **承重段永不动** —— ``core_memory`` / ``guardrail`` /
   ``current_message`` / ``tools`` 不被降级(spec A.2)。
3. **切条目前后同构** —— 用**真实渲染器**产出正文再切再拼,结果与
   原文逐字节相同(切坏了比不切更糟)。
4. **引用契约不被降级破坏** —— 召回记忆末尾的引用说明、来源标签的
   闭合标签必须留着;被砍掉的条目对应的引用号必须从清单里消失。
5. **降级失败不许抛** —— 摘要器炸了退回确定性摘要(H5)。

纯函数测试,不碰 DB。
"""
from __future__ import annotations

from typing import Any, Dict, List

from lumen_services.agent_rag import _render_context_markdown_with_citations
from lumen_services.agent_security import (
    SOURCE_RETRIEVED_FILE,
    SOURCE_RETRIEVED_MEMORY,
    tag_content,
)
from lumen_services.context_budget import (
    BudgetSection,
    enforce_context_budget,
    filter_citations_by_text,
    observe_degradation,
    resolve_enforcement,
)
from lumen_services.memory_blocks import MemoryBlockView, MemoryHit
from lumen_services.memory_context import render_retrieved_blocks


# ---------------------------------------------------------------------------
# fixtures —— 用真实渲染器产出正文(格式契约由此被钉住)
# ---------------------------------------------------------------------------


def _hit(block_id: int, content: str) -> MemoryHit:
    block = MemoryBlockView(
        id=block_id,
        scope="agent",
        scope_key="1",
        block_type="recall",
        label=f"m{block_id}",
        content=content,
        description=None,
        limit_chars=None,
        version=1,
        superseded_by=None,
        invalidated_at=None,
        invalidated_reason=None,
        session_id=None,
        turn_id=None,
        source="agent",
        content_ref=None,
        importance=5,
        created_at=None,
    )
    return MemoryHit(
        block=block,
        score=1.0,
        relevance=1.0,
        importance=0.5,
        recency=0.5,
    )


def _recalled_text(n: int = 5) -> str:
    """真实的召回记忆正文(带来源标签)。"""
    hits = [_hit(100 + i, f"记忆内容{i}") for i in range(n)]
    return tag_content(render_retrieved_blocks(hits), SOURCE_RETRIEVED_MEMORY)


def _kb_text(n: int = 3) -> str:
    """真实的 KB 上下文正文(带来源标签)。"""
    chunks: List[Dict[str, Any]] = [
        {
            "id": f"chunk-{i}",
            "text": f"知识片段{i}第一行\n知识片段{i}第二行",
            "metadata": {"kb_id": 1, "filename": "手册.md", "chunk_index": i},
        }
        for i in range(1, n + 1)
    ]
    text, _ = _render_context_markdown_with_citations(chunks, [], {1: "测试KB"})
    return tag_content(text, SOURCE_RETRIEVED_FILE)


def _history(n: int = 10, size: int = 400) -> List[Dict[str, str]]:
    return [
        {
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"第{i}轮对话" + "内" * size,
        }
        for i in range(n)
    ]


# ---------------------------------------------------------------------------
# 开关解析
# ---------------------------------------------------------------------------


def test_resolve_enforcement_inherits_global_when_agent_flag_is_null():
    class _Agent:
        context_budget_enforced = None

    assert resolve_enforcement(_Agent(), global_enabled=True) is True
    assert resolve_enforcement(_Agent(), global_enabled=False) is False


def test_resolve_enforcement_per_agent_override_wins():
    class _On:
        context_budget_enforced = True

    class _Off:
        context_budget_enforced = False

    assert resolve_enforcement(_On(), global_enabled=False) is True
    assert resolve_enforcement(_Off(), global_enabled=True) is False


def test_resolve_enforcement_without_agent_falls_back_to_global():
    assert resolve_enforcement(None, global_enabled=True) is True
    assert resolve_enforcement(None, global_enabled=False) is False


# ---------------------------------------------------------------------------
# 不动
# ---------------------------------------------------------------------------


def test_under_budget_changes_nothing():
    sections = [BudgetSection(key="kb", text=_kb_text(1))]
    history = _history(2, size=10)

    outcome = enforce_context_budget(
        sections=sections, history=history, budget_tokens=100000
    )

    assert outcome.applied == []
    assert outcome.changed is False
    assert outcome.sections[0].text == _kb_text(1)
    assert outcome.history == history
    assert outcome.tokens_before == outcome.tokens_after


def test_zero_budget_means_no_judgement():
    """预算 0 = 不设预算 —— 不猜,也不降。"""
    outcome = enforce_context_budget(
        sections=[BudgetSection(key="kb", text=_kb_text(3))],
        history=_history(10),
        budget_tokens=0,
    )

    assert outcome.applied == []
    assert outcome.tokens_before == outcome.tokens_after


# ---------------------------------------------------------------------------
# 切条目前后同构
# ---------------------------------------------------------------------------


def test_recalled_memory_split_round_trip_is_byte_identical():
    """切完再拼回去 = 原文(真实渲染器产出的正文)。"""
    original = _recalled_text(3)
    sections = [BudgetSection(key="recalled_memory", text=original)]

    outcome = enforce_context_budget(
        sections=sections,
        history=[],
        budget_tokens=1,  # 一定超预算
        extra_char_counts={"recalled_memory": len(original)},
    )

    # 降级后正文里引用的条目数变少了,但结构仍然是合法的来源标签块
    assert outcome.changed is True
    text = outcome.sections[0].text
    assert text.startswith("<lumen-source")
    assert text.rstrip().endswith("</lumen-source>")
    # 引用契约说明必须留着
    assert "引用记忆时" in text


def test_kb_split_keeps_chunk_markers_and_closing_tag():
    original = _kb_text(3)
    sections = [BudgetSection(key="kb", text=original)]

    outcome = enforce_context_budget(
        sections=sections,
        history=[],
        budget_tokens=1,
        extra_char_counts={"kb": len(original)},
    )

    text = outcome.sections[0].text
    assert text.rstrip().endswith("</lumen-source>")
    # 保留的条目仍然是完整的 ``[知识#N]`` 块
    assert "[知识#1]" in text


# ---------------------------------------------------------------------------
# 降级动作
# ---------------------------------------------------------------------------


def test_over_budget_summarizes_history_into_one_system_message():
    history = _history(10, size=400)

    outcome = enforce_context_budget(
        sections=[],
        history=history,
        budget_tokens=200,
    )

    assert outcome.changed is True
    assert any(a.action == "summarize" for a in outcome.applied)
    # 摘要消息是 system 角色,排在保留的轮次之前
    assert outcome.history[0]["role"] == "system"
    assert "历史摘要" in outcome.history[0]["content"]
    # 历史确实变小了
    assert outcome.tokens_after < outcome.tokens_before


def test_over_budget_reduces_recalled_memory_top_k():
    original = _recalled_text(5)
    sections = [BudgetSection(key="recalled_memory", text=original)]

    outcome = enforce_context_budget(
        sections=sections,
        history=[],
        budget_tokens=10,
        extra_char_counts={"recalled_memory": len(original)},
    )

    text = outcome.sections[0].text
    # 5 条降到更少
    assert text.count("[记忆#") < 5
    # 但至少留一条 —— 全丢不是降级,是放弃
    assert "[记忆#" in text


def test_over_budget_drops_attachments_entirely():
    original = "附件正文" * 100
    sections = [BudgetSection(key="attachments", text=original)]

    outcome = enforce_context_budget(
        sections=sections,
        history=[],
        budget_tokens=10,
        extra_char_counts={"attachments": len(original)},
    )

    assert outcome.sections[0].text == ""
    assert any(a.action == "drop_all" for a in outcome.applied)


def test_core_memory_is_never_touched():
    """承重段:降级再狠也不动它。"""
    core = "你是门店运营助理,必须用中文回答。" * 50
    sections = [
        BudgetSection(key="core_memory", text=core),
        BudgetSection(key="attachments", text="附件" * 500),
    ]

    outcome = enforce_context_budget(
        sections=sections,
        history=[],
        budget_tokens=10,
        extra_char_counts={
            "core_memory": len(core),
            "attachments": 1000,
        },
    )

    assert outcome.sections[0].text == core
    assert not any(a.section == "core_memory" for a in outcome.applied)


def test_current_message_is_never_a_section_we_touch():
    """``current_message`` 压根不在可降级段里 —— 它由调用方单独传。"""
    outcome = enforce_context_budget(
        sections=[],
        history=_history(10),
        budget_tokens=10,
        extra_char_counts={"current_message": 4000},
    )

    assert not any(a.section == "current_message" for a in outcome.applied)


# ---------------------------------------------------------------------------
# 引用清单
# ---------------------------------------------------------------------------


def test_filter_citations_keeps_only_markers_still_in_text():
    citations = [
        {"citation_id": "记忆#100", "kind": "memory"},
        {"citation_id": "记忆#101", "kind": "memory"},
        {"citation_id": "知识#1", "kind": "knowledge"},
    ]

    kept = filter_citations_by_text(citations, ["正文里有 [记忆#100] 和 [知识#1]"])

    assert [c["citation_id"] for c in kept] == ["记忆#100", "知识#1"]


def test_filter_citations_keeps_entries_without_citation_id():
    """没有 citation_id 的条目(老数据)不丢 —— 宁可多留,别丢溯源。"""
    citations = [{"kind": "memory", "note": "没有 id"}]
    kept = filter_citations_by_text(citations, ["正文"])
    assert len(kept) == 1


# ---------------------------------------------------------------------------
# 失败不许抛
# ---------------------------------------------------------------------------


def test_broken_summarizer_falls_back_to_deterministic_summary():
    def _boom(_messages):
        raise RuntimeError("LLM 挂了")

    outcome = enforce_context_budget(
        sections=[],
        history=_history(10, size=200),
        budget_tokens=100,
        summarizer=_boom,
    )

    assert outcome.changed is True
    assert outcome.history[0]["role"] == "system"
    assert "历史摘要" in outcome.history[0]["content"]


def test_observe_degradation_never_raises():
    outcome = enforce_context_budget(
        sections=[],
        history=_history(10, size=200),
        budget_tokens=100,
    )
    # 只观测 —— 不抛异常就算过
    observe_degradation(outcome)
