"""P1-3 — 工具接地验证器(CRITIC)。

高风险工具(text2sql / http 写操作)执行完之后,结果不是直接当真 ——
先过一个**只读**的 verifier:它读"用户要什么 + 工具调了什么 + 工具实际
返回了什么",输出一份结构化 critique::

    {"verdict": "pass"|"fail", "violations": [...], "suggested_fixes": [...]}

通过 → 放行;不通过 → 把 critique 带回给模型,让模型改参数重试。
同一个工具最多校验 4 轮(``max_rounds``),到上限就放行并标记
``cap_reached``,不再无限重试。

课程依据(phase 14):

- **Lesson 05 Self-Refine / CRITIC** —— 判定要有**外部接地**,不能是
  模型自己给自己打分(那是 Self-Refine 的橡皮图章陷阱)。本实现把工具
  的**真实返回**喂给 verifier,让它对着原始数据核对。
- **Lesson 05 hard rejects** —— 校验器 prompt 必须与生成 prompt 结构
  不同(防橡皮图章);反馈必须是结构化 JSON(不是自由散文);迭代必须
  有上限(默认 4);refine 必须带历史(本实现把历次 violations 一起
  回给模型)。
- **Lesson 38 验证闸门** —— 判定与执行分离:verifier 不带任何工具,
  只读,跑不了 shell / git / DB。

**刻意不做的事**:

- 不给 verifier 任何工具 —— 它要是能调工具,就又变成"执行者"了。
- 不做全局校验 —— 只对声明了 ``metadata["verifier_required"]`` 的
  工具生效(当前:http 写操作 + text2sql,D4 拍板)。
- 验证器不可用(LLM 挂了 / 解析失败)时**放行**而不是阻塞 —— 聊天主链路
  不能因为校验器故障全挂。这种情况记 ``skipped`` 并落进 step。

已知限制(2026-12-15 已解):verifier 复用 agent 的模型,温度没有单独压到 0
(课程建议给 critic 用更便宜 / 更冷的模型)。现在平台有"角色模型"了 ——
管理员在「模型配置」里给某一行勾上「用作校验器模型」
(``model_configs.is_verifier``),裁判就会用**那个**模型(温度 0)。
解析规则见 ``lumen_services.model_roles.resolve_role_model``;没勾就退回
agent 的模型(旧行为)。
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field

from lumen_core.llm_call_context import (
    LLMCallContext,
    get_call_context,
    reset_call_context,
    set_call_context,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 同一个工具最多校验几轮 —— 课程 hard reject:没有上限的 refine 会烧 token。
DEFAULT_MAX_ROUNDS = 4

#: 工具结果送进 verifier 前截断到多少字符(太长的结果既慢又容易淹没重点)。
DEFAULT_RESULT_LIMIT = 4000

#: violations / suggested_fixes 最多几条 —— 多了模型不会照做。
MAX_ITEMS = 10


# ---------------------------------------------------------------------------
# 输出 schema
# ---------------------------------------------------------------------------


class VerifierOutput(BaseModel):
    """verifier 的结构化输出。

    ``extra="forbid"``:模型夹带额外字段时直接拒(而不是被静默忽略,
    否则 audit 会漏字段)。列表长度有上限 —— 30 条 violation 等于没给
    模型任何方向。
    """

    model_config = ConfigDict(extra="forbid")

    verdict: Literal["pass", "fail"] = Field(
        description="pass=结果接地可信可直接用,fail=需要修正后重试",
    )
    violations: List[str] = Field(
        default_factory=list,
        max_length=MAX_ITEMS,
        description="具体违反了哪几条接地要求,每条一句话",
    )
    suggested_fixes: List[str] = Field(
        default_factory=list,
        max_length=MAX_ITEMS,
        description="怎么改:改哪个参数 / 换哪个工具 / 补什么上下文",
    )


# ---------------------------------------------------------------------------
# prompt(rubric)
# ---------------------------------------------------------------------------

VERIFIER_PROMPT = """\
你是一个**只读**的工具结果校验器。你的职责只有一个:核对"工具实际返回的
东西"能不能支撑 agent 接下来要说的话。你不能调用任何工具,也不能执行任何
操作 —— 你只看给定的四段信息并下判断。

【用户的原始请求】
{user_request}

【调用的工具】
{tool_name}

【工具入参】
{tool_args}

【工具实际返回】
{tool_result}

按下面 4 条逐条核对(这是 rubric,不是建议):

1. **接地**:返回里的数字、字段、状态码是否真的出现在上面【工具实际返回】
   里?有没有凭空冒出来的东西?
2. **相关**:返回的内容是否在回答【用户的原始请求】?答非所问算不通过。
3. **写操作是否生效**:如果这是写操作(POST/PUT/PATCH/DELETE),返回是否表明
   写入真的发生了(状态码 / 影响行数 / 响应体)?返回是错误、空响应、超时都
   算不通过。
4. **空结果**:返回为空、或返回的是一句报错,算不通过 —— agent 应该改参数
   或换工具重试,而不是把空结果当答案。

判断纪律:

- **只有在明确违反上面某一条时才判 fail**。返回"看起来普通"、格式奇怪、
  信息不全但没有矛盾 —— 判 pass。宁可放过,不要把正常流程卡死。
- 每条 violation 写一句话,指出**具体是哪一处**对不上(引用返回里的片段)。
- suggested_fixes 写**可执行的**修改(例:"把参数 date 改成 2026-03-01 重试"),
  不要写"再检查一下"这种废话。
{prior_hint}
只输出一个 JSON 对象,不要输出任何别的文字:

{{"verdict": "pass" | "fail", "violations": ["..."], "suggested_fixes": ["..."]}}
"""


def _build_prior_hint(prior_violations: Sequence[str]) -> str:
    """把上一轮已经指出过的问题带给 verifier。

    课程 hard reject:refine 必须带历史。没有这段,verifier 每轮都从零
    开始挑毛病,模型收到的 critique 前后不一致,改不对。
    """
    if not prior_violations:
        return ""
    lines = "\n".join(f"- {v}" for v in prior_violations[-MAX_ITEMS:])
    return (
        "\n【上一轮已经指出过的问题】\n"
        f"{lines}\n"
        "如果这些问题这次**已经不存在**,不要重复列;只列**新出现**的问题。"
        "如果问题跟上次完全一样,就说明 agent 没有改对 —— 在 suggested_fixes "
        "里明确写出该怎么改。\n"
    )


# ---------------------------------------------------------------------------
# 结论
# ---------------------------------------------------------------------------


@dataclass
class VerificationVerdict:
    """一次校验的结论。

    Attributes:
        passed: 结果是否放行。
        skipped: 校验器**没跑成**(模型不可用 / 解析失败)—— 这种情况下
            放行,不阻塞业务。
        reason: 一句话说明(给运维看)。
        violations: 违反了哪几条(给模型看)。
        suggested_fixes: 怎么改(给模型看)。
        attempt: 这是第几轮校验(从 1 开始)。
        max_rounds: 校验轮数上限。
    """

    passed: bool
    skipped: bool = False
    reason: str = ""
    violations: List[str] = field(default_factory=list)
    suggested_fixes: List[str] = field(default_factory=list)
    attempt: int = 1
    max_rounds: int = DEFAULT_MAX_ROUNDS

    def to_dict(self) -> Dict[str, Any]:
        """转成可 JSON 序列化的 dict(落进 agent_steps)。"""
        if self.skipped:
            verdict = "skip"
        elif self.passed:
            verdict = "pass"
        else:
            verdict = "fail"
        return {
            "verdict": verdict,
            "passed": self.passed,
            "skipped": self.skipped,
            "reason": self.reason,
            "violations": list(self.violations),
            "suggested_fixes": list(self.suggested_fixes),
            "attempt": self.attempt,
            "max_rounds": self.max_rounds,
        }


def needs_verification(tool: Any) -> bool:
    """这个工具的结果要不要过校验器?

    判定权在工具自己 —— executor 在 ``metadata`` 里声明
    ``verifier_required``。当前只有两类声明了(D4 拍板):http 写操作和
    text2sql。读操作不校验 —— 没有破坏面,误报只会白白拖慢。
    """
    meta = getattr(tool, "metadata", None)
    if isinstance(meta, dict):
        return bool(meta.get("verifier_required"))
    return False


def should_accept(
    verdict: VerificationVerdict,
    attempt: int,
    max_rounds: int,
) -> bool:
    """停止策略 —— 课程要求是**合取**,不能只看一个条件。

    对应 Lesson 05 的 ``verifier passes OR (self-eval says fine AND
    iterations >= 2) OR iterations >= max_iterations``:

    - 本实现用的是**外部接地**的 verifier(不是 self-eval),所以
      "self-eval says fine" 那条不适用;
    - 但"只看一个条件"仍然不行 —— 所以规则是:

      1. verifier 通过 → 放行;
      2. verifier 不可用(``skipped``)→ 放行(校验器故障不该拖垮聊天);
      3. 否则只有**轮数用满**才放行 —— 单次 fail 不放行,要让模型改。

    Args:
        verdict: 本轮校验结论。
        attempt: 本轮是第几轮(从 1 开始)。
        max_rounds: 轮数上限。

    Returns:
        True = 放行(不再要求模型重试)。
    """
    if verdict.passed or verdict.skipped:
        return True
    return attempt >= max_rounds


def compose_verification_feedback(
    result: str,
    verdict: VerificationVerdict,
    prior_violations: Sequence[str] = (),
) -> str:
    """把 critique 拼到工具结果后面,回给模型。

    拼接的文本要满足两条:

    1. **原始结果不能丢** —— 模型要看到工具到底返回了什么,才能改对。
    2. **历史不能丢** —— 课程 hard reject:refine 必须带历史,"不要重复
       上一轮已经指出的失败模式"要写进给模型的文本里。
    """
    parts = [result]
    parts.append(
        f"\n[verification_failed] 工具结果没通过接地校验"
        f"(第 {verdict.attempt}/{verdict.max_rounds} 轮):"
    )
    for item in verdict.violations:
        parts.append(f"- 违反:{item}")
    for item in verdict.suggested_fixes:
        parts.append(f"- 建议:{item}")
    if prior_violations:
        parts.append(
            "注意:不要重复下面这些上一轮已经指出过的问题 —— "
            "如果还是同一个问题,说明参数没改对:"
        )
        for item in list(prior_violations)[-MAX_ITEMS:]:
            parts.append(f"  - {item}")
    parts.append(
        "请根据上面的问题修正工具参数后重新调用(这次只调这一个工具)。"
    )
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 校验器
# ---------------------------------------------------------------------------


class ToolVerifier:
    """工具结果校验器(CRITIC 的 verify 一步)。

    Usage:
        verifier = ToolVerifier(model=chat_model)
        verdict = verifier.verify(
            tool_name="skill_1_text2sql",
            tool_args={"question": "..."},
            tool_result="...",
            user_request="...",
        )
        if not verdict.passed:
            result = compose_verification_feedback(result, verdict)
    """

    def __init__(
        self,
        model: Any,
        *,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        result_limit: int = DEFAULT_RESULT_LIMIT,
    ) -> None:
        """
        Args:
            model: 任何有 ``.invoke(messages)`` 的模型对象(LangChain
                ChatModel)。**不要**给它 bind 工具 —— verifier 必须只读。
            max_rounds: 同一个工具最多校验几轮。
            result_limit: 工具结果送进 prompt 前截断到多少字符。
        """
        self.model = model
        self.max_rounds = max(1, int(max_rounds))
        self.result_limit = max(200, int(result_limit))

    # -- 内部 ---------------------------------------------------------------

    def _build_prompt(
        self,
        *,
        tool_name: str,
        tool_args: Any,
        tool_result: str,
        user_request: str,
        prior_violations: Sequence[str],
    ) -> str:
        """拼 rubric prompt。

        工具结果截断 —— 既省 token,也避免超长结果把 rubric 挤出去。
        """
        return VERIFIER_PROMPT.format(
            user_request=(user_request or "(未提供)").strip()[:2000],
            tool_name=tool_name,
            tool_args=str(tool_args)[:2000],
            tool_result=str(tool_result)[: self.result_limit],
            prior_hint=_build_prior_hint(prior_violations),
        )

    def _call_model(self, prompt: str, tool_name: str) -> str:
        """调模型拿原始文本输出(带 trace / llm_call_logs)。"""
        ctx = self._build_context(tool_name)
        token = set_call_context(ctx)
        try:
            response = self.model.invoke(
                [{"role": "user", "content": prompt}]
            )
            return str(getattr(response, "content", response) or "")
        finally:
            reset_call_context(token)

    def _build_context(self, tool_name: str) -> LLMCallContext:
        """构造 LLMCallContext(call_type="agent_verifier")。

        继承外层 trace_id —— 同一回合里的校验调用跟主链路在同一条 trace
        上,dashboard 能直接看到"这次回答被校验拦过几次"。
        """
        parent = get_call_context()
        return LLMCallContext(
            call_id=str(uuid.uuid4()),
            trace_id=parent.trace_id if parent else str(uuid.uuid4()),
            parent_call_id=parent.call_id if parent else None,
            call_type="agent_verifier",
            call_index=0,
            conversation_id=parent.conversation_id if parent else None,
            agent_id=parent.agent_id if parent else None,
            tenant_id=parent.tenant_id if parent else None,
            user_id=parent.user_id if parent else None,
            extra={"verifier_tool": tool_name},
        )

    # -- 对外 ---------------------------------------------------------------

    def verify(
        self,
        *,
        tool_name: str,
        tool_args: Any = None,
        tool_result: str = "",
        user_request: str = "",
        prior_violations: Sequence[str] = (),
        attempt: int = 1,
    ) -> VerificationVerdict:
        """校验一次工具结果。

        **绝不 raise** —— 校验器出问题(模型挂了 / 输出解析不了)时返回
        ``skipped`` 的结论并放行。聊天主链路不能因为校验器故障全挂。

        Args:
            tool_name: 工具名。
            tool_args: 工具入参(给 verifier 看参数对不对)。
            tool_result: 工具实际返回(给 verifier 当唯一事实来源)。
            user_request: 用户的原始请求。
            prior_violations: 之前几轮已经指出过的问题。
            attempt: 本轮是第几轮校验(从 1 开始)。

        Returns:
            ``VerificationVerdict``。
        """
        from opentelemetry import trace as _otel_trace

        tracer = _otel_trace.get_tracer("lumen.manual")
        # 用 start_as_current_span 而不是 @traced_span —— 后者的 sync 分支
        # 不会把 span 设成 current,里面的 get_current_span() 拿到的不是
        # 这个 span。(注:未装 SDK 时拿到的是 ProxyTracer,它只有
        # start_span / start_as_current_span,没有 start_as_span。)
        with tracer.start_as_current_span("agent.verifier") as span:
            try:
                span.set_attribute("agent.verifier.tool", tool_name)
                span.set_attribute("agent.verifier.attempt", attempt)
                verdict = self._verify_inner(
                    tool_name=tool_name,
                    tool_args=tool_args,
                    tool_result=tool_result,
                    user_request=user_request,
                    prior_violations=prior_violations,
                    attempt=attempt,
                )
                span.set_attribute(
                    "agent.verifier.verdict",
                    "skip"
                    if verdict.skipped
                    else ("pass" if verdict.passed else "fail"),
                )
                span.set_attribute(
                    "agent.verifier.violations", len(verdict.violations)
                )
                return verdict
            except Exception as exc:  # noqa: BLE001
                span.record_exception(exc)
                raise

    def _verify_inner(
        self,
        *,
        tool_name: str,
        tool_args: Any,
        tool_result: str,
        user_request: str,
        prior_violations: Sequence[str],
        attempt: int,
    ) -> VerificationVerdict:
        """真正的校验逻辑(``verify`` 的 span 包装里调)。"""
        prompt = self._build_prompt(
            tool_name=tool_name,
            tool_args=tool_args,
            tool_result=tool_result,
            user_request=user_request,
            prior_violations=prior_violations,
        )
        raw = ""
        try:
            raw = self._call_model(prompt, tool_name)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "verifier 模型调用失败 tool=%s: %s", tool_name, exc
            )
            return VerificationVerdict(
                passed=True,
                skipped=True,
                reason=f"verifier unavailable: {type(exc).__name__}",
                attempt=attempt,
                max_rounds=self.max_rounds,
            )

        return self._parse(raw, tool_name=tool_name, attempt=attempt)

    def _parse(
        self, raw: str, *, tool_name: str, attempt: int
    ) -> VerificationVerdict:
        """解析模型输出 —— 解析不了就跳过(放行)。"""
        from lumen_services.eval.judge import parse_judge_response

        try:
            out = parse_judge_response(raw, VerifierOutput)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "verifier 输出解析失败 tool=%s: %s raw=%r",
                tool_name,
                exc,
                raw[:200],
            )
            return VerificationVerdict(
                passed=True,
                skipped=True,
                reason=f"verifier parse failed: {exc}",
                attempt=attempt,
                max_rounds=self.max_rounds,
            )

        passed = out.verdict == "pass"
        return VerificationVerdict(
            passed=passed,
            skipped=False,
            reason="verifier pass" if passed else "verifier fail",
            violations=list(out.violations),
            suggested_fixes=list(out.suggested_fixes),
            attempt=attempt,
            max_rounds=self.max_rounds,
        )

__all__ = [
    "DEFAULT_MAX_ROUNDS",
    "DEFAULT_RESULT_LIMIT",
    "VERIFIER_PROMPT",
    "ToolVerifier",
    "VerificationVerdict",
    "VerifierOutput",
    "compose_verification_feedback",
    "needs_verification",
    "should_accept",
]
