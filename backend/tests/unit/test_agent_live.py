"""backend/tests/unit/test_agent_live.py — P1-2 活跑模式的单测。

覆盖:
  1. SSE 解析(只取 data 行 / 跳过非法 JSON / 找事件);
  2. ``evaluate_dataset_live`` 的打分与聚合 —— 用假执行器,不要模型;
  3. ``ChatStreamExecutor`` 的拼轨迹 + 清理 —— 用假 HTTP 客户端 + 真 DB 行;
  4. ``cleanup_live_run`` 的删除顺序(外键指向 messages / conversations)。

跑法:``cd backend && pytest tests/unit/test_agent_live.py``
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Dict, List

from lumen_services.eval.agent_cases import AgentEvalDataset
from lumen_services.eval.agent_live import (
    ChatStreamExecutor,
    LiveCaseResult,
    cleanup_live_run,
    evaluate_dataset_live,
    find_event,
    parse_sse_events,
)


# ---------------------------------------------------------------------------
# 假 HTTP 客户端
# ---------------------------------------------------------------------------


class _FakeResponse:
    """最小 Response 替身 —— 执行器只读 status_code 和 text。"""

    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code


class _FakeClient:
    """只会回固定 SSE 文本的假客户端。"""

    def __init__(self, text: str, status_code: int = 200) -> None:
        self._text = text
        self._status_code = status_code
        self.calls: List[Dict[str, Any]] = []

    def post(self, url, json=None, headers=None):  # noqa: A002 - 跟 httpx 同名
        self.calls.append({"url": url, "json": json, "headers": headers})
        return _FakeResponse(self._text, self._status_code)


def _sse(*events: Dict[str, Any]) -> str:
    """把事件 dict 拼成 SSE 文本。"""
    return "".join(
        "data: " + json.dumps(e, ensure_ascii=False) + "\n\n" for e in events
    )


# ---------------------------------------------------------------------------
# 轨迹 / 数据集 fixture 数据
# ---------------------------------------------------------------------------


def _trajectory() -> Dict[str, Any]:
    """一条"命中期望工具 + 答案含关键词"的轨迹。"""
    return {
        "answer": "订单总额是 100 元",
        "stop_reason": "model_done",
        "truncated": False,
        "tool_rounds": 1,
        "steps": [
            {
                "seq": 0,
                "kind": "llm",
                "name": "qwen2.5:7b",
                "status": "success",
                "input_data": {"messages_count": 1},
                "output_data": {
                    "content_preview": "订单总额是 100 元",
                    "tool_calls": [{"name": "skill_45_kb"}],
                },
            },
            {
                "seq": 1,
                "kind": "tool",
                "name": "skill_45_kb",
                "status": "success",
                "input_data": {"args": {"q": "订单"}},
                "output_data": {"result_preview": "100"},
            },
        ],
    }


def _dataset() -> AgentEvalDataset:
    """一条用例 —— 期望调 kb_search、答案里有"订单"。"""
    return AgentEvalDataset.from_dict(
        {
            "name": "live-test",
            "tool_aliases": {"kb_search": "_kb"},
            "cases": [
                {
                    "case_id": "c1",
                    "task": "查一下订单总额",
                    "category": "tool_choice",
                    "expectation": {
                        "expected_tools": ["kb_search"],
                        "answer_keywords": ["订单"],
                    },
                },
            ],
        }
    )


# ---------------------------------------------------------------------------
# 1. SSE 解析
# ---------------------------------------------------------------------------


def test_parse_sse_events_keeps_data_lines_and_skips_bad_json():
    text = (
        ": keep-alive\n"
        "data: {\"type\": \"content\", \"content\": \"你好\"}\n\n"
        "data: 不是 json\n\n"
        "data: {\"type\": \"done\", \"conversation_id\": 42}\n\n"
        "data: [DONE]\n\n"
    )
    events = parse_sse_events(text)
    assert [e["type"] for e in events] == ["content", "done"]
    assert events[1]["conversation_id"] == 42


def test_parse_sse_events_empty_input():
    assert parse_sse_events("") == []
    assert parse_sse_events(None or "") == []


def test_find_event_returns_first_match():
    events = [
        {"type": "content"},
        {"type": "done", "conversation_id": 7},
        {"type": "done", "conversation_id": 8},
    ]
    assert find_event(events, "done")["conversation_id"] == 7
    assert find_event(events, "error") is None


# ---------------------------------------------------------------------------
# 2. 活跑评测(假执行器)
# ---------------------------------------------------------------------------


def test_evaluate_dataset_live_scores_and_aggregates():
    def executor(case):
        return LiveCaseResult(
            case_id=case.case_id,
            run_id="run-1",
            conversation_id=42,
            trajectory=_trajectory(),
        )

    result = evaluate_dataset_live(_dataset(), executor=executor)

    assert result["errors"] == []
    assert result["skipped"] == []
    assert len(result["cases"]) == 1

    scored = result["cases"][0]
    assert scored["case_id"] == "c1"
    assert scored["run_id"] == "run-1"
    # 别名 kb_search → 后缀 _kb,命中 skill_45_kb
    assert scored["metrics"]["tool_selection_recall"] == 1.0
    assert scored["metrics"]["answer_keyword_hit_rate"] == 1.0
    assert scored["metrics"]["task_success"] == 1.0
    assert result["aggregate"]["case_count"] == 1


def test_evaluate_dataset_live_records_errors_and_skips():
    def executor(case):
        raise RuntimeError("模型炸了")

    result = evaluate_dataset_live(_dataset(), executor=executor)

    assert result["cases"] == []
    assert result["skipped"] == ["c1"]
    assert result["errors"][0]["case_id"] == "c1"
    assert "模型炸了" in result["errors"][0]["error"]


def test_evaluate_dataset_live_only_selected_cases():
    def executor(case):
        return LiveCaseResult(
            case_id=case.case_id, trajectory=_trajectory(),
        )

    result = evaluate_dataset_live(
        _dataset(), executor=executor, only_case_ids=["不存在"],
    )
    assert result["cases"] == []
    assert result["skipped"] == []


# ---------------------------------------------------------------------------
# 3. 执行器(假客户端 + 真 DB 行)
# ---------------------------------------------------------------------------


def _seed_run(tmp_user, *, with_steps: bool = True):
    """造一个会话 + 一行 agent_runs(+ 步骤),返回 (conv_id, run_id)。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent_run import AgentRunRecord, AgentStepRecord
    from lumen_models.chat import Conversation

    db = SessionLocal()
    try:
        conv = Conversation(
            title="活跑测试",
            user_id=tmp_user.id,
            tenant_id=tmp_user.tenant_id,
        )
        db.add(conv)
        db.commit()
        db.refresh(conv)

        run_id = str(uuid.uuid4())
        db.add(
            AgentRunRecord(
                run_id=run_id,
                tenant_id=tmp_user.tenant_id,
                user_id=tmp_user.id,
                conversation_id=conv.id,
                trigger="chat",
                status="success",
                extra={"stop_reason": "model_done", "truncated": False},
            )
        )
        db.commit()
        if with_steps:
            db.add(
                AgentStepRecord(
                    run_id=run_id,
                    seq=0,
                    kind="llm",
                    name="qwen2.5:7b",
                    status="success",
                    input_data={"messages_count": 1},
                    output_data={
                        "content_preview": "订单总额是 100 元",
                        "tool_calls": [{"name": "skill_45_kb"}],
                    },
                )
            )
            db.add(
                AgentStepRecord(
                    run_id=run_id,
                    seq=1,
                    kind="tool",
                    name="skill_45_kb",
                    status="success",
                    input_data={"args": {"q": "订单"}},
                    output_data={"result_preview": "100"},
                )
            )
            db.commit()
        return conv.id, run_id
    finally:
        db.close()


def test_chat_stream_executor_builds_trajectory_and_cleans_up(tmp_user):
    from lumen_core.database import SessionLocal
    from lumen_models.agent_run import AgentRunRecord
    from lumen_models.chat import Conversation

    conv_id, run_id = _seed_run(tmp_user)
    client = _FakeClient(
        _sse(
            {"type": "content", "content": "订单总额是 100 元"},
            {"type": "done", "conversation_id": conv_id},
        )
    )
    executor = ChatStreamExecutor(
        client=client, headers={"Authorization": "Bearer x"}, agent_id=7,
    )
    try:
        result = executor.execute(_dataset().cases[0])

        assert result.ok, result.error
        assert result.run_id == run_id
        assert result.conversation_id == conv_id
        assert len(result.trajectory["steps"]) == 2
        assert result.trajectory["answer"] == "订单总额是 100 元"

        # 请求体带上被测 agent
        assert client.calls[0]["json"]["agent_id"] == 7
        assert client.calls[0]["json"]["message"] == "查一下订单总额"

        # 默认不留痕迹
        db = SessionLocal()
        try:
            assert (
                db.query(AgentRunRecord)
                .filter(AgentRunRecord.run_id == run_id)
                .first()
                is None
            )
            assert (
                db.query(Conversation)
                .filter(Conversation.id == conv_id)
                .first()
                is None
            )
        finally:
            db.close()
    finally:
        cleanup_live_run(conversation_id=conv_id, run_id=run_id)


def test_chat_stream_executor_keep_runs_preserves_rows(tmp_user):
    from lumen_core.database import SessionLocal
    from lumen_models.agent_run import AgentRunRecord

    conv_id, run_id = _seed_run(tmp_user)
    client = _FakeClient(_sse({"type": "done", "conversation_id": conv_id}))
    executor = ChatStreamExecutor(
        client=client, headers={}, keep_runs=True,
    )
    try:
        result = executor.execute(_dataset().cases[0])
        assert result.ok, result.error

        db = SessionLocal()
        try:
            row = (
                db.query(AgentRunRecord)
                .filter(AgentRunRecord.run_id == run_id)
                .first()
            )
            assert row is not None
        finally:
            db.close()
    finally:
        cleanup_live_run(conversation_id=conv_id, run_id=run_id)


def test_chat_stream_executor_missing_done_event(tmp_user):
    client = _FakeClient(_sse({"type": "content", "content": "半截"}))
    executor = ChatStreamExecutor(client=client, headers={})
    result = executor.execute(_dataset().cases[0])
    assert not result.ok
    assert "done" in (result.error or "")


def test_chat_stream_executor_stream_error(tmp_user):
    client = _FakeClient(
        _sse({"type": "error", "content": "LLM error: 模型不可用"}),
    )
    executor = ChatStreamExecutor(client=client, headers={})
    result = executor.execute(_dataset().cases[0])
    assert not result.ok
    assert "模型不可用" in (result.error or "")


def test_chat_stream_executor_without_run_row(tmp_user):
    """会话存在但没有对应的运行行 —— 端点没写观测数据。"""
    from lumen_core.database import SessionLocal
    from lumen_models.chat import Conversation

    db = SessionLocal()
    try:
        conv = Conversation(
            title="空会话",
            user_id=tmp_user.id,
            tenant_id=tmp_user.tenant_id,
        )
        db.add(conv)
        db.commit()
        db.refresh(conv)
        conv_id = conv.id
    finally:
        db.close()

    client = _FakeClient(_sse({"type": "done", "conversation_id": conv_id}))
    executor = ChatStreamExecutor(client=client, headers={})
    try:
        result = executor.execute(_dataset().cases[0])
        assert not result.ok
        assert "agent_runs" in (result.error or "")
    finally:
        cleanup_live_run(conversation_id=conv_id)


# ---------------------------------------------------------------------------
# 4. 清理
# ---------------------------------------------------------------------------


def test_cleanup_live_run_deletes_in_fk_order(tmp_user):
    from lumen_core.database import SessionLocal
    from lumen_models.agent_run import AgentRunRecord, AgentStepRecord
    from lumen_models.chat import Conversation, Message

    conv_id, run_id = _seed_run(tmp_user)
    db = SessionLocal()
    try:
        db.add(Message(conversation_id=conv_id, role="user", content="你好"))
        db.commit()
    finally:
        db.close()

    deleted = cleanup_live_run(conversation_id=conv_id, run_id=run_id)
    assert deleted.get("agent_runs") == 1
    assert deleted.get("agent_steps") == 2
    assert deleted.get("messages") == 1
    assert deleted.get("conversations") == 1

    db = SessionLocal()
    try:
        assert (
            db.query(AgentRunRecord)
            .filter(AgentRunRecord.run_id == run_id)
            .first()
            is None
        )
        assert (
            db.query(AgentStepRecord)
            .filter(AgentStepRecord.run_id == run_id)
            .first()
            is None
        )
        assert (
            db.query(Conversation)
            .filter(Conversation.id == conv_id)
            .first()
            is None
        )
    finally:
        db.close()


def test_cleanup_live_run_is_best_effort():
    """清理是"尽力而为" —— 传一个不存在的 id 不该抛异常。"""
    deleted = cleanup_live_run(
        conversation_id=999999999, run_id="not-a-real-run",
    )
    assert deleted.get("agent_runs") == 0
