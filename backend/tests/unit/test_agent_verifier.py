"""P1-3 工具接地验证器(CRITIC)的回归测试。

三层:

1. 纯函数 —— ``needs_verification`` / ``should_accept`` /
   ``compose_verification_feedback``;
2. ``ToolVerifier`` —— 用假模型喂各种形态的输出(纯 JSON / markdown fence /
   散文夹 JSON / 垃圾 / 调用异常);
3. ``ChatService`` 循环 —— 校验不过时 critique 真的回到模型手里,
   轮数用满后放行。

不碰 DB、不调真模型。
"""
import asyncio
import json
from typing import Any, Dict, List, Optional


# ---------------------------------------------------------------------------
# 1. 纯函数
# ---------------------------------------------------------------------------

class _Tool:
    """鸭子类型的工具对象(只带 metadata)。"""

    def __init__(self, name: str = "skill_1_text2sql", **metadata: Any):
        self.name = name
        self.metadata = metadata


def test_needs_verification_reads_metadata():
    from lumen_services.agent_verifier import needs_verification

    assert needs_verification(_Tool(verifier_required=True)) is True
    assert needs_verification(_Tool(verifier_required=False)) is False
    # 没有声明 → 不校验(读操作不该被误伤)
    assert needs_verification(_Tool()) is False
    assert needs_verification(None) is False


def test_should_accept_is_a_conjunction():
    """单次 fail 不能放行 —— 要么通过,要么轮数用满。"""
    from lumen_services.agent_verifier import (
        VerificationVerdict,
        should_accept,
    )

    fail = VerificationVerdict(passed=False, violations=["x"])
    assert should_accept(fail, attempt=1, max_rounds=4) is False
    assert should_accept(fail, attempt=3, max_rounds=4) is False
    assert should_accept(fail, attempt=4, max_rounds=4) is True


def test_should_accept_passes_on_verdict_pass():
    from lumen_services.agent_verifier import (
        VerificationVerdict,
        should_accept,
    )

    ok = VerificationVerdict(passed=True)
    assert should_accept(ok, attempt=1, max_rounds=4) is True


def test_should_accept_passes_when_verifier_unavailable():
    """校验器挂了不能拖垮聊天 —— 放行。"""
    from lumen_services.agent_verifier import (
        VerificationVerdict,
        should_accept,
    )

    skipped = VerificationVerdict(passed=True, skipped=True)
    assert should_accept(skipped, attempt=1, max_rounds=4) is True


def test_compose_feedback_keeps_result_and_history():
    from lumen_services.agent_verifier import (
        VerificationVerdict,
        compose_verification_feedback,
    )

    verdict = VerificationVerdict(
        passed=False,
        violations=["返回里的 999 在工具结果里找不到"],
        suggested_fixes=["把日期参数改成 2026-03-01 重试"],
        attempt=2,
        max_rounds=4,
    )
    text = compose_verification_feedback(
        "原始工具结果",
        verdict,
        prior_violations=["上一轮:参数少了月份"],
    )
    # 原始结果不能丢 —— 模型要看到工具到底返回了什么
    assert "原始工具结果" in text
    assert "999" in text
    assert "2026-03-01" in text
    # 历史要带上 —— 课程 hard reject:refine 必须带历史
    assert "上一轮:参数少了月份" in text
    assert "第 2/4 轮" in text


# ---------------------------------------------------------------------------
# 2. ToolVerifier
# ---------------------------------------------------------------------------

class _FakeModel:
    """假模型 —— 返回预置文本(或抛异常)。"""

    def __init__(self, content: Optional[str] = None, error: Optional[Exception] = None):
        self._content = content
        self._error = error
        self.prompts: List[str] = []

    def invoke(self, messages, **kwargs):
        prompt = messages[0]["content"]
        self.prompts.append(prompt)
        if self._error is not None:
            raise self._error
        return type("R", (), {"content": self._content})()


def _verifier(model, **kwargs):
    from lumen_services.agent_verifier import ToolVerifier

    return ToolVerifier(model, **kwargs)


def test_verifier_passes_on_valid_json():
    model = _FakeModel(json.dumps({
        "verdict": "pass",
        "violations": [],
        "suggested_fixes": [],
    }))
    v = _verifier(model)
    verdict = v.verify(tool_name="t", tool_result="rows=1", user_request="数一下")
    assert verdict.passed is True
    assert verdict.skipped is False
    assert verdict.violations == []


def test_verifier_fails_and_collects_violations():
    model = _FakeModel(json.dumps({
        "verdict": "fail",
        "violations": ["返回里的 42 在工具结果里找不到"],
        "suggested_fixes": ["重新调用并检查参数"],
    }))
    v = _verifier(model)
    verdict = v.verify(tool_name="t", tool_result="rows=1", user_request="数一下")
    assert verdict.passed is False
    assert verdict.violations == ["返回里的 42 在工具结果里找不到"]
    assert verdict.suggested_fixes == ["重新调用并检查参数"]


def test_verifier_handles_markdown_fenced_json():
    model = _FakeModel(
        "```json\n"
        + json.dumps({"verdict": "fail", "violations": ["v"], "suggested_fixes": []})
        + "\n```"
    )
    v = _verifier(model)
    verdict = v.verify(tool_name="t", tool_result="x")
    assert verdict.passed is False
    assert verdict.violations == ["v"]


def test_verifier_handles_prose_wrapped_json():
    """模型经常先说两句再贴 JSON —— 不能因为前面有散文就解析失败。"""
    model = _FakeModel(
        "我的判断如下："
        + json.dumps({"verdict": "pass", "violations": [], "suggested_fixes": []})
    )
    v = _verifier(model)
    verdict = v.verify(tool_name="t", tool_result="x")
    assert verdict.passed is True


def test_verifier_skips_when_output_is_garbage():
    """解析不了 → 跳过(放行),不能把聊天主链路搞挂。"""
    model = _FakeModel("我不知道,这是散文")
    v = _verifier(model)
    verdict = v.verify(tool_name="t", tool_result="x")
    assert verdict.skipped is True
    assert verdict.passed is True


def test_verifier_skips_when_model_raises():
    model = _FakeModel(error=RuntimeError("connection reset"))
    v = _verifier(model)
    verdict = v.verify(tool_name="t", tool_result="x")
    assert verdict.skipped is True
    assert verdict.passed is True


def test_verifier_rejects_extra_fields():
    """模型夹带额外字段 → strict schema 拒 → 跳过,不猜。"""
    model = _FakeModel(json.dumps({
        "verdict": "pass",
        "violations": [],
        "suggested_fixes": [],
        "score": 0.9,
    }))
    v = _verifier(model)
    verdict = v.verify(tool_name="t", tool_result="x")
    assert verdict.skipped is True


def test_verifier_prompt_carries_result_request_and_history():
    model = _FakeModel(json.dumps({
        "verdict": "pass", "violations": [], "suggested_fixes": [],
    }))
    v = _verifier(model)
    v.verify(
        tool_name="skill_7_text2sql",
        tool_args={"question": "3 月订单总额"},
        tool_result="**SQL**: select ...",
        user_request="3 月订单总额是多少",
        prior_violations=["上一轮:月份缺失"],
    )
    prompt = model.prompts[0]
    assert "skill_7_text2sql" in prompt
    assert "select ..." in prompt
    assert "3 月订单总额是多少" in prompt
    # 历史必须带 —— 不带的话每轮 critique 前后不一致,模型改不对
    assert "上一轮:月份缺失" in prompt


def test_verifier_truncates_long_tool_result():
    model = _FakeModel(json.dumps({
        "verdict": "pass", "violations": [], "suggested_fixes": [],
    }))
    v = _verifier(model, result_limit=300)
    v.verify(tool_name="t", tool_result="x" * 5000)
    prompt = model.prompts[0]
    assert "x" * 5000 not in prompt
    assert "x" * 200 in prompt


def test_verdict_to_dict_shape():
    from lumen_services.agent_verifier import VerificationVerdict

    d = VerificationVerdict(
        passed=False, violations=["a"], suggested_fixes=["b"], attempt=2,
    ).to_dict()
    assert d["verdict"] == "fail"
    assert d["passed"] is False
    assert d["violations"] == ["a"]
    assert d["attempt"] == 2
    # 必须可 JSON 序列化 —— 要落进 agent_steps
    json.dumps(d)


# ---------------------------------------------------------------------------
# 3. ChatService 循环
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, content: str = "", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []
        self.response_metadata = {"model": "fake-model"}
        self.usage_metadata = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}


class _ToolCallingThenAnswer:
    """第一次要工具,之后给最终答案。"""

    model = "fake-model"
    model_name = "fake-model"

    def __init__(self, answer: str = "final answer"):
        self._answer = answer
        self.calls = 0
        self.seen: List[Any] = []

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kwargs):
        self.calls += 1
        self.seen.append(messages)
        if self.calls == 1:
            return _Resp(tool_calls=[{"name": "sql", "args": {"q": "x"}, "id": "c1"}])
        return _Resp(content=self._answer)


class _SqlTool:
    """声明了 verifier_required 的高风险工具。"""

    name = "sql"
    metadata = {"side_effecting": True, "verifier_required": True}

    def __init__(self, result: str = "rows=1"):
        self._result = result

    def run(self, args):
        return self._result


class _FakeVerifier:
    """假校验器 —— 按预设脚本返回结论。"""

    def __init__(self, verdicts: List[Any], max_rounds: int = 4):
        self._verdicts = list(verdicts)
        self.max_rounds = max_rounds
        self.calls: List[Dict[str, Any]] = []

    def verify(self, **kwargs):
        self.calls.append(kwargs)
        if self._verdicts:
            return self._verdicts.pop(0)
        from lumen_services.agent_verifier import VerificationVerdict

        return VerificationVerdict(passed=True)


def _service(model):
    from lumen_services.chat_service import ChatService

    svc = ChatService.__new__(ChatService)
    svc.chat_model = model
    return svc


def _run(svc, tools, verifier=None):
    """跑一轮 agent 循环,返回 (输出 chunk, on_tool_step 收到的 step 列表)。"""
    out: List[str] = []
    steps: List[Dict[str, Any]] = []

    async def _go():
        async for chunk in svc.stream_chat_messages(
            [{"role": "user", "content": "3 月订单总额"}],
            tools=tools,
            on_tool_step=steps.append,
            tool_verifier=verifier,
        ):
            out.append(chunk)

    asyncio.run(_go())
    return out, steps


def test_loop_records_verification_pass():
    from lumen_services.agent_verifier import VerificationVerdict

    model = _ToolCallingThenAnswer()
    out, steps = _run(
        _service(model),
        [_SqlTool()],
        _FakeVerifier([VerificationVerdict(passed=True)]),
    )
    assert len(steps) == 1
    assert steps[0]["verification"]["verdict"] == "pass"
    assert out == ["final answer"]


def test_loop_feeds_critique_back_to_the_model():
    """校验不过 → critique 必须回到模型手里(它才能改参数重试)。"""
    from lumen_services.agent_verifier import VerificationVerdict

    model = _ToolCallingThenAnswer()
    verifier = _FakeVerifier([
        VerificationVerdict(
            passed=False,
            violations=["返回里的 999 在工具结果里找不到"],
            suggested_fixes=["把月份参数补上重试"],
        ),
    ])
    out, steps = _run(_service(model), [_SqlTool()], verifier)

    assert steps[0]["verification"]["verdict"] == "fail"
    # 模型第二轮看到的消息里必须有 critique
    second_round = model.seen[1]
    dumped = json.dumps(
        [getattr(m, "content", m) for m in second_round], ensure_ascii=False
    )
    assert "verification_failed" in dumped
    assert "把月份参数补上重试" in dumped
    # 原始结果也要在 —— 模型得知道工具到底返回了什么
    assert "rows=1" in dumped


def test_loop_stops_verifying_after_cap():
    """轮数用满 → 不再校验,直接放行(不再逼模型重试)。"""
    from lumen_services.agent_verifier import VerificationVerdict

    model = _ToolCallingThenAnswer()
    verifier = _FakeVerifier(
        [VerificationVerdict(passed=False, violations=["v"])],
        max_rounds=1,
    )
    out, steps = _run(_service(model), [_SqlTool()], verifier)
    # 只校验了 1 轮(模型第二轮就回答了,没再调工具)
    assert len(verifier.calls) == 1
    assert steps[0]["verification"]["verdict"] == "fail"


def test_loop_skips_readonly_tools():
    """没有声明 verifier_required 的工具不校验 —— 不给白花的钱。"""

    class _PlainTool:
        name = "plain"
        metadata = {"side_effecting": False}

        def run(self, args):
            return "ok"

    model = _ToolCallingThenAnswer()
    verifier = _FakeVerifier([])
    out, steps = _run(_service(model), [_PlainTool()], verifier)
    assert verifier.calls == []
    assert "verification" not in steps[0]


# ---------------------------------------------------------------------------
# 4. 哪些工具会被校验 —— executor 自己声明
# ---------------------------------------------------------------------------

class _FakeSkill:
    """最小 skill 桩(to_langchain_tool 只读这几个字段)。"""

    def __init__(self, skill_id: int, type_config: Dict[str, Any], description: str = "d"):
        self.id = skill_id
        self.type_config = type_config
        self.description = description
        self.name = "s"


def test_http_write_tool_is_verified():
    from lumen_services.skill_executors.http import HttpExecutor

    tool = HttpExecutor().to_langchain_tool(
        _FakeSkill(1, {"url": "https://example.com/x", "method": "POST"}),
        tenant_id=1,
    )
    assert tool.metadata["verifier_required"] is True
    assert tool.metadata["side_effecting"] is True


def test_http_get_tool_is_not_verified():
    """GET 是只读的 —— 不校验(误报只会白白拖慢)。"""
    from lumen_services.skill_executors.http import HttpExecutor

    tool = HttpExecutor().to_langchain_tool(
        _FakeSkill(2, {"url": "https://example.com/x", "method": "GET"}),
        tenant_id=1,
    )
    assert tool.metadata["verifier_required"] is False
    assert tool.metadata["side_effecting"] is False


def test_text2sql_tool_is_verified():
    from lumen_services.skill_executors.text2sql import Text2SqlExecutor

    tool = Text2SqlExecutor().to_langchain_tool(
        _FakeSkill(3, {"data_source_name": "默认 ai_platform"}),
        tenant_id=1,
    )
    assert tool.metadata["verifier_required"] is True


def test_kb_tool_is_not_verified():
    from lumen_services.skill_executors.knowledge_retrieval import (
        KnowledgeRetrievalExecutor,
    )

    tool = KnowledgeRetrievalExecutor().to_langchain_tool(
        _FakeSkill(4, {"kb_id": 1, "top_k": 3}),
        tenant_id=1,
    )
    assert tool.metadata["verifier_required"] is False


# ---------------------------------------------------------------------------
# 5. SSE 事件带上校验结论
# ---------------------------------------------------------------------------

def test_tool_result_event_carries_verification():
    from lumen_services.agent_events import build_tool_result_event

    ev = build_tool_result_event({
        "index": 0,
        "name": "sql",
        "ok": True,
        "result_preview": "rows=0",
        "verification": {"verdict": "fail", "attempt": 1},
    })
    assert ev["tool_result"]["verification"]["verdict"] == "fail"


def test_tool_result_event_without_verification_is_none():
    """没校验的工具 → verification 为 None(不是缺字段)。"""
    from lumen_services.agent_events import build_tool_result_event

    ev = build_tool_result_event({"index": 0, "name": "kb", "ok": True})
    assert ev["tool_result"]["verification"] is None
