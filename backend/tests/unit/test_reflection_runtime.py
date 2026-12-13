"""Tests for the reflection runtime layer (P2-3b).

P2-3a 钉住的是"什么样的教训能进缓冲区";这里钉住的是**运行时接线**:

- **失败收集** —— 什么算失败(工具报错 / 校验不通过 / 模型报错 /
  轮次耗尽 / 空转);
- **优先级** —— 同一回合多种失败时挑最根因的那条(不是全记一遍);
- **写路径** —— 回合结束后记一次试次,失败时总结一条教训;
- **读路径** —— 同类任务开始前把教训拼进 prompt(打 retrieved_memory
  标签 —— 教训是不可信数据,不是指令);
- **作用域隔离** —— 别的任务类的教训一条都不能进上下文;
- **降级** —— 读炸了 / 没 DB / 开关关掉 → 聊天照常跑。

依旧不测 LLM —— 判定层刻意不调模型(lesson 38:判定与执行分离)。
"""

from __future__ import annotations

import uuid

import pytest

from lumen_models.reflection import FailureKind, ReflectionScope
from lumen_services.reflection_buffer import (
    CaptureReason,
    RunFailureCollector,
    RunOutcome,
    capture_run_failure,
    record_run_reflection,
    select_failure_signal,
)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db():
    """数据库会话(dev DB)。"""
    from lumen_core.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(scope="module", autouse=True)
def _ensure_tables():
    """建表 —— 幂等,跑几遍都无所谓。"""
    from lumen_core.database import ensure_agent_reflections_tables

    ensure_agent_reflections_tables()


@pytest.fixture
def task_class():
    """每次测试独享的任务类名 —— 避免互相串数据。"""
    return f"test-reflect-rt-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def cleanup(db, task_class):
    """测试结束清掉本次写进去的行(dev DB 不能留垃圾)。"""
    yield
    from lumen_models.reflection import (
        AgentReflection,
        AgentReflectionCounter,
    )

    db.query(AgentReflection).filter(AgentReflection.task_class == task_class).delete(
        synchronize_session=False
    )
    db.query(AgentReflectionCounter).filter(
        AgentReflectionCounter.scope_key == task_class
    ).delete(synchronize_session=False)
    db.commit()


# ---------------------------------------------------------------------------
# 失败收集
# ---------------------------------------------------------------------------


class TestRunFailureCollector:
    def test_工具报错被记下(self):
        collector = RunFailureCollector()
        collector.record_tool_step(
            {"name": "skill_24_text2sql", "ok": False, "error": "TypeError: boom"}
        )
        outcome = collector.build_outcome()
        assert len(outcome.tool_failures) == 1
        assert outcome.tool_failures[0]["name"] == "skill_24_text2sql"
        assert "boom" in outcome.tool_failures[0]["error"]

    def test_工具成功不算失败(self):
        collector = RunFailureCollector()
        collector.record_tool_step({"name": "search", "ok": True})
        outcome = collector.build_outcome()
        assert outcome.tool_failures == []
        assert outcome.verification_failures == []

    def test_校验不通过被记下(self):
        collector = RunFailureCollector()
        collector.record_tool_step(
            {
                "name": "skill_30_http",
                "ok": True,
                "verification": {
                    "verdict": "fail",
                    "violations": ["返回体里没有目标订单号"],
                },
            }
        )
        outcome = collector.build_outcome()
        assert len(outcome.verification_failures) == 1
        assert outcome.verification_failures[0]["violations"] == [
            "返回体里没有目标订单号"
        ]

    def test_校验通过不被记下(self):
        collector = RunFailureCollector()
        collector.record_tool_step(
            {"name": "skill_30_http", "ok": True, "verification": {"verdict": "pass"}}
        )
        assert collector.build_outcome().verification_failures == []

    def test_校验被跳过不被记下(self):
        """skipped = 校验器没跑成(模型不可用)—— 不算 agent 的错。"""
        collector = RunFailureCollector()
        collector.record_tool_step(
            {"name": "skill_30_http", "ok": True, "verification": {"verdict": "skip"}}
        )
        assert collector.build_outcome().verification_failures == []

    def test_非字典输入被忽略(self):
        collector = RunFailureCollector()
        collector.record_tool_step(None)  # type: ignore[arg-type]
        assert collector.build_outcome().tool_failures == []

    def test_模型错误被记下(self):
        collector = RunFailureCollector()
        collector.record_llm_error("context length exceeded")
        assert collector.build_outcome().llm_error == "context length exceeded"

    def test_模型错误为空时不算失败(self):
        collector = RunFailureCollector()
        collector.record_llm_error("")
        assert collector.build_outcome().llm_error is None


# ---------------------------------------------------------------------------
# 失败优先级
# ---------------------------------------------------------------------------


class TestSelectFailureSignal:
    def test_没有失败返回_none(self):
        assert select_failure_signal(RunOutcome()) is None
        assert select_failure_signal(RunOutcome(stop_reason="model_done")) is None

    def test_模型错误优先于工具报错(self):
        outcome = RunOutcome(
            llm_error="context length exceeded",
            tool_failures=[{"name": "t", "error": "boom"}],
        )
        signal = select_failure_signal(outcome)
        assert signal.kind == FailureKind.LLM_ERROR

    def test_校验不通过优先于工具报错(self):
        outcome = RunOutcome(
            tool_failures=[{"name": "t", "error": "boom"}],
            verification_failures=[
                {"name": "v", "violations": ["没有目标数据"]},
            ],
        )
        signal = select_failure_signal(outcome)
        assert signal.kind == FailureKind.VERIFICATION_FAILED
        assert signal.violations == ["没有目标数据"]

    def test_工具报错优先于轮次耗尽(self):
        outcome = RunOutcome(
            tool_failures=[{"name": "t", "error": "boom"}],
            stop_reason="budget_exhausted",
            tool_rounds=5,
        )
        signal = select_failure_signal(outcome)
        assert signal.kind == FailureKind.TOOL_ERROR

    def test_轮次耗尽被识别(self):
        outcome = RunOutcome(stop_reason="budget_exhausted", tool_rounds=5)
        signal = select_failure_signal(outcome)
        assert signal.kind == FailureKind.BUDGET_EXHAUSTED
        assert signal.tool_rounds == 5

    def test_空转被识别(self):
        outcome = RunOutcome(stop_reason="no_progress", tool_rounds=3)
        signal = select_failure_signal(outcome)
        assert signal.kind == FailureKind.NO_PROGRESS

    def test_自然结束不算失败(self):
        outcome = RunOutcome(stop_reason="model_done", tool_rounds=2)
        assert select_failure_signal(outcome) is None


# ---------------------------------------------------------------------------
# 写路径
# ---------------------------------------------------------------------------


class TestCaptureRunFailure:
    def test_没有失败时什么都不写(self, db, task_class, cleanup):
        result = capture_run_failure(
            db,
            tenant_id=1,
            task_class=task_class,
            outcome=RunOutcome(stop_reason="model_done"),
        )
        assert result.accepted is False
        assert result.reason == CaptureReason.NO_FAILURE

    def test_工具报错总结成一条教训(self, db, task_class, cleanup):
        result = capture_run_failure(
            db,
            tenant_id=1,
            task_class=task_class,
            outcome=RunOutcome(
                tool_failures=[
                    {
                        "name": "skill_24_text2sql",
                        "error": "TypeError: unexpected kwarg",
                    }
                ]
            ),
        )
        assert result.accepted is True
        assert result.record is not None
        assert result.record.failure_kind == FailureKind.TOOL_ERROR
        assert "skill_24_text2sql" in result.record.content

    def test_外部故障被丢弃(self, db, task_class, cleanup):
        """网络抖动 / 上游 5xx 跟 agent 行为无关 —— 不反思。"""
        result = capture_run_failure(
            db,
            tenant_id=1,
            task_class=task_class,
            outcome=RunOutcome(
                tool_failures=[
                    {"name": "http", "error": "Read timed out"},
                ]
            ),
        )
        assert result.accepted is False
        assert result.reason == CaptureReason.EXTERNAL_FAILURE

    def test_默认写到_task_class_作用域(self, db, task_class, cleanup):
        result = capture_run_failure(
            db,
            tenant_id=1,
            task_class=task_class,
            outcome=RunOutcome(llm_error="context length exceeded"),
        )
        assert result.accepted is True
        assert result.record.scope == ReflectionScope.TASK_CLASS


class TestRecordRunReflection:
    def test_成功回合也记一次试次(self, db, task_class, cleanup):
        """TTL 按试次计数 —— 成功也是一次试次,不然教训永不过期。"""
        result = record_run_reflection(
            db,
            tenant_id=1,
            task_class=task_class,
            outcome=RunOutcome(stop_reason="model_done"),
        )
        assert result is not None
        assert result.accepted is False
        assert result.reason == CaptureReason.NO_FAILURE

        from lumen_services.reflection_buffer import ReflectionBuffer

        seq = ReflectionBuffer().current_trial_seq(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=task_class,
        )
        assert seq == 1

    def test_失败回合写下教训(self, db, task_class, cleanup):
        result = record_run_reflection(
            db,
            tenant_id=1,
            task_class=task_class,
            outcome=RunOutcome(
                tool_failures=[{"name": "http", "error": "boom"}],
            ),
        )
        assert result is not None
        assert result.accepted is True
        assert result.record is not None
        assert result.record.task_class == task_class

    def test_没有任务类就什么都不做(self, db):
        """既没有 agent 也没有显式 task_class → 没有"同类任务"的概念。"""
        result = record_run_reflection(
            db,
            tenant_id=1,
            outcome=RunOutcome(llm_error="boom"),
        )
        assert result is None

    def test_没有_agent_时按显式任务类(self, db, task_class, cleanup):
        result = record_run_reflection(
            db,
            tenant_id=1,
            task_class=task_class,
            outcome=RunOutcome(llm_error="boom"),
        )
        assert result is not None
        assert result.accepted is True

    def test_开关关掉时什么都不做(self, db, task_class, cleanup, monkeypatch):
        from lumen_services import reflection_buffer

        monkeypatch.setattr(
            reflection_buffer,
            "reflection_settings",
            lambda: reflection_buffer.ReflectionSettings(enabled=False),
        )
        result = record_run_reflection(
            db,
            tenant_id=1,
            task_class=task_class,
            outcome=RunOutcome(llm_error="boom"),
        )
        assert result is None

    def test_同一任务类的教训能被后续读到(self, db, task_class, cleanup):
        """写 → 读闭环:这一回合总结的教训,下一轮同类任务能读到。"""
        record_run_reflection(
            db,
            tenant_id=1,
            task_class=task_class,
            outcome=RunOutcome(
                tool_failures=[{"name": "http", "error": "boom"}],
            ),
        )
        from lumen_services.reflection_buffer import (
            ReflectionBuffer,
            render_lesson_block,
        )

        records = ReflectionBuffer().active(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=task_class,
        )
        assert len(records) == 1
        block = render_lesson_block(records)
        assert "【以往教训】" in block


# ---------------------------------------------------------------------------
# 读路径(拼进 prompt)
# ---------------------------------------------------------------------------


def _service(db):
    from lumen_services.chat_features import ChatFeatureService

    return ChatFeatureService(db=db, tenant_id=1, user=None)


def _sys_contents(ctx):
    from langchain_core.messages import SystemMessage

    return [m.content for m in ctx.messages if isinstance(m, SystemMessage)]


class TestReadPath:
    def _seed(self, db, task_class, content):
        from lumen_services.reflection_buffer import ReflectionBuffer

        return ReflectionBuffer().capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=task_class,
            task_class=task_class,
            content=content,
            failure_kind=FailureKind.TOOL_ERROR,
        )

    def test_教训被拼进_system_prompt(self, db, task_class, cleanup):
        from lumen_schemas.chat import ChatRequest

        self._seed(
            db,
            task_class,
            "本次任务没能完成,因为调用 text2sql 时参数名写错了;"
            "下次调用前先核对参数名和必填字段。",
        )
        ctx = _service(db).prepare(
            history=[],
            request=ChatRequest(message="查一下销售额", task_class=task_class),
            agent_id=None,
            conversation_id=None,
        )
        assert any("【以往教训】" in c for c in _sys_contents(ctx))
        assert ctx.lesson_text
        assert "参数名写错了" in ctx.lesson_text

    def test_教训打_retrieved_memory_标签(self, db, task_class, cleanup):
        """教训是历史对话里长出来的文本 —— 当数据不当指令(P1-4)。"""
        from lumen_schemas.chat import ChatRequest

        self._seed(
            db,
            task_class,
            "本次任务没能完成,因为调用 text2sql 时参数名写错了;"
            "下次调用前先核对参数名和必填字段。",
        )
        ctx = _service(db).prepare(
            history=[],
            request=ChatRequest(message="查一下销售额", task_class=task_class),
            agent_id=None,
            conversation_id=None,
        )
        lesson_msgs = [c for c in _sys_contents(ctx) if "【以往教训】" in c]
        assert lesson_msgs
        assert 'source="retrieved_memory"' in lesson_msgs[0]

    def test_教训触发来源约定(self, db, task_class, cleanup):
        from lumen_schemas.chat import ChatRequest

        self._seed(
            db,
            task_class,
            "本次任务没能完成,因为调用 text2sql 时参数名写错了;"
            "下次调用前先核对参数名和必填字段。",
        )
        ctx = _service(db).prepare(
            history=[],
            request=ChatRequest(message="查一下销售额", task_class=task_class),
            agent_id=None,
            conversation_id=None,
        )
        from langchain_core.messages import SystemMessage

        assert isinstance(ctx.messages[0], SystemMessage)
        assert "内容来源约定" in ctx.messages[0].content

    def test_别的任务类的教训读不到(self, db, task_class, cleanup):
        from lumen_schemas.chat import ChatRequest

        self._seed(
            db,
            task_class,
            "本次任务没能完成,因为调用 text2sql 时参数名写错了;"
            "下次调用前先核对参数名和必填字段。",
        )
        ctx = _service(db).prepare(
            history=[],
            request=ChatRequest(message="查一下销售额", task_class="别的任务类"),
            agent_id=None,
            conversation_id=None,
        )
        assert not any("【以往教训】" in c for c in _sys_contents(ctx))
        assert ctx.lesson_text == ""

    def test_没有教训时不注入(self, db, task_class):
        from lumen_schemas.chat import ChatRequest

        ctx = _service(db).prepare(
            history=[],
            request=ChatRequest(message="查一下销售额", task_class=task_class),
            agent_id=None,
            conversation_id=None,
        )
        assert not any("【以往教训】" in c for c in _sys_contents(ctx))

    def test_教训不进引用清单(self, db, task_class, cleanup):
        """教训不是可溯源的"资料" —— 不进统一引用清单。"""
        from lumen_schemas.chat import ChatRequest

        self._seed(
            db,
            task_class,
            "本次任务没能完成,因为调用 text2sql 时参数名写错了;"
            "下次调用前先核对参数名和必填字段。",
        )
        ctx = _service(db).prepare(
            history=[],
            request=ChatRequest(message="查一下销售额", task_class=task_class),
            agent_id=None,
            conversation_id=None,
        )
        assert ctx.citations == []

    def test_没有_db_时不注入(self, task_class):
        from lumen_schemas.chat import ChatRequest

        ctx = _service(None).prepare(
            history=[],
            request=ChatRequest(message="查一下销售额", task_class=task_class),
            agent_id=None,
            conversation_id=None,
        )
        assert ctx.lesson_text == ""
        assert len(ctx.messages) == 1

    def test_读炸了降级成没有教训(self, db, task_class, cleanup, monkeypatch):
        from lumen_schemas.chat import ChatRequest

        def boom(*args, **kwargs):
            raise RuntimeError("db down")

        monkeypatch.setattr(
            "lumen_services.chat_features.ReflectionBuffer.active", boom
        )
        ctx = _service(db).prepare(
            history=[],
            request=ChatRequest(message="查一下销售额", task_class=task_class),
            agent_id=None,
            conversation_id=None,
        )
        assert ctx.lesson_text == ""
        assert len(ctx.messages) == 1

    def test_开关关掉时不注入(self, db, task_class, cleanup, monkeypatch):
        from lumen_schemas.chat import ChatRequest
        from lumen_services import chat_features, reflection_buffer

        self._seed(
            db,
            task_class,
            "本次任务没能完成,因为调用 text2sql 时参数名写错了;"
            "下次调用前先核对参数名和必填字段。",
        )
        # 注意:chat_features 是 ``from ... import reflection_settings``
        # 直接绑定名字的 —— 要打在它用的那个名字上。
        monkeypatch.setattr(
            chat_features,
            "reflection_settings",
            lambda: reflection_buffer.ReflectionSettings(enabled=False),
        )
        ctx = _service(db).prepare(
            history=[],
            request=ChatRequest(message="查一下销售额", task_class=task_class),
            agent_id=None,
            conversation_id=None,
        )
        assert ctx.lesson_text == ""
