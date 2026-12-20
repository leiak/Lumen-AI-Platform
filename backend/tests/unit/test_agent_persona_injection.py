"""Regression tests for agent persona injection + KB-failure guardrails.

**事故(2026-12-19)**:同一个 agent,两条聊天管线给出的答案完全不一样:

- 管线 A(``/dashboard/agent`` → ``AgentService.chat``)会注入
  ``agents.prompt_template``,知识库没检索到时会说「文档中未找到」;
- 管线 B(``/dashboard/chat`` → ``POST /api/v1/chat/stream`` →
  ``ChatFeatureService.prepare``)**从来不注入** prompt_template
  (``chat_features.py`` 里 ``prompt_template`` 零引用)。

于是管线 B 在知识库检索失败(超时)拿到**零资料**时,模型没有任何
「不要编造 / 找不到就说找不到」的指令,直接用自己的先验知识写了一篇
数学科普(实测问题:「存在性判定」)。

这些测试锁住:

1. 管线 B 注入 agent 人格(``{{query}}`` 占位符会被替换成用户问题);
2. 没有 agent 时不注入;
3. 检索**失败**(failed)时注入「不要用先验知识编」的指令;
4. 检索**为空**(empty)时**不**注入失败指令 —— 「库里没有」和
   「检索挂了」必须区分开。
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from lumen_schemas.chat import ChatRequest
from lumen_services.chat_features import ChatFeatureService


@pytest.fixture
def feats():
    """A ChatFeatureService whose DB is not used by the paths under test."""
    return ChatFeatureService(db=None, tenant_id=1)


def _request(message="hi"):
    return ChatRequest(message=message)


def _system_contents(ctx):
    from langchain_core.messages import SystemMessage

    return [m.content for m in ctx.messages if isinstance(m, SystemMessage)]


class TestAgentPromptRendering:
    """``render_agent_prompt_template`` —— 人格模板的单一真相源。"""

    def test_none_template_returns_empty(self):
        from lumen_services.agent_prompt import render_agent_prompt_template

        assert render_agent_prompt_template(None, "q") == ""
        assert render_agent_prompt_template("", "q") == ""

    def test_double_brace_placeholder_is_replaced(self):
        from lumen_services.agent_prompt import render_agent_prompt_template

        out = render_agent_prompt_template("用户问的是:{{query}}", "存在性判定")
        assert out == "用户问的是:存在性判定"
        assert "{{query}}" not in out

    def test_single_brace_placeholder_is_replaced(self):
        from lumen_services.agent_prompt import render_agent_prompt_template

        out = render_agent_prompt_template("用户问的是:{query}", "存在性判定")
        assert out == "用户问的是:存在性判定"

    def test_template_without_placeholder_is_unchanged(self):
        from lumen_services.agent_prompt import render_agent_prompt_template

        out = render_agent_prompt_template("你是产品助手", "q")
        assert out == "你是产品助手"

    def test_multiple_occurrences_all_replaced(self):
        from lumen_services.agent_prompt import render_agent_prompt_template

        out = render_agent_prompt_template("{{query}} / {{query}}", "x")
        assert out == "x / x"


class TestPersonaInjection:
    """管线 B(``ChatFeatureService.prepare``)必须注入 agent 人格。"""

    def test_persona_is_injected_when_agent_given(self, feats):
        agent = SimpleNamespace(prompt_template="你是 Lumen 产品助手")
        ctx = feats.prepare(
            history=[], request=_request("存在性判定"), agent=agent
        )
        contents = _system_contents(ctx)
        assert any("你是 Lumen 产品助手" in c for c in contents)

    def test_query_placeholder_is_rendered(self, feats):
        agent = SimpleNamespace(prompt_template="用户问的是:{{query}}")
        ctx = feats.prepare(
            history=[], request=_request("存在性判定"), agent=agent
        )
        contents = _system_contents(ctx)
        assert any("存在性判定" in c and "{{query}}" not in c for c in contents)

    def test_no_persona_when_agent_is_none(self, feats):
        ctx = feats.prepare(history=[], request=_request("hi"))
        contents = _system_contents(ctx)
        assert not any("产品助手" in c for c in contents)

    def test_no_persona_when_agent_has_empty_template(self, feats):
        agent = SimpleNamespace(prompt_template=None)
        ctx = feats.prepare(history=[], request=_request("hi"), agent=agent)
        # 没有 agent 人格 → 不应该凭空多出 system message
        assert _system_contents(ctx) == []

    def test_persona_section_is_recorded_in_section_map(self, feats):
        agent = SimpleNamespace(prompt_template="你是 Lumen 产品助手")
        ctx = feats.prepare(
            history=[], request=_request("hi"), agent=agent
        )
        assert "agent_persona" in ctx.section_map


class TestRetrievalFailureGuardrail:
    """检索失败 → 明确告诉模型「没有资料,别编」。"""

    def _patch_kb(self, monkeypatch, status):
        monkeypatch.setattr(
            "lumen_services.chat_features.build_agent_kb_context_with_citations_status",
            lambda agent_id, query, db, user=None: (None, [], status),
        )

    def test_failed_status_injects_no_fabrication_note(self, feats, monkeypatch):
        self._patch_kb(monkeypatch, "failed")
        ctx = feats.prepare(
            history=[], request=_request("存在性判定"), agent_id=42
        )
        contents = _system_contents(ctx)
        assert any("知识库检索失败" in c for c in contents)
        assert any("不要" in c and "先验知识" in c for c in contents)

    def test_empty_status_does_not_inject_failure_note(self, feats, monkeypatch):
        """「库里确实没有」≠「检索挂了」—— 后者才有失败提示。"""
        self._patch_kb(monkeypatch, "empty")
        ctx = feats.prepare(
            history=[], request=_request("存在性判定"), agent_id=42
        )
        contents = _system_contents(ctx)
        assert not any("知识库检索失败" in c for c in contents)

    def test_ok_status_has_no_failure_note(self, feats, monkeypatch):
        self._patch_kb(monkeypatch, "ok")
        ctx = feats.prepare(
            history=[], request=_request("存在性判定"), agent_id=42
        )
        contents = _system_contents(ctx)
        assert not any("知识库检索失败" in c for c in contents)

    def test_failed_status_section_is_recorded(self, feats, monkeypatch):
        self._patch_kb(monkeypatch, "failed")
        ctx = feats.prepare(
            history=[], request=_request("hi"), agent_id=42
        )
        assert "kb_retrieval_failed" in ctx.section_map


class TestPersonaIsNotDegradable:
    """人格段不可降级 —— 砍掉人格等于换了个 agent。"""

    def test_agent_persona_policy_is_non_degradable(self):
        from lumen_services.context_ledger import SECTION_POLICIES

        policy = SECTION_POLICIES.get("agent_persona")
        assert policy is not None
        assert policy.degradable is False
