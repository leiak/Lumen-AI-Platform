"""Unit tests for ChatService.stream_chat_messages."""
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))


class TestStreamChatMessages:
    @pytest.mark.asyncio
    async def test_yields_chunks_from_model_astream(self):
        """stream_chat_messages should iterate self.chat_model.astream and yield chunk.content."""
        from langchain_core.messages import HumanMessage
        from lumen_services.chat_service import ChatService

        service = ChatService()
        # Fake astream that yields 3 chunks
        async def fake_astream(messages):
            for c in ["He", "llo", "!"]:
                chunk = MagicMock()
                chunk.content = c
                yield chunk
        service.chat_model = MagicMock()
        service.chat_model.astream = fake_astream

        msgs = [HumanMessage(content="hi")]
        out = []
        async for chunk in service.stream_chat_messages(msgs):
            out.append(chunk)
        assert out == ["He", "llo", "!"]

    @pytest.mark.asyncio
    async def test_skips_chunks_with_no_content(self):
        """Some LangChain chunks have content=None (e.g. tool-call-only). Skip them."""
        from langchain_core.messages import HumanMessage
        from lumen_services.chat_service import ChatService

        service = ChatService()
        async def fake_astream(messages):
            for c in [None, "ok", ""]:
                chunk = MagicMock()
                chunk.content = c
                yield chunk
        service.chat_model = MagicMock()
        service.chat_model.astream = fake_astream

        msgs = [HumanMessage(content="hi")]
        out = [c async for c in service.stream_chat_messages(msgs)]
        assert out == ["ok"]


class TestStreamChatLegacyStillWorks:
    @pytest.mark.asyncio
    async def test_legacy_stream_chat_delegates_to_new_method(self):
        """Old stream_chat should still produce output (for agent_team backward compat).
        It must emit a DeprecationWarning inside the generator body — we verify the
        deprecation message string is in the source by introspecting.
        """
        from langchain_core.messages import HumanMessage
        from lumen_services.chat_service import ChatService
        import inspect

        service = ChatService()
        # The legacy method should call stream_chat_messages internally
        src = inspect.getsource(service.stream_chat)
        assert "deprecated" in src.lower()
        assert "stream_chat_messages" in src

        # And it should still produce output end-to-end
        async def fake_astream(messages):
            for c in ["legacy-ok"]:
                chunk = MagicMock()
                chunk.content = c
                yield chunk
        service.chat_model = MagicMock()
        service.chat_model.astream = fake_astream

        out = [c async for c in service.stream_chat(message="x", history=[], tenant_id=1)]
        assert out == ["legacy-ok"]


class TestVerifierModel:
    """P1-3(2026-12-15):裁判模型可以单独配 —— 更便宜 / 更冷。

    锁的是**优先级**:显式配的裁判模型 > agent 自己的模型(温度 0)。
    """

    @staticmethod
    def _capture(monkeypatch) -> list:
        """把 ``create_chat_model`` 换成记录参数的假实现。"""
        calls: list = []

        def _fake(**kwargs):
            calls.append(kwargs)
            return MagicMock(name="fake-model")

        monkeypatch.setattr(
            "lumen_services.chat_service.create_chat_model", _fake,
        )
        return calls

    def test_explicit_verifier_model_wins(self, monkeypatch):
        from lumen_services.chat_service import ChatService

        calls = self._capture(monkeypatch)
        service = ChatService()
        service.set_model(
            model_type="ollama", model_name="agent-model",
            base_url=None, api_key=None, temperature=0.7,
        )
        service.set_verifier_model(
            model_type="ollama", model_name="cheap-critic-model",
            base_url=None, api_key=None, timeout=60,
        )
        service._build_verifier()

        assert calls, "校验器应该单独构造一个模型"
        assert calls[-1]["model_name"] == "cheap-critic-model"
        # 裁判要稳 —— 温度固定 0,不受 agent 的温度影响。
        assert calls[-1]["temperature"] == 0.0
        assert calls[-1]["timeout"] == 60

    def test_falls_back_to_agent_model(self, monkeypatch):
        from lumen_services.chat_service import ChatService

        calls = self._capture(monkeypatch)
        service = ChatService()
        service.set_model(
            model_type="ollama", model_name="agent-model",
            base_url=None, api_key=None, temperature=0.7,
        )
        service._build_verifier()

        assert calls, "校验器应该另起一个 temperature=0 的模型"
        assert calls[-1]["model_name"] == "agent-model"
        assert calls[-1]["temperature"] == 0.0

    def test_verifier_disabled_returns_none(self, monkeypatch):
        from lumen_services.chat_service import ChatService

        class _FakeSettings:
            AGENT_VERIFIER_ENABLED = False
            AGENT_VERIFIER_MAX_ROUNDS = 4

        monkeypatch.setattr(
            "lumen_services.chat_service.settings", _FakeSettings(),
        )
        service = ChatService()
        assert service._build_verifier() is None

    def test_verifier_model_construction_failure_falls_back(self, monkeypatch):
        """裁判模型构造炸了 → 退回 agent 的模型,不能让聊天挂掉。"""
        from lumen_services.chat_service import ChatService

        service = ChatService()
        # 先用真的 create_chat_model 记下 agent 的模型参数。
        service.set_model(
            model_type="ollama", model_name="agent-model",
            base_url=None, api_key=None, temperature=0.7,
        )
        agent_model = service.chat_model

        def _boom(**kwargs):
            raise RuntimeError("模型不可用")

        monkeypatch.setattr(
            "lumen_services.chat_service.create_chat_model", _boom,
        )
        verifier = service._build_verifier()
        assert verifier is not None
        assert verifier.model is agent_model
