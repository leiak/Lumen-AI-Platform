"""Unit tests for the AgentTeam SSE payload projection.

``_node_to_sse_payload`` maps a graph node's state delta to the SSE
frame the frontend folds into the "执行过程" panel. It is a pure
function — no DB, no LLM — so it is cheap to pin down.

Regression covered here: LangGraph emits ``None`` (not ``{}``) as the
update of a node that returned an empty dict. ``plan_review`` is
exactly such a node, so the SSE stream used to die with
``AttributeError: 'NoneType' object has no attribute 'keys'`` right
after ``decide_routing`` — the stream then closed with an ``error``
event and the user never saw the worker results.
"""
import os
import sys

# Make backend/ importable when pytest is run from the project root
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))


def _payload(node_name, state_delta):
    from lumen_api.v1.agent_team import _node_to_sse_payload
    return _node_to_sse_payload(node_name, state_delta, "trace-1")


def test_空更新为None时不炸():
    """回归:节点 update 为 None(空 dict 更新)时不能抛 AttributeError。"""
    payload = _payload("plan_review", None)
    assert payload["step"] == "plan_review"
    assert payload["trace_id"] == "trace-1"
    assert payload["delta_keys"] == []


def test_未知节点列出delta的键():
    payload = _payload("some_new_node", {"alpha": 1, "beta": 2})
    assert sorted(payload["delta_keys"]) == ["alpha", "beta"]


def test_load_context投影():
    payload = _payload(
        "load_context",
        {"conversation": {"id": 42}, "workers_by_id": {1: {}, 2: {}}},
    )
    assert payload["conversation_id"] == 42
    assert payload["workers_count"] == 2


def test_run_worker投影取第一个输出():
    payload = _payload(
        "run_worker",
        {
            "worker_outputs": [{
                "member_id": 7,
                "agent_id": 9,
                "agent_name": "worker-a",
                "response": "hello world",
            }],
        },
    )
    assert payload["member_id"] == 7
    assert payload["agent_id"] == 9
    assert payload["agent_name"] == "worker-a"
    assert payload["response_preview"] == "hello world"


def test_run_worker没有输出时报错而不是崩():
    payload = _payload("run_worker", {"worker_outputs": []})
    assert payload["error"] == "run_worker emitted no outputs"


def test_aggregate投影截断预览():
    payload = _payload("aggregate", {"final_answer": "x" * 500})
    assert len(payload["final_answer_preview"]) == 200


def test_persist投影():
    payload = _payload(
        "persist",
        {
            "conversation_id": 5,
            "routing_decision": [1, 2],
            "final_answer": "done",
        },
    )
    assert payload["conversation_id"] == 5
    assert payload["routing_decision"] == [1, 2]
    assert payload["final_answer"] == "done"
