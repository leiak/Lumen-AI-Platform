"""P0-2(2026-12-12):``agent_runs`` / ``agent_steps`` 落库的回归测试。

锁住的契约:

1. **模型契约** —— 表名 / 列 / 索引 / 状态枚举取值
2. **AgentTraceWriter** —— start / record_step / record_llm_step /
   record_tool_step / finish 的落库结果
3. **写失败只告警** —— DB 挂了不能把主链路带崩(这是 P0-2 的第一约束)
4. **步骤父子关系** —— 工具步挂在"发起它的那次 LLM 步"下面
5. **chat_service 回调** —— ``on_llm_step`` / ``on_tool_step`` 的载荷
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

# FK 目标必须先注册,SQLAlchemy 才能解析 metadata
from lumen_main import app  # noqa: F401  -- 注册全部 ORM 模型
from lumen_core.database import SessionLocal, create_tables
from lumen_models.agent_run import (
    AgentRunRecord,
    AgentRunState,
    AgentStepKind,
    AgentStepRecord,
    AgentStepStatus,
)
from lumen_services.agent_trace import AgentTraceWriter, _jsonable

create_tables()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _cleanup(run_id: str) -> None:
    """删掉这次测试写的行 —— 别污染 dev DB。"""
    db = SessionLocal()
    try:
        db.query(AgentStepRecord).filter(AgentStepRecord.run_id == run_id).delete()
        db.query(AgentRunRecord).filter(AgentRunRecord.run_id == run_id).delete()
        db.commit()
    finally:
        db.close()


def _fetch_run(run_id: str):
    db = SessionLocal()
    try:
        return db.query(AgentRunRecord).filter(AgentRunRecord.run_id == run_id).first()
    finally:
        db.close()


def _fetch_steps(run_id: str) -> list:
    db = SessionLocal()
    try:
        return (
            db.query(AgentStepRecord)
            .filter(AgentStepRecord.run_id == run_id)
            .order_by(AgentStepRecord.seq.asc())
            .all()
        )
    finally:
        db.close()


class _BrokenSession:
    """任何操作都炸 —— 用来验证 writer 吞异常。"""

    def query(self, *args, **kwargs):
        raise RuntimeError("db is down")

    def add(self, *args, **kwargs):
        raise RuntimeError("db is down")

    def commit(self):
        raise RuntimeError("db is down")

    def close(self):
        return None


# ===========================================================================
# Part 1: 模型契约
# ===========================================================================


def test_table_names_and_columns():
    run_cols = {c.name for c in AgentRunRecord.__table__.columns}
    assert AgentRunRecord.__tablename__ == "agent_runs"
    assert {
        "run_id", "tenant_id", "user_id", "conversation_id", "message_id",
        "agent_id", "trigger", "status", "error_type", "error_message",
        "model_name", "model_type", "tool_count", "step_count",
        "tool_call_count", "input_tokens", "output_tokens", "total_tokens",
        "duration_ms", "started_at", "ended_at", "archived_at", "created_at",
    }.issubset(run_cols)

    step_cols = {c.name for c in AgentStepRecord.__table__.columns}
    assert AgentStepRecord.__tablename__ == "agent_steps"
    assert {
        "run_id", "seq", "parent_seq", "kind", "name", "status",
        "tool_call_id", "llm_call_id", "input_data", "output_data",
        "duration_ms", "error_message", "archived_at",
    }.issubset(step_cols)


def test_status_enums():
    assert AgentRunState.RUNNING == "running"
    assert AgentRunState.SUCCESS == "success"
    assert AgentRunState.ERROR == "error"
    assert AgentRunState.CANCELLED == "cancelled"
    assert AgentStepKind.LLM == "llm"
    assert AgentStepKind.TOOL == "tool"
    assert AgentStepKind.RAG == "rag"
    assert AgentStepKind.VERIFY == "verify"
    assert AgentStepStatus.SUCCESS == "success"
    assert AgentStepStatus.ERROR == "error"
    assert AgentStepStatus.SKIPPED == "skipped"


def test_run_id_is_unique():
    """run_id 必须唯一 —— 它同时是 trace_id。"""
    idx = [
        i for i in AgentRunRecord.__table__.indexes
        if i.name == "ix_agent_runs_run_id"
    ]
    assert idx, "run_id 上必须有唯一索引"
    assert idx[0].unique is True


def test_step_seq_is_unique_per_run():
    """同一 run 内 seq 唯一 —— 重放同一次 run 不会写重。"""
    names = {i.name: i for i in AgentStepRecord.__table__.indexes}
    assert "ux_agent_steps_run_seq" in names
    assert names["ux_agent_steps_run_seq"].unique is True


def test_agent_runs_does_not_collide_with_agent_team_runs():
    """和团队路径的 ``agent_team_runs`` 是两张表,别写混。"""
    from lumen_models.agent_team_run import AgentRun as TeamAgentRun

    assert TeamAgentRun.__tablename__ == "agent_team_runs"
    assert AgentRunRecord.__tablename__ == "agent_runs"
    assert TeamAgentRun is not AgentRunRecord


# ===========================================================================
# Part 2: AgentTraceWriter
# ===========================================================================


def test_start_creates_run_row():
    run_id = str(uuid.uuid4())
    writer = AgentTraceWriter(
        run_id=run_id,
        trigger="chat",
        model_name="qwen2.5:7b",
        model_type="ollama",
        tool_count=2,
    )
    try:
        assert writer.start() is True
        row = _fetch_run(run_id)
        assert row is not None
        assert row.status == AgentRunState.RUNNING
        assert row.model_name == "qwen2.5:7b"
        assert row.model_type == "ollama"
        assert row.tool_count == 2
        assert row.step_count == 0
        assert row.started_at is not None
    finally:
        _cleanup(run_id)


def test_start_is_idempotent():
    """同一个 run_id 重复 start 不会写重。"""
    run_id = str(uuid.uuid4())
    writer = AgentTraceWriter(run_id=run_id)
    try:
        assert writer.start() is True
        assert writer.start() is False  # 已存在,跳过
        db = SessionLocal()
        try:
            n = db.query(AgentRunRecord).filter(
                AgentRunRecord.run_id == run_id
            ).count()
            assert n == 1
        finally:
            db.close()
    finally:
        _cleanup(run_id)


def test_record_llm_step_and_tool_step():
    run_id = str(uuid.uuid4())
    writer = AgentTraceWriter(run_id=run_id, tool_count=1)
    try:
        writer.start()
        llm_seq = writer.record_llm_step({
            "index": 0,
            "model": "qwen2.5:7b",
            "ok": True,
            "error": None,
            "duration_ms": 120,
            "messages_count": 3,
            "content_chars": 11,
            "content_preview": "hello world",
            "tool_calls": [{"name": "echo", "call_id": "call_1"}],
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        })
        assert llm_seq == 0

        tool_seq = writer.record_tool_step({
            "index": 0,
            "name": "echo",
            "call_id": "call_1",
            "args": {"x": 1},
            "ok": True,
            "error": None,
            "duration_ms": 7,
            "result_preview": "echoed",
        })
        assert tool_seq == 1

        steps = _fetch_steps(run_id)
        assert len(steps) == 2

        llm, tool = steps
        assert llm.kind == AgentStepKind.LLM
        assert llm.status == AgentStepStatus.SUCCESS
        assert llm.name == "qwen2.5:7b"
        assert llm.duration_ms == 120
        assert llm.input_data["messages_count"] == 3
        assert llm.output_data["tool_calls"][0]["name"] == "echo"
        assert llm.output_data["content_preview"] == "hello world"

        assert tool.kind == AgentStepKind.TOOL
        assert tool.status == AgentStepStatus.SUCCESS
        assert tool.name == "echo"
        assert tool.tool_call_id == "call_1"
        assert tool.input_data["args"] == {"x": 1}
        assert tool.output_data["result_preview"] == "echoed"
        # 工具步挂在发起它的那次 LLM 步下面
        assert tool.parent_seq == llm.seq
    finally:
        _cleanup(run_id)


def test_tool_step_failure_is_recorded_as_error():
    run_id = str(uuid.uuid4())
    writer = AgentTraceWriter(run_id=run_id)
    try:
        writer.start()
        writer.record_tool_step({
            "name": "boom",
            "call_id": "c1",
            "args": {},
            "ok": False,
            "error": "RuntimeError: tool blew up",
            "duration_ms": 3,
            "result_preview": "Tool error: tool blew up",
        })
        steps = _fetch_steps(run_id)
        assert len(steps) == 1
        assert steps[0].status == AgentStepStatus.ERROR
        assert "tool blew up" in (steps[0].error_message or "")
    finally:
        _cleanup(run_id)


def test_tool_step_persists_verification_verdict():
    """P1-3:校验结论要落库 —— 复盘和评测要能回答"这次结果有没有被判不合格"。"""
    run_id = str(uuid.uuid4())
    writer = AgentTraceWriter(run_id=run_id)
    try:
        writer.start()
        writer.record_tool_step({
            "name": "sql",
            "call_id": "c1",
            "args": {},
            "ok": True,
            "duration_ms": 5,
            "result_preview": "rows=0",
            "verification": {
                "verdict": "fail",
                "passed": False,
                "skipped": False,
                "violations": ["返回里没有用户要的月份"],
                "suggested_fixes": ["补上月份参数"],
                "attempt": 1,
                "max_rounds": 4,
            },
        })
        steps = _fetch_steps(run_id)
        assert len(steps) == 1
        v = steps[0].output_data["verification"]
        assert v["verdict"] == "fail"
        assert v["violations"] == ["返回里没有用户要的月份"]
        assert v["attempt"] == 1
    finally:
        _cleanup(run_id)


def test_finish_updates_counters_status_and_usage():
    run_id = str(uuid.uuid4())
    writer = AgentTraceWriter(run_id=run_id, tool_count=1)
    try:
        writer.start()
        writer.record_llm_step({
            "model": "m", "ok": True,
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        })
        writer.record_tool_step({"name": "echo", "ok": True, "args": {}})
        writer.record_tool_step({"name": "echo2", "ok": True, "args": {}})

        assert writer.finish(
            status=AgentRunState.SUCCESS, duration_ms=999,
        ) is True

        row = _fetch_run(run_id)
        assert row.status == AgentRunState.SUCCESS
        assert row.step_count == 3
        assert row.tool_call_count == 2
        assert row.duration_ms == 999
        assert row.ended_at is not None
        # token 用量从各次 LLM 步累加
        assert row.input_tokens == 10
        assert row.output_tokens == 5
        assert row.total_tokens == 15
    finally:
        _cleanup(run_id)


def test_finish_with_error_status():
    run_id = str(uuid.uuid4())
    writer = AgentTraceWriter(run_id=run_id)
    try:
        writer.start()
        writer.finish(
            status=AgentRunState.ERROR,
            error_type="RuntimeError",
            error_message="boom",
        )
        row = _fetch_run(run_id)
        assert row.status == AgentRunState.ERROR
        assert row.error_type == "RuntimeError"
        assert row.error_message == "boom"
    finally:
        _cleanup(run_id)


def test_finish_without_start_is_safe():
    """没 start 就 finish —— 不该抛,只该返回 False。"""
    writer = AgentTraceWriter(run_id=str(uuid.uuid4()))
    assert writer.finish() is False


# ===========================================================================
# Part 3: 写失败只告警(不阻塞主链路)
# ===========================================================================


def test_db_failure_does_not_raise():
    """DB 挂了 —— writer 的每个方法都只返回 False / None,不抛。"""
    writer = AgentTraceWriter(
        run_id=str(uuid.uuid4()),
        session_factory=_BrokenSession,
    )
    assert writer.start() is False
    assert writer.record_step(kind=AgentStepKind.LLM, name="m") is None
    assert writer.record_llm_step({"model": "m", "ok": True}) is None
    assert writer.record_tool_step({"name": "echo", "ok": True}) is None
    assert writer.finish() is False


def test_db_failure_does_not_advance_counters():
    """写失败不推进 seq —— 下一次成功的写入不会撞唯一索引。"""
    writer = AgentTraceWriter(
        run_id=str(uuid.uuid4()),
        session_factory=_BrokenSession,
    )
    writer.record_step(kind=AgentStepKind.LLM, name="m")
    assert writer.step_count == 0


# ===========================================================================
# Part 4: _jsonable
# ===========================================================================


def test_jsonable_truncates_and_normalizes():
    assert _jsonable("x" * 5000, max_str=100).endswith("…")
    assert len(_jsonable("x" * 5000, max_str=100)) == 101
    assert _jsonable({"a": 1}) == {"a": 1}
    assert _jsonable([1, "b"]) == [1, "b"]
    # 不可序列化对象走 str()
    assert _jsonable(object()).startswith("<object")


# ===========================================================================
# Part 5: chat_service 的 on_llm_step / on_tool_step 回调
# ===========================================================================


class _FakeTool:
    def __init__(self, name: str, result: str = "tool-ok"):
        self.name = name
        self.description = f"fake tool {name}"
        self._result = result
        self.calls: list = []

    def run(self, args):
        self.calls.append(args)
        return self._result


class _FakeResponse:
    def __init__(self, content: str = "", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []
        self.response_metadata = {"model": "fake-model-1"}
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


def _service(model):
    from lumen_services.chat_service import ChatService

    svc = ChatService.__new__(ChatService)
    svc.chat_model = model
    return svc


def test_tool_loop_emits_one_llm_step_per_round():
    """两轮模型调用 → 两条 LLM 步。"""
    svc = _service(_FakeChatModel(
        tool_calls=[{"name": "echo", "args": {"x": 1}, "id": "call_1"}]
    ))
    llm_steps: list = []
    tool_steps: list = []

    async def _run():
        async for _ in svc.stream_chat_messages(
            [{"role": "user", "content": "hi"}],
            tools=[_FakeTool("echo")],
            on_llm_step=llm_steps.append,
            on_tool_step=tool_steps.append,
        ):
            pass

    asyncio.run(_run())

    assert len(llm_steps) == 2
    assert llm_steps[0]["index"] == 0
    assert llm_steps[1]["index"] == 1
    assert llm_steps[0]["ok"] is True
    assert llm_steps[0]["tool_calls"][0]["name"] == "echo"
    assert llm_steps[0]["usage"]["total_tokens"] == 10
    assert llm_steps[1]["content_chars"] == len("final answer")

    assert len(tool_steps) == 1
    assert tool_steps[0]["name"] == "echo"


def test_no_tool_path_emits_single_llm_step():
    """纯对话(无工具)也记一条 LLM 步。"""

    class _StreamModel(_FakeChatModel):
        def bind_tools(self, tools):  # pragma: no cover — 不会被调用
            return self

        async def astream(self, messages, **kwargs):
            for c in ["He", "llo"]:
                chunk = _FakeResponse(content=c)
                yield chunk

    svc = _service(_StreamModel())
    llm_steps: list = []

    async def _run():
        async for _ in svc.stream_chat_messages(
            [{"role": "user", "content": "hi"}], on_llm_step=llm_steps.append,
        ):
            pass

    asyncio.run(_run())

    assert len(llm_steps) == 1
    assert llm_steps[0]["content_chars"] == 5
    assert llm_steps[0]["content_preview"] == "Hello"


def test_llm_step_callback_failure_does_not_break_the_loop():
    """回调炸了不能打断 agent 循环。"""
    svc = _service(_FakeChatModel(
        tool_calls=[{"name": "echo", "args": {}, "id": "c1"}]
    ))

    def _boom(_step):
        raise RuntimeError("push failed")

    async def _run():
        out = []
        async for chunk in svc.stream_chat_messages(
            [{"role": "user", "content": "hi"}],
            tools=[_FakeTool("echo")],
            on_llm_step=_boom,
        ):
            out.append(chunk)
        return out

    chunks = asyncio.run(_run())
    assert "".join(chunks) == "final answer"


def test_llm_error_emits_failed_step():
    """模型调用炸了 → 记一条 ok=False 的 LLM 步,然后照常抛。"""
    svc = _service(_FakeChatModel())

    class _BoomModel(_FakeChatModel):
        def invoke(self, messages, **kwargs):
            raise RuntimeError("model down")

    svc.chat_model = _BoomModel()
    llm_steps: list = []

    async def _run():
        async for _ in svc.stream_chat_messages(
            [{"role": "user", "content": "hi"}],
            tools=[_FakeTool("echo")],
            on_llm_step=llm_steps.append,
        ):
            pass

    asyncio.run(_run())

    assert len(llm_steps) == 1
    assert llm_steps[0]["ok"] is False
    assert "model down" in llm_steps[0]["error"]
