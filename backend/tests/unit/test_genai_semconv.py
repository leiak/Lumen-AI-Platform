"""P0-1(2026-12-12):OTel GenAI 语义约定(``gen_ai.*``)对齐的单测。

背景:本项目原本只有自定义的 ``chat.*`` / ``llm.*`` / ``retrieval.*``
attribute,Langfuse / Phoenix / Opik 这类 GenAI 可观测后端读不懂。P0-1 把
``gen_ai.*`` 叠加上去(项目自有 attribute 保留 —— 既有看板和测试在用)。

本文件锁住的契约:

1. ``genai_semconv`` 纯函数:provider 映射 / usage 改名 / content opt-in
2. ``chat.stream`` span 的 ``gen_ai.operation.name``:带工具 = invoke_agent,
   不带工具 = chat
3. 每次工具执行产生一个 ``execute_tool`` 子 span,带 tool.name / tool.call.id
4. 工具入参 / 出参**默认不进 span**(PII + 注入内容),只有开了
   ``GEN_AI_CONTENT_OPT_IN`` 才写
5. ``llm.chat`` span 带 ``gen_ai.request.model`` / ``gen_ai.provider.name``
6. ``on_tool_step`` 回调能拿到完整的步骤描述
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

import pytest

from lumen_core import otel
from lumen_core.genai_semconv import (
    GEN_AI_CONTENT_OPT_IN,
    GEN_AI_OPERATION_NAME,
    GEN_AI_PROVIDER_NAME,
    GEN_AI_REQUEST_MODEL,
    GEN_AI_TOOL_CALL_ID,
    GEN_AI_TOOL_NAME,
    GEN_AI_USAGE_INPUT_TOKENS,
    GEN_AI_USAGE_OUTPUT_TOKENS,
    GEN_AI_USAGE_TOTAL_TOKENS,
    OP_CHAT,
    OP_EXECUTE_TOOL,
    OP_INVOKE_AGENT,
    apply_attrs,
    build_agent_attrs,
    build_model_attrs,
    build_tool_attrs,
    build_usage_attrs,
    content_opt_in,
    provider_name,
)
from lumen_core.tracing import clear_trace_id


# ---------------------------------------------------------------------------
# Fixture:每 test 一个干净的 TracerProvider + InMemorySpanExporter
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _otel_test_env(monkeypatch):
    """reset OTel → 起一个干净的 TracerProvider + InMemorySpanExporter。"""
    otel.reset_for_test()
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    # content opt-in 默认关 —— 每个 test 都从"关"出发,需要开的自己开
    monkeypatch.delenv(GEN_AI_CONTENT_OPT_IN, raising=False)

    in_mem = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(in_mem))
    trace.set_tracer_provider(provider)
    clear_trace_id()

    yield in_mem

    try:
        provider.shutdown()
    except Exception:
        pass
    otel.reset_for_test()


def _spans_by_name(in_mem, name: str) -> list:
    return [s for s in in_mem.get_finished_spans() if s.name == name]


def _spans_by_prefix(in_mem, prefix: str) -> list:
    return [s for s in in_mem.get_finished_spans() if s.name.startswith(prefix)]


# ---------------------------------------------------------------------------
# Fake 模型 / 工具
# ---------------------------------------------------------------------------


class _FakeTool:
    """最小 LangChain BaseTool 替身 —— 只要有 .name 和 .run(args)。"""

    def __init__(self, name: str, result: str = "tool-ok"):
        self.name = name
        self.description = f"fake tool {name}"
        self._result = result
        self.calls: list[dict] = []

    def run(self, args):
        self.calls.append(args)
        return self._result


class _FakeResponse:
    def __init__(self, content: str = "", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []
        self.response_metadata = {"model": "fake-model-1"}


class _FakeChatModel:
    """第一轮返回 tool_calls,第二轮返回最终答案。"""

    model = "fake-model"
    model_name = "fake-model"

    def __init__(self, tool_calls=None):
        self._tool_calls = tool_calls or []
        self._rounds = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kwargs):
        self._rounds += 1
        if self._rounds == 1:
            return _FakeResponse(tool_calls=self._tool_calls)
        return _FakeResponse(content="final answer")


# ===========================================================================
# Part 1: genai_semconv 纯函数
# ===========================================================================


def test_provider_name_maps_known_types():
    """已知 model_type → semconv provider.name。"""
    assert provider_name("ollama") == "ollama"
    assert provider_name("openai") == "openai"
    assert provider_name("anthropic") == "anthropic"
    assert provider_name("azure") == "azure.ai.openai"
    assert provider_name("azure_openai") == "azure.ai.openai"


def test_provider_name_passthrough_and_fallback():
    """未识别类型原样小写;None / 空串 → 'unknown'。"""
    assert provider_name("minimax") == "minimax"
    assert provider_name("ZHIPU") == "zhipu"
    assert provider_name(None) == "unknown"
    assert provider_name("") == "unknown"
    assert provider_name("   ") == "unknown"


def test_build_usage_attrs_renames_to_semconv():
    """项目内 prompt_tokens/completion_tokens → semconv input/output。"""
    attrs = build_usage_attrs(
        {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30}
    )
    assert attrs[GEN_AI_USAGE_INPUT_TOKENS] == 10
    assert attrs[GEN_AI_USAGE_OUTPUT_TOKENS] == 20
    assert attrs[GEN_AI_USAGE_TOTAL_TOKENS] == 30


def test_build_usage_attrs_accepts_semconv_style_keys():
    """已经是 input/output 的 key 也能吃。"""
    attrs = build_usage_attrs({"input_tokens": 1, "output_tokens": 2})
    assert attrs[GEN_AI_USAGE_INPUT_TOKENS] == 1
    assert attrs[GEN_AI_USAGE_OUTPUT_TOKENS] == 2
    # 没给 total 时补一个
    assert attrs[GEN_AI_USAGE_TOTAL_TOKENS] == 3


def test_build_usage_attrs_empty_is_empty():
    """拿不到 usage 就返回空 dict —— 不写 0(0 和"没测到"是两回事)。"""
    assert build_usage_attrs(None) == {}
    assert build_usage_attrs({}) == {}


def test_build_model_agent_tool_attrs():
    """三个 attribute 组装函数只写有值的 key。"""
    assert build_model_attrs(provider="ollama", request_model="qwen2.5:7b") == {
        GEN_AI_PROVIDER_NAME: "ollama",
        GEN_AI_REQUEST_MODEL: "qwen2.5:7b",
    }
    assert build_model_attrs(provider=None, request_model=None) == {}

    assert build_agent_attrs(agent_id=7, conversation_id=3) == {
        "gen_ai.agent.id": "7",
        "gen_ai.conversation.id": "3",
    }
    assert build_agent_attrs() == {}

    assert build_tool_attrs(tool_name="echo", tool_call_id="c1") == {
        GEN_AI_TOOL_NAME: "echo",
        GEN_AI_TOOL_CALL_ID: "c1",
    }


def test_content_opt_in_defaults_off(monkeypatch):
    """默认不写 prompt / completion 正文。"""
    monkeypatch.delenv(GEN_AI_CONTENT_OPT_IN, raising=False)
    assert content_opt_in() is False
    monkeypatch.setenv(GEN_AI_CONTENT_OPT_IN, "1")
    assert content_opt_in() is True
    monkeypatch.setenv(GEN_AI_CONTENT_OPT_IN, "true")
    assert content_opt_in() is True
    monkeypatch.setenv(GEN_AI_CONTENT_OPT_IN, "0")
    assert content_opt_in() is False
    monkeypatch.setenv(GEN_AI_CONTENT_OPT_IN, "nonsense")
    assert content_opt_in() is False


def test_apply_attrs_never_raises():
    """坏 span 不该把业务打挂。"""

    class _BrokenSpan:
        def set_attribute(self, key, value):
            raise RuntimeError("boom")

    apply_attrs(_BrokenSpan(), {"a": 1})  # 不抛
    apply_attrs(None, {"a": 1})  # 不抛
    apply_attrs(object(), {})  # 不抛


# ===========================================================================
# Part 2: chat.stream span 的 gen_ai.operation.name
# ===========================================================================


def test_chat_stream_span_operation_name_is_chat_without_tools(_otel_test_env):
    """不带工具 = 普通 chat。"""
    from lumen_services.chat_service import ChatService

    service = ChatService.__new__(ChatService)
    service.chat_model = _FakeChatModel()

    async def _consume():
        out = []
        async for chunk in service.stream_chat_messages(
            [{"role": "user", "content": "hi"}]
        ):
            out.append(chunk)
        return out

    asyncio.run(_consume())

    spans = _spans_by_name(_otel_test_env, "chat.stream")
    assert len(spans) == 1
    attrs = dict(spans[0].attributes or {})
    assert attrs[GEN_AI_OPERATION_NAME] == OP_CHAT


def test_chat_stream_span_operation_name_is_invoke_agent_with_tools(_otel_test_env):
    """带工具 = 一次 agent 回合(invoke_agent)。"""
    from lumen_services.chat_service import ChatService

    tool = _FakeTool("echo")
    service = ChatService.__new__(ChatService)
    service.chat_model = _FakeChatModel(
        tool_calls=[{"name": "echo", "args": {"x": 1}, "id": "call_1"}]
    )

    async def _consume():
        out = []
        async for chunk in service.stream_chat_messages(
            [{"role": "user", "content": "hi"}], tools=[tool]
        ):
            out.append(chunk)
        return out

    asyncio.run(_consume())

    spans = _spans_by_name(_otel_test_env, "chat.stream")
    assert len(spans) == 1
    attrs = dict(spans[0].attributes or {})
    assert attrs[GEN_AI_OPERATION_NAME] == OP_INVOKE_AGENT


# ===========================================================================
# Part 3: execute_tool 子 span
# ===========================================================================


def test_execute_tool_span_is_created(_otel_test_env):
    """每次工具执行产生一个 execute_tool span,带 tool.name / call.id。"""
    from lumen_services.chat_service import ChatService

    tool = _FakeTool("echo", result="echoed")
    service = ChatService.__new__(ChatService)
    service.chat_model = _FakeChatModel(
        tool_calls=[{"name": "echo", "args": {"x": 1}, "id": "call_1"}]
    )

    async def _consume():
        out = []
        async for chunk in service.stream_chat_messages(
            [{"role": "user", "content": "hi"}], tools=[tool]
        ):
            out.append(chunk)
        return out

    chunks = asyncio.run(_consume())
    assert "".join(chunks) == "final answer"

    tool_spans = _spans_by_prefix(_otel_test_env, "execute_tool")
    assert len(tool_spans) == 1
    assert tool_spans[0].name == "execute_tool echo"
    attrs = dict(tool_spans[0].attributes or {})
    assert attrs[GEN_AI_OPERATION_NAME] == OP_EXECUTE_TOOL
    assert attrs[GEN_AI_TOOL_NAME] == "echo"
    assert attrs[GEN_AI_TOOL_CALL_ID] == "call_1"
    assert attrs["tool.ok"] is True
    assert attrs["tool.duration_ms"] >= 0

    # 工具确实被调用了
    assert tool.calls == [{"x": 1}]


def test_execute_tool_span_records_error(_otel_test_env):
    """工具抛错 → span 标 tool.ok=False,但 agent 循环不炸。"""
    from lumen_services.chat_service import ChatService

    class _BoomTool(_FakeTool):
        def run(self, args):
            raise RuntimeError("tool blew up")

    tool = _BoomTool("boom")
    service = ChatService.__new__(ChatService)
    service.chat_model = _FakeChatModel(
        tool_calls=[{"name": "boom", "args": {}, "id": "call_x"}]
    )

    async def _consume():
        out = []
        async for chunk in service.stream_chat_messages(
            [{"role": "user", "content": "hi"}], tools=[tool]
        ):
            out.append(chunk)
        return out

    chunks = asyncio.run(_consume())
    assert "".join(chunks) == "final answer"

    tool_spans = _spans_by_prefix(_otel_test_env, "execute_tool")
    assert len(tool_spans) == 1
    attrs = dict(tool_spans[0].attributes or {})
    assert attrs["tool.ok"] is False
    assert attrs["tool.error_type"] == "RuntimeError"


def test_execute_tool_span_missing_tool_is_marked(_otel_test_env):
    """模型报了个不存在的工具 → tool.ok=False,error_type=tool_not_found。"""
    from lumen_services.chat_service import ChatService

    service = ChatService.__new__(ChatService)
    service.chat_model = _FakeChatModel(
        tool_calls=[{"name": "ghost", "args": {}, "id": "call_g"}]
    )

    async def _consume():
        out = []
        async for chunk in service.stream_chat_messages(
            [{"role": "user", "content": "hi"}], tools=[_FakeTool("echo")]
        ):
            out.append(chunk)
        return out

    asyncio.run(_consume())

    tool_spans = _spans_by_prefix(_otel_test_env, "execute_tool")
    assert len(tool_spans) == 1
    attrs = dict(tool_spans[0].attributes or {})
    assert attrs["tool.ok"] is False
    assert attrs["tool.error_type"] == "tool_not_found"


def test_tool_arguments_are_not_in_span_by_default(_otel_test_env):
    """工具入参 / 出参默认不进 span(PII + 注入内容)。"""
    from lumen_services.chat_service import ChatService

    tool = _FakeTool("echo", result="SECRET-RESULT")
    service = ChatService.__new__(ChatService)
    service.chat_model = _FakeChatModel(
        tool_calls=[{"name": "echo", "args": {"password": "SECRET-ARG"}, "id": "c1"}]
    )

    async def _consume():
        async for _ in service.stream_chat_messages(
            [{"role": "user", "content": "hi"}], tools=[tool]
        ):
            pass

    asyncio.run(_consume())

    tool_spans = _spans_by_prefix(_otel_test_env, "execute_tool")
    assert len(tool_spans) == 1
    dumped = str(dict(tool_spans[0].attributes or {}))
    assert "SECRET-ARG" not in dumped
    assert "SECRET-RESULT" not in dumped


def test_tool_arguments_are_in_span_when_opt_in(_otel_test_env, monkeypatch):
    """开了 GEN_AI_CONTENT_OPT_IN 才写 —— 这时是显式的选择。"""
    from lumen_services.chat_service import ChatService

    monkeypatch.setenv(GEN_AI_CONTENT_OPT_IN, "1")
    tool = _FakeTool("echo", result="SECRET-RESULT")
    service = ChatService.__new__(ChatService)
    service.chat_model = _FakeChatModel(
        tool_calls=[{"name": "echo", "args": {"password": "SECRET-ARG"}, "id": "c1"}]
    )

    async def _consume():
        async for _ in service.stream_chat_messages(
            [{"role": "user", "content": "hi"}], tools=[tool]
        ):
            pass

    asyncio.run(_consume())

    tool_spans = _spans_by_prefix(_otel_test_env, "execute_tool")
    assert len(tool_spans) == 1
    attrs = dict(tool_spans[0].attributes or {})
    assert "SECRET-ARG" in attrs.get("tool.arguments", "")
    assert "SECRET-RESULT" in attrs.get("tool.result", "")


# ===========================================================================
# Part 4: on_tool_step 回调
# ===========================================================================


def test_on_tool_step_callback_receives_step(_otel_test_env):
    """回调能拿到完整的步骤描述(前端透明度 / 后续落库都靠它)。"""
    from lumen_services.chat_service import ChatService

    tool = _FakeTool("echo", result="echoed")
    service = ChatService.__new__(ChatService)
    service.chat_model = _FakeChatModel(
        tool_calls=[{"name": "echo", "args": {"x": 1}, "id": "call_1"}]
    )

    steps: list[dict] = []

    async def _consume():
        async for _ in service.stream_chat_messages(
            [{"role": "user", "content": "hi"}],
            tools=[tool],
            on_tool_step=steps.append,
        ):
            pass

    asyncio.run(_consume())

    assert len(steps) == 1
    step = steps[0]
    assert step["index"] == 0
    assert step["name"] == "echo"
    assert step["call_id"] == "call_1"
    assert step["args"] == {"x": 1}
    assert step["ok"] is True
    assert step["error"] is None
    assert step["duration_ms"] >= 0
    assert "echoed" in step["result_preview"]


def test_on_tool_step_callback_failure_does_not_break_the_loop(_otel_test_env):
    """回调炸了不能打断 agent 循环。"""
    from lumen_services.chat_service import ChatService

    tool = _FakeTool("echo")
    service = ChatService.__new__(ChatService)
    service.chat_model = _FakeChatModel(
        tool_calls=[{"name": "echo", "args": {}, "id": "c1"}]
    )

    def _boom(_step):
        raise RuntimeError("push failed")

    async def _consume():
        out = []
        async for chunk in service.stream_chat_messages(
            [{"role": "user", "content": "hi"}],
            tools=[tool],
            on_tool_step=_boom,
        ):
            out.append(chunk)
        return out

    chunks = asyncio.run(_consume())
    assert "".join(chunks) == "final answer"


# ===========================================================================
# Part 5: llm.chat span 的 gen_ai 属性
# ===========================================================================


def test_llm_chat_span_has_genai_model_attrs(_otel_test_env):
    """llm.chat span 带 gen_ai.request.model + gen_ai.provider.name。"""
    from lumen_services.llm_tracing import finish_chat_span, record_chat_span

    span, t0 = record_chat_span(
        model="qwen2.5:7b",
        call_kind="invoke",
        messages_count=2,
        provider=provider_name("ollama"),
    )
    finish_chat_span(span, t0)

    spans = _spans_by_name(_otel_test_env, "llm.chat")
    assert len(spans) == 1
    attrs = dict(spans[0].attributes or {})
    assert attrs[GEN_AI_OPERATION_NAME] == OP_CHAT
    assert attrs[GEN_AI_REQUEST_MODEL] == "qwen2.5:7b"
    assert attrs[GEN_AI_PROVIDER_NAME] == "ollama"
    # 项目自有 attribute 保留(既有看板在用)
    assert attrs["llm.model"] == "qwen2.5:7b"
    assert attrs["llm.call_kind"] == "invoke"


def test_llm_chat_span_writes_usage_and_response_model(_otel_test_env):
    """finish 时补 usage + response model。"""
    from lumen_services.llm_tracing import finish_chat_span, record_chat_span

    class _Resp:
        content = "hi"
        response_metadata = {"model": "qwen2.5:7b-instruct"}
        usage_metadata = {
            "input_tokens": 11,
            "output_tokens": 22,
            "total_tokens": 33,
        }

    span, t0 = record_chat_span(
        model="qwen2.5:7b", call_kind="invoke", provider="ollama"
    )
    finish_chat_span(span, t0, response=_Resp())

    spans = _spans_by_name(_otel_test_env, "llm.chat")
    attrs = dict(spans[0].attributes or {})
    assert attrs[GEN_AI_USAGE_INPUT_TOKENS] == 11
    assert attrs[GEN_AI_USAGE_OUTPUT_TOKENS] == 22
    assert attrs[GEN_AI_USAGE_TOTAL_TOKENS] == 33
    assert attrs["gen_ai.response.model"] == "qwen2.5:7b-instruct"
