"""Tests for the P0-3 agent transparency SSE events.

Three layers:

1. ``lumen_services.agent_events`` — payload builders (pure functions).
2. ``ChatService.stream_chat_messages`` — the ``on_tool_call`` callback
   fires *before* the tool executes.
3. ``POST /chat/stream`` — the endpoint actually emits the typed
   ``tool_call`` / ``tool_result`` / ``step`` events on the wire, and
   the legacy flat fields (``content`` / ``done``) still work.
"""
import asyncio

import pytest
from fastapi.testclient import TestClient

from tests.conftest import make_conv


# ————————————————————————————————————————————————————————————
# 1. payload builders
# ————————————————————————————————————————————————————————————

def test_tool_call_event_payload_shape():
    from lumen_services.agent_events import build_tool_call_event

    ev = build_tool_call_event({
        "index": 0,
        "name": "http_post",
        "call_id": "call_1",
        "args": {"url": "https://example.com", "body": {"a": 1}},
    })
    assert ev["type"] == "tool_call"
    tc = ev["tool_call"]
    assert tc["name"] == "http_post"
    assert tc["call_id"] == "call_1"
    assert tc["index"] == 0
    # args 只回预览,而且是 key=value 的紧凑形式
    assert "url=" in tc["args_preview"]
    assert len(tc["args_preview"]) <= 210


def test_tool_call_event_without_args_has_no_preview():
    from lumen_services.agent_events import build_tool_call_event

    ev = build_tool_call_event({"index": 1, "name": "ping", "call_id": None, "args": {}})
    assert ev["tool_call"]["args_preview"] is None


def test_tool_result_event_payload_shape():
    from lumen_services.agent_events import build_tool_result_event

    ev = build_tool_result_event({
        "index": 0,
        "name": "http_post",
        "call_id": "call_1",
        "ok": False,
        "error": "TimeoutError: boom",
        "duration_ms": 120,
        "result_preview": "partial",
    })
    assert ev["type"] == "tool_result"
    tr = ev["tool_result"]
    assert tr["ok"] is False
    assert tr["error"] == "TimeoutError: boom"
    assert tr["duration_ms"] == 120
    assert tr["result_preview"] == "partial"


def test_step_event_payload_carries_token_usage():
    from lumen_services.agent_events import build_step_event

    ev = build_step_event({
        "index": 0,
        "model": "qwen2.5:7b",
        "ok": True,
        "error": None,
        "duration_ms": 42,
        "content_chars": 11,
        "tool_calls": [{"name": "echo", "call_id": "call_1"}],
        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    })
    assert ev["type"] == "step"
    st = ev["step"]
    assert st["kind"] == "llm"
    assert st["model"] == "qwen2.5:7b"
    assert st["tool_call_count"] == 1
    assert st["input_tokens"] == 10
    assert st["output_tokens"] == 5
    assert st["total_tokens"] == 15


def test_previews_are_truncated():
    """超长参数 / 结果 / 报错都不能原样推给浏览器。"""
    from lumen_services.agent_events import (
        build_step_event,
        build_tool_call_event,
        build_tool_result_event,
    )

    long = "x" * 5000
    call = build_tool_call_event({"index": 0, "name": "t", "args": {"k": long}})
    assert len(call["tool_call"]["args_preview"]) <= 210

    result = build_tool_result_event({
        "index": 0, "name": "t", "ok": True, "result_preview": long,
    })
    assert len(result["tool_result"]["result_preview"]) <= 210

    step = build_step_event({"index": 0, "ok": False, "error": long})
    assert len(step["step"]["error"]) <= 310


# ————————————————————————————————————————————————————————————
# 2. chat_service — on_tool_call fires before the tool runs
# ————————————————————————————————————————————————————————————

class _FakeResponse:
    def __init__(self, content: str = "", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []
        self.response_metadata = {"model": "fake-model"}
        self.usage_metadata = {"input_tokens": 7, "output_tokens": 3, "total_tokens": 10}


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


class _FakeTool:
    """记录自己什么时候被 run 了 —— 用来验证事件顺序。"""

    def __init__(self, name: str, log: list):
        self.name = name
        self._log = log

    def run(self, args):
        self._log.append(("tool_run", self.name, args))
        return "tool-output"


def _service(model):
    from lumen_services.chat_service import ChatService

    svc = ChatService.__new__(ChatService)
    svc.chat_model = model
    return svc


def test_on_tool_call_fires_before_the_tool_executes():
    """tool_call 事件必须在工具真正跑之前发出去 —— 前端要能显示"正在调用"。"""
    log: list = []
    svc = _service(_FakeChatModel(
        tool_calls=[{"name": "echo", "args": {"x": 1}, "id": "call_1"}]
    ))

    def _on_tool_call(call):
        log.append(("tool_call", call["name"], call["call_id"], call["args"]))

    async def _run():
        async for _ in svc.stream_chat_messages(
            [{"role": "user", "content": "hi"}],
            tools=[_FakeTool("echo", log)],
            on_tool_call=_on_tool_call,
        ):
            pass

    asyncio.run(_run())

    kinds = [entry[0] for entry in log]
    assert kinds == ["tool_call", "tool_run"]
    assert log[0][1] == "echo"
    assert log[0][2] == "call_1"
    assert log[0][3] == {"x": 1}


def test_on_tool_call_failure_does_not_break_the_loop():
    """回调炸了也不能打断 agent 循环 —— 事件推送是可选副作用。"""

    def _boom(_call):
        raise RuntimeError("push failed")

    svc = _service(_FakeChatModel(
        tool_calls=[{"name": "echo", "args": {"x": 1}, "id": "call_1"}]
    ))
    out: list = []

    async def _run():
        async for chunk in svc.stream_chat_messages(
            [{"role": "user", "content": "hi"}],
            tools=[_FakeTool("echo", [])],
            on_tool_call=_boom,
        ):
            out.append(chunk)

    asyncio.run(_run())

    assert out == ["final answer"]


# ————————————————————————————————————————————————————————————
# 3. /chat/stream — 端到端的 SSE 线格式
# ————————————————————————————————————————————————————————————

@pytest.fixture
def client():
    from lumen_main import app
    return TestClient(app)


@pytest.fixture
def auth_header(tmp_user):
    from lumen_services.auth_service import create_access_token
    token = create_access_token(
        data={"sub": tmp_user.username, "user_id": tmp_user.id}
    )
    return {"Authorization": f"Bearer {token}"}


def _parse_sse(body: str) -> list:
    """把 SSE body 拆成 (event_dict) 列表(按到达顺序)。"""
    events = []
    for line in body.split("\n"):
        if not line.startswith("data: "):
            continue
        raw = line[len("data: "):].strip()
        if not raw or raw == "[DONE]":
            continue
        events.append(__import__("json").loads(raw))
    return events


def test_stream_endpoint_emits_typed_agent_events(client, auth_header, tmp_user, agent_trace_cleanup):
    """端点要在线上真的吐出 tool_call / tool_result / step 三种事件。"""
    from unittest.mock import patch

    from lumen_core.database import SessionLocal

    db = SessionLocal()
    try:
        conv = make_conv(db, user_id=tmp_user.id, tenant_id=tmp_user.tenant_id)
    finally:
        db.close()

    class FakeService:
        def set_model(self, **kwargs):
            pass

        async def stream_chat_messages(self, messages, **kwargs):
            on_llm_step = kwargs.get("on_llm_step")
            on_tool_call = kwargs.get("on_tool_call")
            on_tool_step = kwargs.get("on_tool_step")
            # 复刻真实顺序:一轮模型 → 决定调工具 → 工具跑完 → 最终答案
            if on_llm_step:
                on_llm_step({
                    "index": 0, "model": "fake-model", "ok": True, "error": None,
                    "duration_ms": 12, "messages_count": 3, "content_chars": 0,
                    "content_preview": "", "tool_calls": [{"name": "http_post", "call_id": "call_1"}],
                    "usage": {"input_tokens": 10, "output_tokens": 0, "total_tokens": 10},
                })
            if on_tool_call:
                on_tool_call({
                    "index": 0, "name": "http_post", "call_id": "call_1",
                    "args": {"url": "https://example.com"},
                })
            if on_tool_step:
                on_tool_step({
                    "index": 0, "name": "http_post", "call_id": "call_1", "args": {},
                    "ok": True, "error": None, "duration_ms": 30,
                    "result_preview": "tool-output",
                })
            yield "final answer"

    with patch("lumen_api.v1.chat.ChatService", return_value=FakeService()):
        r = client.post(
            "/api/v1/chat/stream",
            json={"message": "hi", "conversation_id": conv.id, "stream": True},
            headers=auth_header,
        )

    assert r.status_code == 200
    events = _parse_sse(r.text)
    types = [e.get("type") for e in events]

    assert "tool_call" in types
    assert "tool_result" in types
    assert "step" in types
    assert "content" in types
    assert types[-1] == "done"

    # 顺序:工具调用 → 工具结果 → 正文 → done
    assert types.index("tool_call") < types.index("tool_result")
    assert types.index("tool_result") < types.index("content")

    call_ev = next(e for e in events if e.get("type") == "tool_call")
    assert call_ev["tool_call"]["name"] == "http_post"
    assert call_ev["tool_call"]["call_id"] == "call_1"

    result_ev = next(e for e in events if e.get("type") == "tool_result")
    assert result_ev["tool_result"]["ok"] is True
    assert result_ev["tool_result"]["duration_ms"] == 30

    step_ev = next(e for e in events if e.get("type") == "step")
    assert step_ev["step"]["kind"] == "llm"

    # 旧前端只认 content / done —— 这两个字段必须原样保留
    content_ev = next(e for e in events if e.get("type") == "content")
    assert content_ev["content"] == "final answer"
    assert content_ev["done"] is False

    done_ev = events[-1]
    assert done_ev["done"] is True
    assert done_ev["content"] == ""
    assert done_ev["conversation_id"] == conv.id


def test_stream_endpoint_legacy_fields_unchanged(client, auth_header, tmp_user, agent_trace_cleanup):
    """不带工具的普通对话:SSE 事件形状和 P0-3 之前完全一致。"""
    from unittest.mock import patch

    from lumen_core.database import SessionLocal

    db = SessionLocal()
    try:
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
    events = _parse_sse(r.text)
    assert events[0]["content"] == "hello"
    assert events[0]["done"] is False
    assert events[-1]["done"] is True


def test_failed_llm_step_marks_the_run_as_error(
    client, auth_header, tmp_user, agent_trace_cleanup
):
    """模型这一轮失败 → agent_runs.status 必须是 error。

    背景:chat_service 内部把模型异常吞掉、以 "Error: ..." 正文返回,
    端点看不到异常 —— 之前 401 这种失败在 agent_runs 里被记成了
    success,评测基线会被污染。
    """
    from unittest.mock import patch

    from sqlalchemy import text

    from lumen_core.database import SessionLocal, engine

    db = SessionLocal()
    try:
        conv = make_conv(db, user_id=tmp_user.id, tenant_id=tmp_user.tenant_id)
    finally:
        db.close()

    class FakeService:
        def set_model(self, **kwargs):
            pass

        async def stream_chat_messages(self, messages, **kwargs):
            on_llm_step = kwargs.get("on_llm_step")
            if on_llm_step:
                on_llm_step({
                    "index": 0, "model": "fake-model", "ok": False,
                    "error": "AuthenticationError: invalid api key",
                    "duration_ms": 5, "messages_count": 2, "content_chars": 0,
                    "content_preview": "", "tool_calls": [],
                    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                })
            yield "Error: invalid api key"

    with patch("lumen_api.v1.chat.ChatService", return_value=FakeService()):
        r = client.post(
            "/api/v1/chat/stream",
            json={"message": "hi", "conversation_id": conv.id, "stream": True},
            headers=auth_header,
        )
    assert r.status_code == 200

    with engine.begin() as conn:
        row = conn.execute(
            text(
                "SELECT status, error_type, error_message FROM agent_runs "
                "WHERE conversation_id = :c ORDER BY id DESC LIMIT 1"
            ),
            {"c": conv.id},
        ).fetchone()
    assert row is not None
    assert row[0] == "error"
    assert row[1] == "llm_error"
    assert "invalid api key" in (row[2] or "")
