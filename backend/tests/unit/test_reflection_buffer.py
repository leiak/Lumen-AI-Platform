"""Tests for the episodic reflection buffer (P2-3).

覆盖课程(phase 14 lesson 03 —— Reflexion)对情节记忆的硬要求:

- **反思形状** —— "I failed to do X because Y; next time, Z.":既要说清
  为什么失败,也要给出具体的下一步动作;
- **hard reject:不可执行** —— "be more careful next time" 这种空话不收;
- **hard reject:含密钥** —— 引用了 API key / token / PII 的教训不落库;
- **外部故障不反思** —— 网络 / 上游 5xx 跟 agent 行为无关,丢掉;
- **TTL 按试次计数,不按墙钟** —— 走过 N 次试次后教训过期;
- **scope 政策** —— 默认 task_class;**不得自动升级到 agent 作用域**;
- **去重** —— 完全相同折叠成一条;近似重复只留最新;
- **prompt 集成** —— 最多 6 条,超出的折叠成一条摘要项。

不测 LLM —— 判定层刻意不调模型(lesson 38:判定与执行分离)。
"""

from __future__ import annotations

import uuid

import pytest

from lumen_models.reflection import FailureKind, ReflectionScope
from lumen_services.reflection_buffer import (
    CaptureReason,
    DEFAULT_PROMPT_ITEMS,
    DEFAULT_TTL_TRIALS,
    FailureSignal,
    ReflectionBuffer,
    build_reflection,
    contains_secret,
    is_actionable,
    is_external_failure,
    is_user_specific,
    redact_secrets,
    render_lesson_block,
    resolve_task_class,
    text_similarity,
)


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
def scope_key():
    """每次测试独享的 scope_key —— 避免互相串数据。"""
    return f"test-reflect-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def cleanup(db, scope_key):
    """测试结束清掉本次写进去的行(dev DB 不能留垃圾)。"""
    yield
    from lumen_models.reflection import (
        AgentReflection,
        AgentReflectionCounter,
    )

    db.query(AgentReflection).filter(AgentReflection.scope_key == scope_key).delete(
        synchronize_session=False
    )
    db.query(AgentReflectionCounter).filter(
        AgentReflectionCounter.scope_key == scope_key
    ).delete(synchronize_session=False)
    db.commit()


# ---------------------------------------------------------------------------
# 任务类
# ---------------------------------------------------------------------------


class TestResolveTaskClass:
    def test_显式指定优先(self):
        assert resolve_task_class(agent_id=3, explicit="周报生成") == "周报生成"

    def test_显式指定会去掉首尾空白(self):
        assert resolve_task_class(explicit="  工单处理  ") == "工单处理"

    def test_没有显式指定时按_agent_兜底(self):
        assert resolve_task_class(agent_id=7) == "agent:7"

    def test_两者都没有时返回_none(self):
        assert resolve_task_class() is None


# ---------------------------------------------------------------------------
# 质量门
# ---------------------------------------------------------------------------


class TestContainsSecret:
    @pytest.mark.parametrize(
        "text",
        [
            "api key 是 sk-abcdefghijklmnopqrstuvwx",
            "密码 password: hunter2hunter2",
            "token = abcdefghijklmnop",
            "Authorization: Bearer abcdefghijklmnopqrst",
            "联系 13800138000",
            "邮箱 zhangsan@example.com",
            "身份证 110101199003071234",
        ],
    )
    def test_命中敏感模式(self, text):
        assert contains_secret(text) is True

    def test_普通文本不命中(self):
        assert (
            contains_secret("调用 text2sql 时参数名写错了,下次先核对 schema") is False
        )

    def test_空串不命中(self):
        assert contains_secret("") is False


class TestRedactSecrets:
    def test_密钥被替换成占位符(self):
        out = redact_secrets("key=sk-abcdefghijklmnopqrstuvwx")
        assert "sk-abcdefghijklmnopqrstuvwx" not in out
        assert "[已脱敏]" in out

    def test_普通文本原样返回(self):
        text = "下次先核对参数 schema"
        assert redact_secrets(text) == text


class TestIsActionable:
    def test_完整形状算可执行(self):
        text = "本次任务没能完成,因为调用工具 text2sql 时参数名写错了;下次调用前先核对参数名和必填字段。"
        assert is_actionable(text) is True

    def test_空泛的更仔细被拒(self):
        assert is_actionable("下次要更仔细一点") is False

    def test_英文空泛短语被拒(self):
        assert is_actionable("be more careful next time") is False

    def test_没有因果标记被拒(self):
        assert is_actionable("下次调用工具前先核对参数名和必填字段再重试") is False

    def test_没有下次动作被拒(self):
        assert is_actionable("本次任务没能完成,因为调用工具时参数名写错了。") is False

    def test_太短被拒(self):
        assert is_actionable("因为错了;下次改") is False

    def test_空串被拒(self):
        assert is_actionable("") is False


class TestIsExternalFailure:
    def test_超时算外部故障(self):
        assert is_external_failure(FailureKind.TOOL_ERROR, "Read timed out") is True

    def test_连接被拒算外部故障(self):
        assert is_external_failure(FailureKind.TOOL_ERROR, "Connection refused") is True

    def test_上游_5xx_算外部故障(self):
        assert (
            is_external_failure(FailureKind.TOOL_ERROR, "503 Service Unavailable")
            is True
        )

    def test_限流算外部故障(self):
        assert (
            is_external_failure(FailureKind.TOOL_ERROR, "429 Too Many Requests") is True
        )

    def test_校验不通过永远不是外部故障(self):
        assert is_external_failure(FailureKind.VERIFICATION_FAILED, "timeout") is False

    def test_轮次耗尽永远不是外部故障(self):
        assert is_external_failure(FailureKind.BUDGET_EXHAUSTED, "timeout") is False

    def test_没有错误原文时不算外部故障(self):
        assert is_external_failure(FailureKind.TOOL_ERROR, "") is False


class TestIsUserSpecific:
    def test_提到用户偏好算用户特有(self):
        assert is_user_specific("用户偏好用中文回答,下次直接用中文") is True

    def test_纯技术教训不算用户特有(self):
        assert is_user_specific("调用工具时参数名写错了,下次先核对 schema") is False


class TestTextSimilarity:
    def test_完全相同是_1(self):
        assert text_similarity("一样的文本", "一样的文本") == 1.0

    def test_毫不相干接近_0(self):
        assert text_similarity("今天天气不错", "数据库连接池超时") < 0.3

    def test_短文本被长文本包含算高度重复(self):
        long_text = (
            "调用 text2sql 时参数名写错了;下次调用前先核对参数名和必填字段。" * 3
        )
        short_text = "调用 text2sql 时参数名写错了;下次调用前先核对参数名和必填字段。"
        assert text_similarity(long_text, short_text) >= 0.9

    def test_空串相似度为_0(self):
        assert text_similarity("", "abc") == 0.0


# ---------------------------------------------------------------------------
# 确定性反思生成
# ---------------------------------------------------------------------------


class TestBuildReflection:
    @pytest.mark.parametrize(
        "signal",
        [
            FailureSignal(
                kind=FailureKind.TOOL_ERROR,
                tool_name="skill_24_text2sql",
                error="TypeError: unexpected keyword argument 'order_total'",
            ),
            FailureSignal(
                kind=FailureKind.VERIFICATION_FAILED,
                tool_name="skill_30_http",
                violations=["返回体里没有目标订单号"],
            ),
            FailureSignal(kind=FailureKind.BUDGET_EXHAUSTED, tool_rounds=5),
            FailureSignal(kind=FailureKind.NO_PROGRESS),
            FailureSignal(kind=FailureKind.LLM_ERROR, error="context length exceeded"),
        ],
    )
    def test_每种失败都生成可执行的教训(self, signal):
        text = build_reflection(signal)
        assert text, "不该生成空教训"
        assert is_actionable(text) is True, f"生成的教训不可执行:{text}"
        assert contains_secret(text) is False

    def test_工具报错会带上工具名(self):
        text = build_reflection(
            FailureSignal(
                kind=FailureKind.TOOL_ERROR,
                tool_name="skill_24_text2sql",
                error="boom",
            )
        )
        assert "skill_24_text2sql" in text

    def test_报错原文里的密钥会被脱敏(self):
        text = build_reflection(
            FailureSignal(
                kind=FailureKind.TOOL_ERROR,
                tool_name="http",
                error="auth failed with sk-abcdefghijklmnopqrstuvwx",
            )
        )
        assert "sk-abcdefghijklmnopqrstuvwx" not in text
        assert contains_secret(text) is False


# ---------------------------------------------------------------------------
# prompt 渲染
# ---------------------------------------------------------------------------


class TestRenderLessonBlock:
    def _records(self, count, offset=0):
        from lumen_services.reflection_buffer import ReflectionRecord

        return [
            ReflectionRecord(
                id=i + offset,
                scope=ReflectionScope.TASK_CLASS,
                scope_key="agent:1",
                task_class="agent:1",
                trial_id=None,
                trial_seq=i + offset,
                ttl_trials=DEFAULT_TTL_TRIALS,
                content=f"第 {i + offset} 次失败留下的教训,因为参数写错了;下次先核对参数。",
                failure_kind=FailureKind.TOOL_ERROR,
                evaluator_score=None,
                created_at=None,
            )
            for i in range(count)
        ]

    def test_没有教训返回空串(self):
        assert render_lesson_block([]) == ""

    def test_渲染出抬头和每条教训(self):
        out = render_lesson_block(self._records(2))
        assert "【以往教训】" in out
        assert "第 0 次失败留下的教训" in out
        assert "第 1 次失败留下的教训" in out

    def test_最多展开_6_条(self):
        out = render_lesson_block(self._records(10))
        # 6 条明细 + 1 条摘要项
        assert out.count("- [试次 ") == DEFAULT_PROMPT_ITEMS

    def test_溢出折叠成一条摘要项(self):
        out = render_lesson_block(self._records(10))
        assert "另有 4 条较早的教训未展开" in out

    def test_没溢出时没有摘要项(self):
        out = render_lesson_block(self._records(3))
        assert "未展开" not in out


# ---------------------------------------------------------------------------
# 缓冲区读写
# ---------------------------------------------------------------------------


class TestReflectionBuffer:
    def test_试次计数器递增(self, db, scope_key):
        buffer = ReflectionBuffer()
        first = buffer.record_trial(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
        )
        second = buffer.record_trial(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
        )
        assert second == first + 1

    def test_不同作用域的计数器互不影响(self, db, scope_key):
        buffer = ReflectionBuffer()
        a = buffer.record_trial(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
        )
        b = buffer.record_trial(
            db,
            tenant_id=1,
            scope=ReflectionScope.USER,
            scope_key=scope_key,
        )
        assert a == 1
        assert b == 1

    def test_捕获一条教训(self, db, scope_key, cleanup):
        buffer = ReflectionBuffer()
        result = buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
            task_class=scope_key,
            content="本次任务没能完成,因为参数名写错了;下次调用前先核对参数名和必填字段。",
            failure_kind=FailureKind.TOOL_ERROR,
        )
        assert result.accepted is True
        assert result.reason == CaptureReason.OK
        assert result.record is not None
        assert result.record.content

    def test_agent_作用域被拒(self, db, scope_key, cleanup):
        """课程 hard reject:不得自动升级到 agent 作用域。"""
        buffer = ReflectionBuffer()
        result = buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.AGENT,
            scope_key=scope_key,
            task_class=scope_key,
            content="本次任务没能完成,因为参数名写错了;下次调用前先核对参数名和必填字段。",
            failure_kind=FailureKind.TOOL_ERROR,
        )
        assert result.accepted is False
        assert result.reason == CaptureReason.SCOPE_NOT_ALLOWED

    def test_含密钥的教训被拒(self, db, scope_key, cleanup):
        buffer = ReflectionBuffer()
        result = buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
            task_class=scope_key,
            content="本次任务没能完成,因为参数名写错了;下次用 key sk-abcdefghijklmnopqrstuvwx 重试。",
            failure_kind=FailureKind.TOOL_ERROR,
        )
        assert result.accepted is False
        assert result.reason == CaptureReason.CONTAINS_SECRET

    def test_不可执行的教训被拒(self, db, scope_key, cleanup):
        buffer = ReflectionBuffer()
        result = buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
            task_class=scope_key,
            content="下次要更仔细一点",
            failure_kind=FailureKind.TOOL_ERROR,
        )
        assert result.accepted is False
        assert result.reason == CaptureReason.NOT_ACTIONABLE

    def test_user_作用域要求确实是用户特有(self, db, scope_key, cleanup):
        buffer = ReflectionBuffer()
        result = buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.USER,
            scope_key=scope_key,
            task_class=scope_key,
            content="本次任务没能完成,因为参数名写错了;下次调用前先核对参数名和必填字段。",
            failure_kind=FailureKind.TOOL_ERROR,
        )
        assert result.accepted is False
        assert result.reason == CaptureReason.NOT_USER_SPECIFIC

    def test_user_作用域接受用户特有偏好(self, db, scope_key, cleanup):
        buffer = ReflectionBuffer()
        result = buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.USER,
            scope_key=scope_key,
            task_class=scope_key,
            content="本次任务没能完成,因为用户偏好中文表格;下次直接输出中文表格。",
            failure_kind=FailureKind.TOOL_ERROR,
        )
        assert result.accepted is True

    def test_完全相同的教训折叠成一条(self, db, scope_key, cleanup):
        buffer = ReflectionBuffer()
        text = "本次任务没能完成,因为参数名写错了;下次调用前先核对参数名和必填字段。"
        first = buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
            task_class=scope_key,
            content=text,
            failure_kind=FailureKind.TOOL_ERROR,
        )
        second = buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
            task_class=scope_key,
            content=text,
            failure_kind=FailureKind.TOOL_ERROR,
        )
        assert first.accepted is True
        assert second.accepted is False
        assert second.reason == CaptureReason.DUPLICATE

        active = buffer.active(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
        )
        assert len(active) == 1

    def test_近似重复只留最新的一条(self, db, scope_key, cleanup):
        buffer = ReflectionBuffer()
        old_text = (
            "本次任务没能完成,因为调用 text2sql 时把参数名写错了;"
            "下次调用前先核对参数名和必填字段。"
        )
        # 只差一个字 —— 不是完全重复,但实质上是同一条教训。
        new_text = (
            "本次任务没能完成,因为调用 text2sql 时把参数名写错了啊;"
            "下次调用前先核对参数名和必填字段。"
        )
        first = buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
            task_class=scope_key,
            content=old_text,
            failure_kind=FailureKind.TOOL_ERROR,
        )
        assert first.accepted is True
        result = buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
            task_class=scope_key,
            content=new_text,
            failure_kind=FailureKind.TOOL_ERROR,
        )
        assert result.accepted is True
        assert result.superseded_id == first.record.id

        active = buffer.active(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
        )
        assert len(active) == 1
        assert active[0].content == new_text

    def test_ttl_按试次计数而不是墙钟(self, db, scope_key, cleanup):
        """走过 N 次试次后教训过期 —— 期间不经过任何时间。"""
        buffer = ReflectionBuffer()
        buffer.record_trial(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
        )
        buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
            task_class=scope_key,
            content="本次任务没能完成,因为参数名写错了;下次调用前先核对参数名和必填字段。",
            failure_kind=FailureKind.TOOL_ERROR,
            trial_seq=1,
        )

        # 还差几次才过期(写第 1 次,默认活 10 次)
        for _ in range(DEFAULT_TTL_TRIALS - 2):
            buffer.record_trial(
                db,
                tenant_id=1,
                scope=ReflectionScope.TASK_CLASS,
                scope_key=scope_key,
            )
        alive = buffer.active(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
        )
        assert len(alive) == 1, "还没到试次上限,不该过期"

        # 再走两次 → 过期
        for _ in range(2):
            buffer.record_trial(
                db,
                tenant_id=1,
                scope=ReflectionScope.TASK_CLASS,
                scope_key=scope_key,
            )
        expired = buffer.active(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
        )
        assert expired == [], "试次用完了,教训该过期"

    def test_快过期的教训能被报告出来(self, db, scope_key, cleanup):
        buffer = ReflectionBuffer()
        buffer.record_trial(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
        )
        buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
            task_class=scope_key,
            content="本次任务没能完成,因为参数名写错了;下次调用前先核对参数名和必填字段。",
            failure_kind=FailureKind.TOOL_ERROR,
            trial_seq=1,
        )
        for _ in range(DEFAULT_TTL_TRIALS - 2):
            buffer.record_trial(
                db,
                tenant_id=1,
                scope=ReflectionScope.TASK_CLASS,
                scope_key=scope_key,
            )
        stale = buffer.stale(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
            horizon=2,
        )
        assert len(stale) == 1

    def test_作用域之间互相读不到(self, db, scope_key, cleanup):
        buffer = ReflectionBuffer()
        buffer.capture(
            db,
            tenant_id=1,
            scope=ReflectionScope.TASK_CLASS,
            scope_key=scope_key,
            task_class=scope_key,
            content="本次任务没能完成,因为参数名写错了;下次调用前先核对参数名和必填字段。",
            failure_kind=FailureKind.TOOL_ERROR,
        )
        other = buffer.active(
            db,
            tenant_id=1,
            scope=ReflectionScope.USER,
            scope_key=scope_key,
        )
        assert other == []
