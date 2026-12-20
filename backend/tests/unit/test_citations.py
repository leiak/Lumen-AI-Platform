"""P2-2 引用契约的单元测试。

覆盖课程(phase 14)lesson 07 的硬要求:

- **引用契约**:答案里引用检索片段必须带稳定 id,前端能反查回原文;
- 三种来源(记忆 / 知识库 / 联网)用**同一套**标记命名空间;
- 解析是确定性的(lesson 38:判定与执行分离,不调 LLM)。
"""
from __future__ import annotations

import pytest

from lumen_schemas.citations import (
    CITATION_MARKER_RE,
    CITATION_SNIPPET_CHARS,
    KIND_LABELS,
    Citation,
    CitationKind,
    extract_markers,
)


# ---------------------------------------------------------------------------
# 标记解析
# ---------------------------------------------------------------------------


def test_extract_markers_parses_all_three_kinds():
    text = "本店销售额 120 万[记忆#550],详见 [知识#3] 和 [网页#2]。"
    assert extract_markers(text) == ["记忆#550", "知识#3", "网页#2"]


def test_extract_markers_dedupes_and_keeps_order():
    text = "[知识#1] 先看这个,然后 [记忆#7],再回到 [知识#1]"
    markers = extract_markers(text)
    assert markers == ["知识#1", "记忆#7"]
    assert len(markers) == len(set(markers))


def test_extract_markers_empty_text():
    assert extract_markers("") == []
    assert extract_markers("没有引用") == []


def test_extract_markers_ignores_unknown_kinds():
    """只有三种来源是合法标记 —— 别的方括号内容不能被误判。"""
    text = "[引用#1] [Source: KB] [1] [todo]"
    assert extract_markers(text) == []


def test_extract_markers_ignores_malformed_numbers():
    assert extract_markers("[记忆#] [记忆#abc]") == []


def test_marker_regex_covers_declared_kinds():
    """正则必须覆盖 KIND_LABELS 里声明的全部来源 —— 漏一个就静默失效。"""
    for kind in CitationKind.ALL:
        label = KIND_LABELS[kind]
        m = CITATION_MARKER_RE.search(f"[{label}#1]")
        assert m is not None, f"{kind} 的标记没被正则覆盖"


# ---------------------------------------------------------------------------
# Citation
# ---------------------------------------------------------------------------


def test_citation_from_memory_uses_block_id_as_number():
    """记忆用 block_id 当编号 —— 全局唯一且稳定,跨轮次可复现。"""
    c = Citation.from_memory(
        {
            "block_id": 550,
            "label": "fact",
            "scope": "agent",
            "score": 0.7154,
            "snippet": "本店本月销售额 120 万",
        }
    )
    assert c.citation_id == "记忆#550"
    assert c.kind == CitationKind.MEMORY
    assert c.ref_id == "550"
    assert c.title == "记忆 · fact"
    assert c.snippet == "本店本月销售额 120 万"
    assert c.score == pytest.approx(0.7154)


def test_citation_from_memory_handles_missing_block_id():
    c = Citation.from_memory({"label": "x"})
    assert c.ref_id is None
    assert c.citation_id == "记忆#None"


def test_citation_snippet_chars_is_sane():
    """摘要长度有上限 —— 引用清单会长期存进 msg_metadata。"""
    assert 0 < CITATION_SNIPPET_CHARS <= 500


# ---------------------------------------------------------------------------
# 端到端(后端装配层)
# ---------------------------------------------------------------------------


def test_prepare_produces_unified_citations_for_memory_kb_and_web(monkeypatch):
    """三种来源进同一个 citations 列表,标记命名空间统一。"""
    from lumen_schemas.chat import ChatRequest
    from lumen_services.chat_features import ChatFeatureService
    from lumen_services.memory_context import MemoryContext
    from lumen_services.web_search.provider import SearchResult

    fake_ctx = MemoryContext(
        core_text="",
        retrieved_text="[记忆#550] 本店本月销售额 120 万",
        citation_ids=[550],
        citations=[
            {
                "block_id": 550,
                "label": "fact",
                "scope": "agent",
                "score": 0.71,
                "snippet": "本店本月销售额 120 万",
            }
        ],
    )
    monkeypatch.setattr(
        "lumen_services.chat_features.build_memory_context",
        lambda *a, **k: fake_ctx,
    )
    monkeypatch.setattr(
        "lumen_services.chat_features.build_agent_kb_context_with_citations_status",
        lambda *a, **k: (
            "## Knowledge Context\n[知识#1] [Source: KB]\n销售额 120 万",
            [
                {
                    "citation_id": "知识#1",
                    "kind": "knowledge",
                    "ref_id": "chunk-1",
                    "title": "KB · a.pdf",
                    "snippet": "销售额 120 万",
                }
            ],
            "ok",
        ),
    )

    service = ChatFeatureService(db=object(), tenant_id=1)
    service._run_web_search = lambda q: [
        SearchResult(title="T", url="https://a", snippet="S")
    ]

    ctx = service.prepare(
        history=[],
        request=ChatRequest(message="销售额多少", enable_web_search=True),
        agent_id=42,
        conversation_id=99,
    )

    ids = [c["citation_id"] for c in ctx.citations]
    kinds = {c["kind"] for c in ctx.citations}
    assert CitationKind.MEMORY in kinds
    assert CitationKind.WEB in kinds
    assert CitationKind.KNOWLEDGE in kinds
    # 标记格式统一
    for cid in ids:
        assert CITATION_MARKER_RE.search(f"[{cid}]") is not None
    # 记忆引用的编号就是 block_id
    mem = next(c for c in ctx.citations if c["kind"] == CitationKind.MEMORY)
    assert mem["citation_id"] == "记忆#550"
    assert mem["snippet"] == "本店本月销售额 120 万"
    # 网页引用的编号跟正文里注入的编号一致
    web = next(c for c in ctx.citations if c["kind"] == CitationKind.WEB)
    assert web["citation_id"] == "网页#1"
    assert web["url"] == "https://a"


def test_web_citation_number_matches_injected_text():
    """正文里的编号必须和 citations 里的 citation_id 一致 —— 对不上就溯不了源。"""
    from lumen_schemas.chat import ChatRequest
    from lumen_services.chat_features import ChatFeatureService
    from lumen_services.web_search.provider import SearchResult

    service = ChatFeatureService(db=None, tenant_id=1)
    service._run_web_search = lambda q: [
        SearchResult(title="T1", url="https://a", snippet="S1"),
        SearchResult(title="T2", url="https://b", snippet="S2"),
    ]
    ctx = service.prepare(
        history=[],
        request=ChatRequest(message="q", enable_web_search=True),
    )
    rendered = service._render_search_results(
        [SearchResult(title="T1", url="https://a", snippet="S1")]
    )
    assert "[网页#1]" in rendered
    assert ctx.citations[0]["citation_id"] == "网页#1"
    assert ctx.citations[1]["citation_id"] == "网页#2"


def test_no_citations_when_nothing_retrieved():
    from lumen_schemas.chat import ChatRequest
    from lumen_services.chat_features import ChatFeatureService

    service = ChatFeatureService(db=None, tenant_id=1)
    ctx = service.prepare(history=[], request=ChatRequest(message="你好"))
    assert ctx.citations == []


# ---------------------------------------------------------------------------
# 端点层(done 事件 / 消息 metadata)
# ---------------------------------------------------------------------------


def test_done_event_carries_citations_and_markers():
    from lumen_api.v1.chat import _build_done_event

    meta = {
        "citations": [
            {
                "citation_id": "记忆#550",
                "kind": "memory",
                "ref_id": "550",
                "title": "fact",
                "snippet": "销售额 120 万",
            }
        ],
        "citation_markers": ["记忆#550"],
    }
    payload = _build_done_event(meta, conversation_id=1)
    assert payload["citations"] == meta["citations"]
    assert payload["citation_markers"] == ["记忆#550"]


def test_assistant_meta_extracts_markers_from_answer():
    from lumen_api.v1.chat import _build_assistant_meta
    from lumen_schemas.chat import ChatRequest

    class FakeCtx:
        search_status = "disabled"
        sources = []
        skill_names = []
        memory_citations = []
        citations = [
            {"citation_id": "记忆#550", "kind": "memory", "title": "fact"}
        ]

    meta = _build_assistant_meta(
        FakeCtx(), ChatRequest(message="q"), "销售额是 120 万[记忆#550]"
    )
    assert meta["citation_markers"] == ["记忆#550"]
    assert meta["citations"][0]["citation_id"] == "记忆#550"


def test_assistant_meta_without_markers_has_no_marker_field():
    """没引用就不该有 citation_markers 字段 —— 别塞空数组。"""
    from lumen_api.v1.chat import _build_assistant_meta
    from lumen_schemas.chat import ChatRequest

    class FakeCtx:
        search_status = "disabled"
        sources = []
        skill_names = []
        memory_citations = []
        citations = []

    meta = _build_assistant_meta(FakeCtx(), ChatRequest(message="q"), "普通回答")
    assert "citation_markers" not in meta
    assert "citations" not in meta
