"""Tests for the P0-4 agent stop conditions.

Three layers:

1. ``lumen_services.agent_stop`` — the stop policy / controller (pure).
2. ``ChatService.stream_chat_messages`` — the loop honours the policy and
   reports why it stopped.
3. ``POST /chat/stream`` — the stop reason lands in ``agent_runs.extra``.
"""
import asyncio

import pytest


# ————————————————————————————————————————————————————————————
# 1. StopController / StopPolicy / round_signature
# ————————————————————————————————————————————————————————————

def test_budget_is_exhausted_after_max_rounds():
    from lumen_services.agent_stop import StopController, StopPolicy

    c = StopController(policy=StopPolicy(max_tool_rounds=3, no_progress_rounds=0))
    assert c.budget_exhausted() is False
    c.record_round("sig-a")
    assert c.budget_exhausted() is False
    c.record_round("sig-b")
    c.record_round("sig-c")
    assert c.budget_exhausted() is True
    assert c.tool_rounds == 3


def test_identical_rounds_count_as_no_progress():
    from lumen_services.agent_stop import StopController, StopPolicy

    c = StopController(policy=StopPolicy(max_tool_rounds=10, no_progress_rounds=2))
    c.record_round("same")
    assert c.consecutive_no_progress == 0  # 第一轮总是"有进展"
    assert c.no_progress_reached is False
    c.record_round("same")
    assert c.consecutive_no_progress == 1
    assert c.no_progress_reached is False
    c.record_round("same")
    assert c.consecutive_no_progress == 2
    assert c.no_progress_reached is True


def test_different_round_resets_no_progress_counter():
    from lumen_services.agent_stop import StopController, StopPolicy

    c = StopController(policy=StopPolicy(max_tool_rounds=10, no_progress_rounds=2))
    c.record_round("a")
    c.record_round("a")
    assert c.consecutive_no_progress == 1
    c.record_round("b")
    assert c.consecutive_no_progress == 0
    assert c.no_progress_reached is False


def test_no_progress_check_can_be_disabled():
    from lumen_services.agent_stop import StopController, StopPolicy

    c = StopController(policy=StopPolicy(max_tool_rounds=10, no_progress_rounds=0))
    for _ in range(20):
        c.record_round("same")
    assert c.consecutive_no_progress == 19
    assert c.no_progress_reached is False


def test_signal_truncated_flag():
    from lumen_services.agent_stop import (
        STOP_BUDGET_EXHAUSTED,
        STOP_MODEL_DONE,
        StopController,
        StopPolicy,
    )

    c = StopController(policy=StopPolicy(max_tool_rounds=1))
    assert c.signal(STOP_MODEL_DONE).truncated is False
    assert c.signal(STOP_MODEL_DONE).notice == ""
    sig = c.signal(STOP_BUDGET_EXHAUSTED, detail="x")
    assert sig.truncated is True
    assert "最大工具调用轮次" in sig.notice


def test_stop_signal_to_dict_shape():
    from lumen_services.agent_stop import STOP_NO_PROGRESS, StopController

    c = StopController()
    d = c.signal(STOP_NO_PROGRESS, detail="identical_rounds=3").to_dict()
    assert d["reason"] == STOP_NO_PROGRESS
    assert d["truncated"] is True
    assert d["tool_rounds"] == 0
    assert d["detail"] == "identical_rounds=3"


def test_round_signature_detects_identical_rounds():
    from lumen_services.agent_stop import round_signature

    a = round_signature([{"name": "t", "args": {"x": 1}, "result": "r"}])
    b = round_signature([{"name": "t", "args": {"x": 1}, "result": "r"}])
    c = round_signature([{"name": "t", "args": {"x": 2}, "result": "r"}])
    d = round_signature([{"name": "t", "args": {"x": 1}, "result": "other"}])
    assert a == b
    assert a != c
    assert a != d
    assert round_signature([]) is None


def test_stop_policy_reads_settings():
    from lumen_core.config import settings
    from lumen_services.agent_stop import StopPolicy

    policy = StopPolicy.from_settings()
    assert policy.max_tool_rounds == settings.AGENT_MAX_TOOL_ROUNDS
    assert policy.no_progress_rounds == settings.AGENT_NO_PROGRESS_ROUNDS


def test_default_settings_keep_previous_budget():
    """默认值必须和改造前的硬编码一致(5 轮),否则线上行为会突变。"""
    from lumen_core.config import settings

    assert settings.AGENT_MAX_TOOL_ROUNDS == 5
    assert settings.AGENT_NO_PROGRESS_ROUNDS == 3


# ————————————————————————————————————————————————————————————
# 2. ChatService —— 循环真的按策略停
# ————————————————————————————————————————————————————————————

class _Resp:
    def __init__(self, content: str = "", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []
        self.response_metadata = {"model": "fake-model"}
        self.usage_metadata = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}


class _AlwaysToolCallingModel:
    """每次调用都要求工具 —— 用来把预算/空转检测逼出来。"""

    model = "fake-model"
    model_name = "fake-model"

    def __init__(self, result: str = "tool-output", content: str = ""):
        self._result = result
        self._content = content
        self.calls = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kwargs):
        self.calls += 1
        return _Resp(
            content=self._content,
            tool_calls=[{"name": "echo", "args": {"x": 1}, "id": f"call_{self.calls}"}],
        )


class _AnswerAfterModel:
    """前 N 次要工具,之后给最终答案。"""

    model = "fake-model"
    model_name = "fake-model"

    def __init__(self, tool_rounds: int = 1, answer: str = "final answer"):
        self._tool_rounds = tool_rounds
        self._answer = answer
        self.calls = 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kwargs):
        self.calls += 1
        if self.calls <= self._tool_rounds:
            return _Resp(tool_calls=[{"name": "echo", "args": {"x": 1}, "id": f"c{self.calls}"}])
        return _Resp(content=self._answer)


class _EchoTool:
    def __init__(self, result: str = "tool-output"):
        self.name = "echo"
        self._result = result

    def run(self, args):
        return self._result


class _Chunk:
    """astream 用的最小 chunk 对象(只要 .content)。"""

    def __init__(self, content: str):
        self.content = content


def _service(model):
    from lumen_services.chat_service import ChatService

    svc = ChatService.__new__(ChatService)
    svc.chat_model = model
    return svc


def _collect(svc, tools, **kwargs):
    """跑一轮,返回 (输出的 chunk 列表, on_stop 收到的 signal)。"""
    out: list = []
    signals: list = []

    def _on_stop(signal):
        signals.append(signal)

    async def _run():
        async for chunk in svc.stream_chat_messages(
            [{"role": "user", "content": "hi"}],
            tools=tools,
            on_stop=_on_stop,
            **kwargs,
        ):
            out.append(chunk)

    asyncio.run(_run())
    return out, signals


def test_natural_completion_reports_model_done():
    from lumen_services.agent_stop import STOP_MODEL_DONE, StopPolicy

    out, signals = _collect(
        _service(_AnswerAfterModel(tool_rounds=1)),
        [_EchoTool()],
        stop_policy=StopPolicy(max_tool_rounds=5, no_progress_rounds=3),
    )
    assert out == ["final answer"]
    assert len(signals) == 1
    assert signals[0].reason == STOP_MODEL_DONE
    assert signals[0].truncated is False
    assert signals[0].tool_rounds == 1


def test_budget_exhaustion_stops_the_loop_and_warns():
    """模型一直要工具 → 到预算就停,并给出降级提示。"""
    from lumen_services.agent_stop import STOP_BUDGET_EXHAUSTED, StopPolicy

    model = _AlwaysToolCallingModel()
    out, signals = _collect(
        _service(model),
        [_EchoTool()],
        stop_policy=StopPolicy(max_tool_rounds=2, no_progress_rounds=0),
    )
    assert len(signals) == 1
    assert signals[0].reason == STOP_BUDGET_EXHAUSTED
    assert signals[0].truncated is True
    assert signals[0].tool_rounds == 2
    # 降级提示一定要给用户看到
    assert any("最大工具调用轮次" in chunk for chunk in out)


def test_budget_exhaustion_does_not_execute_more_tools():
    """预算用完后不能再执行工具 —— 否则预算就是个摆设。"""
    from lumen_services.agent_stop import StopPolicy

    class _CountingTool(_EchoTool):
        def __init__(self):
            super().__init__()
            self.runs = 0

        def run(self, args):
            self.runs += 1
            return "tool-output"

    tool = _CountingTool()
    _collect(
        _service(_AlwaysToolCallingModel()),
        [tool],
        stop_policy=StopPolicy(max_tool_rounds=2, no_progress_rounds=0),
    )
    assert tool.runs == 2


def test_no_progress_stops_the_loop():
    """工具 + 参数 + 结果连续一样 → 模型在空转,提前收尾。"""
    from lumen_services.agent_stop import STOP_NO_PROGRESS, StopPolicy

    model = _AlwaysToolCallingModel(result="same-result")
    out, signals = _collect(
        _service(model),
        [_EchoTool(result="same-result")],
        stop_policy=StopPolicy(max_tool_rounds=10, no_progress_rounds=2),
    )
    assert len(signals) == 1
    assert signals[0].reason == STOP_NO_PROGRESS
    assert signals[0].truncated is True
    assert any("重复" in chunk for chunk in out)


def test_no_progress_not_triggered_when_results_change():
    """结果在变 → 不算空转,继续跑到自然结束。"""
    from lumen_services.agent_stop import STOP_MODEL_DONE, StopPolicy

    class _VaryingTool(_EchoTool):
        def __init__(self):
            super().__init__()
            self.n = 0

        def run(self, args):
            self.n += 1
            return f"result-{self.n}"

    out, signals = _collect(
        _service(_AlwaysToolCallingModel()),
        [_VaryingTool()],
        stop_policy=StopPolicy(max_tool_rounds=10, no_progress_rounds=2),
    )
    # 每次结果不同 → 直到预算耗尽才停
    assert signals[0].reason != STOP_MODEL_DONE
    assert signals[0].tool_rounds == 10


def test_truncation_falls_back_to_unbound_model_for_a_text_summary():
    """模型只想要工具不给字 → 用不带工具的模型兜底总结一段。

    这是真实模型的行为:被截断时它往往还在要工具,不绑定工具再问一次
    才能拿到一段可读的总结。
    """
    from lumen_services.agent_stop import STOP_BUDGET_EXHAUSTED, StopPolicy

    class _BoundPersona:
        """bind_tools 之后的模型 —— 一直要工具,不给文字。"""

        def bind_tools(self, tools):
            return self

        def invoke(self, messages, **kwargs):
            return _Resp(
                tool_calls=[{"name": "echo", "args": {"x": 1}, "id": "c1"}]
            )

    class _UnboundPersona:
        """不带工具的模型 —— 会给一段文字总结。"""

        def __init__(self):
            self.bound = _BoundPersona()

        def bind_tools(self, tools):
            return self.bound

        def invoke(self, messages, **kwargs):
            return _Resp(content="partial summary")

    svc = _service(_UnboundPersona())
    out, signals = _collect(
        svc,
        [_EchoTool()],
        stop_policy=StopPolicy(max_tool_rounds=1, no_progress_rounds=0),
    )
    assert len(signals) == 1
    assert signals[0].reason == STOP_BUDGET_EXHAUSTED
    assert signals[0].truncated is True
    assert "model_wants_more=True" in signals[0].detail
    # 降级提示 + 兜底总结都要给用户
    assert any("最大工具调用轮次" in chunk for chunk in out)
    assert "partial summary" in out


def test_no_tool_path_also_reports_model_done():
    """纯对话(没有工具)也要有停止原因 —— 评测基线不能缺这一项。"""
    from lumen_services.agent_stop import STOP_MODEL_DONE

    class _StreamingModel:
        model = "fake-model"
        model_name = "fake-model"

        async def astream(self, messages, **kwargs):
            yield _Chunk("hello ")

    svc = _service(_StreamingModel())
    out: list = []
    signals: list = []

    async def _run():
        async for chunk in svc.stream_chat_messages(
            [{"role": "user", "content": "hi"}],
            tools=None,
            on_stop=lambda s: signals.append(s),
        ):
            out.append(chunk)

    asyncio.run(_run())
    assert out == ["hello "]
    assert len(signals) == 1
    assert signals[0].reason == STOP_MODEL_DONE
    assert signals[0].truncated is False


def test_on_stop_callback_failure_does_not_break_the_loop():
    from lumen_services.agent_stop import StopPolicy

    def _boom(_signal):
        raise RuntimeError("push failed")

    out: list = []
    svc = _service(_AnswerAfterModel(tool_rounds=1))

    async def _run():
        async for chunk in svc.stream_chat_messages(
            [{"role": "user", "content": "hi"}],
            tools=[_EchoTool()],
            on_stop=_boom,
            stop_policy=StopPolicy(max_tool_rounds=5),
        ):
            out.append(chunk)

    asyncio.run(_run())
    assert out == ["final answer"]


# ————————————————————————————————————————————————————————————
# 3. /chat/stream —— 停止原因落进 agent_runs.extra
# ————————————————————————————————————————————————————————————

@pytest.fixture
def client():
    from lumen_main import app
    from fastapi.testclient import TestClient

    return TestClient(app)


@pytest.fixture
def auth_header(tmp_user):
    from lumen_services.auth_service import create_access_token

    token = create_access_token(data={"sub": tmp_user.username, "user_id": tmp_user.id})
    return {"Authorization": f"Bearer {token}"}


def _parse_sse(body: str) -> list:
    import json

    events = []
    for line in body.split("\n"):
        if not line.startswith("data: "):
            continue
        raw = line[len("data: "):].strip()
        if not raw or raw == "[DONE]":
            continue
        events.append(json.loads(raw))
    return events


def test_stop_reason_is_persisted_in_agent_runs(
    client, auth_header, tmp_user, agent_trace_cleanup
):
    from unittest.mock import patch

    from sqlalchemy import text

    from lumen_core.database import SessionLocal, engine
    from lumen_services.agent_stop import STOP_BUDGET_EXHAUSTED, StopController

    db = SessionLocal()
    try:
        from tests.conftest import make_conv

        conv = make_conv(db, user_id=tmp_user.id, tenant_id=tmp_user.tenant_id)
    finally:
        db.close()

    controller = StopController()

    class FakeService:
        def set_model(self, **kwargs):
            pass

        async def stream_chat_messages(self, messages, **kwargs):
            on_stop = kwargs.get("on_stop")
            if on_stop:
                on_stop(controller.signal(STOP_BUDGET_EXHAUSTED, detail="tool_rounds=5"))
            yield "partial answer"

    with patch("lumen_api.v1.chat.ChatService", return_value=FakeService()):
        r = client.post(
            "/api/v1/chat/stream",
            json={"message": "hi", "conversation_id": conv.id, "stream": True},
            headers=auth_header,
        )
    assert r.status_code == 200

    events = _parse_sse(r.text)
    done_ev = events[-1]
    assert done_ev["type"] == "done"
    assert done_ev["stop_reason"] == STOP_BUDGET_EXHAUSTED
    assert done_ev["truncated"] is True

    with engine.begin() as conn:
        row = conn.execute(
            text("SELECT extra FROM agent_runs WHERE conversation_id = :c ORDER BY id DESC LIMIT 1"),
            {"c": conv.id},
        ).fetchone()
    assert row is not None
    extra = row[0]
    if isinstance(extra, str):
        import json

        extra = json.loads(extra)
    assert extra["stop_reason"] == STOP_BUDGET_EXHAUSTED
    assert extra["truncated"] is True


def test_done_event_without_stop_info_has_no_stop_fields(
    client, auth_header, tmp_user, agent_trace_cleanup
):
    """没带工具的普通对话:done 事件形状不变(向后兼容)。"""
    from unittest.mock import patch

    from lumen_core.database import SessionLocal

    db = SessionLocal()
    try:
        from tests.conftest import make_conv

        conv = make_conv(db, user_id=tmp_user.id, tenant_id=tmp_user.tenant_id)
    finally:
        db.close()

    class FakeService:
        def set_model(self, **kwargs):
            pass

        async def stream_chat_messages(self, messages, **kwargs):
            yield "hello"

    with patch("lumen_api.v1.chat.ChatService", return_value=FakeService()):
        r = client.post(
            "/api/v1/chat/stream",
            json={"message": "hi", "conversation_id": conv.id, "stream": True},
            headers=auth_header,
        )
    assert r.status_code == 200
    done_ev = _parse_sse(r.text)[-1]
    assert "stop_reason" not in done_ev
    assert "truncated" not in done_ev
