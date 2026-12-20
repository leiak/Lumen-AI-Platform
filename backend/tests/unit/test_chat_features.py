"""Unit tests for ChatFeatureService — the pre-LLM preprocessing pipeline."""
import os
import sys
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))


@pytest.fixture
def feats():
    from lumen_services.chat_features import ChatFeatureService
    # db is unused by the methods we test here; pass None safely.
    return ChatFeatureService(db=None, tenant_id=1)


class TestRenderAttachments:
    def test_renders_single_attachment(self, feats):
        from lumen_schemas.chat import AttachmentRef

        atts = [AttachmentRef(
            file_id="x", name="report.txt", size=20,
            mime_type="text/plain", content_text="the body",
        )]
        text = feats._render_attachments(atts)
        assert "report.txt" in text
        assert "text/plain" in text
        assert "20" in text
        assert "the body" in text
        assert "附件" in text  # leading header marker

    def test_renders_multiple_attachments_separated(self, feats):
        from lumen_schemas.chat import AttachmentRef

        atts = [
            AttachmentRef(file_id="a", name="a.txt", size=1, mime_type="text/plain", content_text="A"),
            AttachmentRef(file_id="b", name="b.txt", size=2, mime_type="text/plain", content_text="B"),
        ]
        text = feats._render_attachments(atts)
        assert "A" in text and "B" in text
        assert "a.txt" in text and "b.txt" in text
        assert "\n\n---\n\n" in text  # separator between blocks


class TestRenderSearchResults:
    def test_renders_indexed_results(self, feats):
        from lumen_services.web_search.provider import SearchResult

        results = [
            SearchResult(title="T1", url="https://a", snippet="S1"),
            SearchResult(title="T2", url="https://b", snippet="S2"),
        ]
        text = feats._render_search_results(results)
        # P2-2:编号统一到引用契约的命名空间(网页#N)——
        # 正文里的标记必须和 citations 里的 citation_id 完全一致。
        assert "[网页#1]" in text and "[网页#2]" in text
        assert "https://a" in text and "https://b" in text
        assert "T1" in text and "S1" in text
        assert "联网搜索结果" in text

    def test_empty_results_returns_empty_string(self, feats):
        assert feats._render_search_results([]) == ""


class TestRunWebSearch:
    def test_returns_provider_results(self, feats):
        from lumen_services.web_search.provider import SearchResult

        fake = [SearchResult(title="T", url="u", snippet="s")]
        feats._search_provider = MagicMock()
        feats._search_provider.search.return_value = fake
        out = feats._run_web_search("q")
        assert out == fake
        feats._search_provider.search.assert_called_once_with("q", max_results=5)


class TestPrepare:
    def _request(self, **overrides):
        from lumen_schemas.chat import ChatRequest
        base = {"message": "hi"}
        base.update(overrides)
        return ChatRequest(**base)

    def test_no_toggles_returns_just_user_message(self, feats):
        ctx = feats.prepare(history=[], request=self._request())
        # 0 system messages + 0 history + 1 user
        assert len(ctx.messages) == 1
        from langchain_core.messages import HumanMessage
        assert isinstance(ctx.messages[0], HumanMessage)
        assert ctx.messages[0].content == "hi"
        assert ctx.sources == []

    def test_thinking_injects_system_prompt(self, feats):
        ctx = feats.prepare(history=[], request=self._request(enable_thinking=True))
        from langchain_core.messages import SystemMessage
        sys_msgs = [m for m in ctx.messages if isinstance(m, SystemMessage)]
        assert len(sys_msgs) == 1
        assert "<think>" in sys_msgs[0].content
        assert "深度思考" in sys_msgs[0].content

    def test_attachments_inject_system_message(self, feats):
        from lumen_schemas.chat import AttachmentRef
        ctx = feats.prepare(
            history=[],
            request=self._request(attachments=[
                AttachmentRef(file_id="x", name="a.txt", size=1,
                              mime_type="text/plain", content_text="BODY"),
            ]),
        )
        from langchain_core.messages import SystemMessage, HumanMessage
        # P1-4:附件内容前面多了一条"来源约定"system message,附件本身
        # 带 retrieved_file 标签。
        assert isinstance(ctx.messages[0], SystemMessage)
        assert "内容来源约定" in ctx.messages[0].content
        assert isinstance(ctx.messages[1], SystemMessage)
        assert "BODY" in ctx.messages[1].content
        assert 'source="retrieved_file"' in ctx.messages[1].content
        assert isinstance(ctx.messages[-1], HumanMessage)
        assert ctx.messages[-1].content == "hi"

    def test_web_search_injects_system_and_returns_sources(self, feats):
        from lumen_services.web_search.provider import SearchResult
        feats._run_web_search = MagicMock(return_value=[
            SearchResult(title="T", url="u", snippet="s"),
        ])
        ctx = feats.prepare(
            history=[],
            request=self._request(enable_web_search=True),
        )
        from langchain_core.messages import SystemMessage
        sys_msgs = [m for m in ctx.messages if isinstance(m, SystemMessage)]
        # P1-4:来源约定 + 带 retrieved_web 标签的检索结果
        assert len(sys_msgs) == 2
        assert "T" in sys_msgs[1].content
        assert 'source="retrieved_web"' in sys_msgs[1].content
        assert len(ctx.sources) == 1
        assert ctx.sources[0].title == "T"

    def test_history_is_appended_after_system_messages(self, feats):
        ctx = feats.prepare(
            history=[
                {"role": "user", "content": "old-q"},
                {"role": "assistant", "content": "old-a"},
            ],
            request=self._request(enable_thinking=True),
        )
        from langchain_core.messages import SystemMessage, HumanMessage, AIMessage
        # 1 system + 1 human + 1 ai + 1 human(user message)
        assert isinstance(ctx.messages[0], SystemMessage)
        assert isinstance(ctx.messages[1], HumanMessage)
        assert isinstance(ctx.messages[2], AIMessage)
        assert isinstance(ctx.messages[3], HumanMessage)
        assert ctx.messages[1].content == "old-q"
        assert ctx.messages[2].content == "old-a"
        assert ctx.messages[3].content == "hi"

    def test_toggles_stack_in_order_attachments_then_search_then_thinking(self, feats):
        from lumen_schemas.chat import AttachmentRef
        from lumen_services.web_search.provider import SearchResult
        feats._run_web_search = MagicMock(return_value=[
            SearchResult(title="T", url="u", snippet="s"),
        ])
        ctx = feats.prepare(
            history=[],
            request=self._request(
                enable_thinking=True,
                enable_web_search=True,
                attachments=[AttachmentRef(
                    file_id="x", name="a.txt", size=1,
                    mime_type="text/plain", content_text="BODY",
                )],
            ),
        )
        from langchain_core.messages import SystemMessage
        sys_msgs = [m for m in ctx.messages if isinstance(m, SystemMessage)]
        # P1-4:最前面多一条"来源约定",之后仍是
        # 附件 → 检索 → 深度思考
        assert len(sys_msgs) == 4
        assert "内容来源约定" in sys_msgs[0].content
        # Verify order: attachments first, search second, thinking third
        assert "BODY" in sys_msgs[1].content
        assert "T" in sys_msgs[2].content and "[网页#1]" in sys_msgs[2].content
        assert "深度思考" in sys_msgs[3].content

    def test_prepare_includes_kb_context_when_agent_id_provided(self, feats, monkeypatch):
        """M21: agent_id 传入时,prepare 把 KB context 塞进 system message 末尾。"""
        from lumen_services.chat_features import ChatFeatureService
        from lumen_schemas.chat import ChatRequest

        # Mock KB 检索入口返固定字符串 + 引用清单 + 状态。
        # P2-2:KB 片段走统一引用契约;2026-12-20 起入口多返回一个
        # status(ok / empty / failed),用来区分「没检索到」和「检索挂了」。
        monkeypatch.setattr(
            "lumen_services.chat_features.build_agent_kb_context_with_citations_status",
            lambda agent_id, query, db, user=None: (
                "## Knowledge Context\n[知识#1] [Source: Test KB]\ntest content",
                [
                    {
                        "citation_id": "知识#1",
                        "kind": "knowledge",
                        "ref_id": "chunk-1",
                        "title": "Test KB",
                        "snippet": "test content",
                    }
                ],
                "ok",
            ),
        )

        service = ChatFeatureService(db=None, tenant_id=1)
        request = ChatRequest(
            message="user question",
        )
        ctx = service.prepare(
            history=[],
            request=request,
            agent_id=42,
        )
        # 验证 KB context 是最后一个 system message
        from langchain_core.messages import SystemMessage
        sys_messages = [m for m in ctx.messages if isinstance(m, SystemMessage)]
        assert len(sys_messages) >= 1
        assert "Knowledge Context" in sys_messages[-1].content
        assert "[Source: Test KB]" in sys_messages[-1].content
        # P2-2:统一引用清单里有这条 KB 引用
        assert any(c["citation_id"] == "知识#1" for c in ctx.citations)

    def test_skills_inject_first(self, feats):
        """Skills (layer 0) are prepended as the FIRST SystemMessage in
        prepare(), before attachments / web search / thinking.
        """
        from lumen_services.skill_runner import RenderedSkill, SkillRunner

        fake_skills = [
            RenderedSkill(name="代码优化专家", content="优化代码"),
            RenderedSkill(name="测试工程师", content="写测试"),
        ]
        # M16: chat_features.py now calls SkillRunner.get_active_skills
        # (class method) rather than the module-level shim, so patch the
        # class method directly. Return a (prompts, tools) tuple.
        with patch.object(
            SkillRunner, "get_active_skills", return_value=(fake_skills, [])
        ):
            ctx = feats.prepare(history=[], request=self._request(skill_ids=[11, 12]))

        from langchain_core.messages import SystemMessage, HumanMessage

        # At least 1 system + 1 user message
        assert len(ctx.messages) >= 2
        # Layer 0: the very first message is a SystemMessage
        assert isinstance(ctx.messages[0], SystemMessage)
        content = ctx.messages[0].content
        # Both skill names and contents are rendered, in input order
        assert "【技能:代码优化专家】" in content
        assert "优化代码" in content
        assert "【技能:测试工程师】" in content
        # Skills joined by the standard separator
        assert "\n\n---\n\n" in content
        # The user message is still last
        assert isinstance(ctx.messages[-1], HumanMessage)
        assert ctx.messages[-1].content == "hi"


class TestSearchStatus:
    """`PreparedContext.search_status` distinguishes 4 outcomes so the
    frontend can show the right notice when search did not return results.
    """

    def _request(self, **overrides):
        from lumen_schemas.chat import ChatRequest
        base = {"message": "hi"}
        base.update(overrides)
        return ChatRequest(**base)

    def test_disabled_when_toggle_off(self, feats):
        ctx = feats.prepare(history=[], request=self._request())
        assert ctx.search_status == "disabled"

    def test_empty_when_provider_returns_no_results(self, feats):
        feats._run_web_search = MagicMock(return_value=[])
        ctx = feats.prepare(
            history=[],
            request=self._request(enable_web_search=True),
        )
        assert ctx.search_status == "empty"
        assert ctx.sources == []

    def test_ok_when_provider_returns_results(self, feats):
        from lumen_services.web_search.provider import SearchResult
        feats._run_web_search = MagicMock(return_value=[
            SearchResult(title="T", url="u", snippet="s"),
        ])
        ctx = feats.prepare(
            history=[],
            request=self._request(enable_web_search=True),
        )
        assert ctx.search_status == "ok"
        assert len(ctx.sources) == 1

    def test_error_when_provider_raises(self, feats):
        # Drive provider to raise (not mock _run_web_search, which now
        # propagates exceptions per the new contract).
        feats._search_provider = MagicMock()
        feats._search_provider.search.side_effect = RuntimeError("ddg down")
        ctx = feats.prepare(
            history=[],
            request=self._request(enable_web_search=True),
        )
        assert ctx.search_status == "error"
        assert ctx.sources == []


class TestRunWebSearchContract:
    """Contract change: _run_web_search now propagates provider exceptions
    so prepare() can distinguish "0 results" from "errored out" via
    search_status. Callers (prepare) own the try/except.
    """

    def test_provider_failure_now_raises(self, feats):
        feats._search_provider = MagicMock()
        feats._search_provider.search.side_effect = RuntimeError("ddg down")
        with pytest.raises(RuntimeError):
            feats._run_web_search("q")


class TestSectionMap:
    """S0(2026-12-17 上下文账本):分段计量在**装配期**打标。

    ``PreparedContext.section_map`` = 段名 → 字符数。这是账本的输入 ——
    账本只在"整条 prompt 都拼好了"之后才算得出它有多大。
    """

    def _request(self, **overrides):
        from lumen_schemas.chat import ChatRequest
        base = {"message": "hi"}
        base.update(overrides)
        return ChatRequest(**base)

    def test_section_map_records_current_message(self, feats):
        ctx = feats.prepare(history=[], request=self._request(message="hello"))
        assert ctx.section_map.get("current_message") == len("hello")

    def test_section_map_records_history(self, feats):
        history = [
            {"role": "user", "content": "abc"},
            {"role": "assistant", "content": "de"},
        ]
        ctx = feats.prepare(history=history, request=self._request())
        assert ctx.section_map.get("history") == len("abc") + len("de")

    def test_section_map_records_thinking(self, feats):
        ctx = feats.prepare(
            history=[],
            request=self._request(enable_thinking=True),
        )
        assert ctx.section_map.get("thinking", 0) > 0

    def test_section_map_records_kb(self, feats, monkeypatch):
        monkeypatch.setattr(
            "lumen_services.chat_features.build_agent_kb_context_with_citations_status",
            lambda agent_id, query, db, user=None: (
                "## Knowledge Context\n[知识#1] kb body",
                [
                    {
                        "citation_id": "知识#1",
                        "kind": "knowledge",
                        "ref_id": "chunk-1",
                        "title": "Test KB",
                        "snippet": "kb body",
                    }
                ],
                "ok",
            ),
        )
        ctx = feats.prepare(history=[], request=self._request(), agent_id=42)
        assert ctx.section_map.get("kb", 0) > 0
        # 有数据块 → 护栏也会被计入
        assert ctx.section_map.get("guardrail", 0) > 0

    def test_section_map_is_empty_for_bare_request(self, feats):
        """什么都没开的时候,不该凭空多出段。"""
        ctx = feats.prepare(history=[], request=self._request())
        assert set(ctx.section_map.keys()) == {"current_message"}

    def test_section_map_total_equals_injected_length(self, feats):
        """账本分段总和 = **实际注入**的消息长度(误差 0)。

        spec A.5 第一条验收。账本要是比实际 prompt 大,降级就会算错
        要降多少;要是小,就会以为没超预算。
        """
        ctx = feats.prepare(
            history=[
                {"role": "user", "content": "abc"},
                {"role": "assistant", "content": "de"},
            ],
            request=self._request(enable_thinking=True),
        )
        injected = sum(len(str(m.content)) for m in ctx.messages)
        assert sum(ctx.section_map.values()) == injected

    def test_section_map_total_equals_injected_length_with_attachment(self, feats):
        """带附件时也要对得上 —— 附件是**带标签**注入的,标签占 token。"""
        from lumen_schemas.chat import AttachmentRef

        ctx = feats.prepare(
            history=[],
            request=self._request(attachments=[
                AttachmentRef(file_id="x", name="a.txt", size=1,
                              mime_type="text/plain", content_text="BODY"),
            ]),
        )
        injected = sum(len(str(m.content)) for m in ctx.messages)
        assert sum(ctx.section_map.values()) == injected

    def test_system_role_history_is_not_counted(self, feats):
        """system 角色的历史在装配时被丢了 —— 账本不能把它算进去。"""
        ctx = feats.prepare(
            history=[{"role": "system", "content": "DROP"}],
            request=self._request(),
        )
        assert "history" not in ctx.section_map
        assert "DROP" not in "".join(str(m.content) for m in ctx.messages)
