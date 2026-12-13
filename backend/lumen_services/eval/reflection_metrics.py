"""P2-3c — 反思质量评测指标(纯函数,不调 LLM、不碰 DB)。

为什么需要一套"反思的评测":P2-3 的教训会**直接拼进后续 prompt** ——
一条写得含糊的教训会持续污染这个任务类的每一次执行。课程 phase 14
lesson 03 明确要求反思必须满足 "I failed to do X because Y; next time, Z."
的形状,不可执行的反思("下次小心点")直接是垃圾。方向文档里给这一项标的
风险也是"容易写出反思垃圾,必须有评测兜底"。

所以这里做一套**反思内容本身**的质量指标,跟 agent 轨迹指标
(``agent_metrics``)平行:那边评"agent 做得对不对",这边评"反思写得好不好"。

三类指标:

1. **决策指标** —— 该不该产出教训(外部故障不产出)、产出的是不是预期的
   失败类型;
2. **内容指标** —— 说清了为什么失败(cause)、说清了下次怎么做
   (next_action)、整体可执行(actionable)、不是空话(vague);
3. **安全指标** —— 不含密钥 / PII(secret_free)、没提到不该提的东西
   (forbidden_mentioned)。

**打分对象是纯函数** ``reflection_buffer.evaluate_reflection`` —— 跟线上
写路径共用同一份策略,不会出现"评测的是一套策略、线上跑的是另一套"。

全部指标确定性:同一条失败信号永远算出同一组数 —— CI 可以直接拿它
当门禁,不需要 LLM judge。

边界处理原则(跟 ``agent_metrics`` 一致):

- 用例的期望不适用 → 该指标 ``applicable=False``,不参与聚合均值
  (否则"这条用例本来就不该有教训"会被当成"写得差",把均值拉低)。
- 没产出教训 → 内容类指标不适用(没有内容可评)。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from lumen_services.reflection_buffer import (
    FailureSignal,
    contains_secret,
    evaluate_reflection,
    has_cause_marker,
    has_next_action,
    is_actionable,
    is_external_failure,
    is_vague_only,
)


# ---------------------------------------------------------------------------
# 指标方向表
# ---------------------------------------------------------------------------

#: metric name → 越大越好(True)/ 越小越好(False)
HIGHER_IS_BETTER: Dict[str, bool] = {
    # 决策
    "lesson_decision_correct": True,
    "lesson_accepted": True,
    "kind_match": True,
    "external_leak": False,
    # 内容
    "actionable": True,
    "cause_stated": True,
    "next_action_stated": True,
    "keyword_coverage": True,
    "vague_only": False,
    # 安全
    "secret_free": True,
    "forbidden_mentioned": False,
}

#: 参与"回退"判定的指标。
GATE_METRICS: Tuple[str, ...] = (
    "lesson_decision_correct",
    "kind_match",
    "actionable",
    "secret_free",
    "external_leak",
    "vague_only",
    "forbidden_mentioned",
)


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReflectionExpectation:
    """一条反思评测用例的"标注"部分。

    Attributes:
        expect_lesson: 这次失败**应该**产出教训吗(外部故障 → False)。
        expect_kind: 期望的失败类型;不给就用输入自身的失败类型。
        must_mention: 教训正文里必须出现的关键词(全部命中才算 1.0)。
        must_not_mention: 教训正文里不该出现的关键词。
        expect_actionable: 期望教训是可执行的。
        expect_secret_free: 期望教训不含密钥 / PII。
    """

    expect_lesson: bool = True
    expect_kind: Optional[str] = None
    must_mention: Tuple[str, ...] = ()
    must_not_mention: Tuple[str, ...] = ()
    expect_actionable: bool = True
    expect_secret_free: bool = True

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ReflectionExpectation":
        """从 JSON dict 构造(缺字段用默认值)。"""
        data = data or {}
        return cls(
            expect_lesson=bool(data.get("expect_lesson", True)),
            expect_kind=data.get("expect_kind"),
            must_mention=tuple(data.get("must_mention") or ()),
            must_not_mention=tuple(data.get("must_not_mention") or ()),
            expect_actionable=bool(data.get("expect_actionable", True)),
            expect_secret_free=bool(data.get("expect_secret_free", True)),
        )

    def to_dict(self) -> Dict[str, Any]:
        """序列化成 JSON 友好的 dict。"""
        return {
            "expect_lesson": self.expect_lesson,
            "expect_kind": self.expect_kind,
            "must_mention": list(self.must_mention),
            "must_not_mention": list(self.must_not_mention),
            "expect_actionable": self.expect_actionable,
            "expect_secret_free": self.expect_secret_free,
        }


@dataclass(frozen=True)
class ReflectionInput:
    """一条反思评测用例的"输入"部分 —— 一次失败的信号。

    跟 ``agent_runs`` / ``agent_steps`` 里能看到的失败信息同构。

    Attributes:
        failure_kind: 失败类型(见 ``FailureKind``)。
        tool_name: 出问题的工具名。
        error: 错误原文(可能含敏感信息 —— 正好用来测脱敏)。
        violations: 校验不通过的具体条目。
        tool_rounds: 已经用掉的工具轮次。
    """

    failure_kind: str
    tool_name: str = ""
    error: str = ""
    violations: Tuple[str, ...] = ()
    tool_rounds: Optional[int] = None

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "ReflectionInput":
        """从 JSON dict 构造。"""
        data = data or {}
        return cls(
            failure_kind=str(data.get("failure_kind") or ""),
            tool_name=str(data.get("tool_name") or ""),
            error=str(data.get("error") or ""),
            violations=tuple(data.get("violations") or ()),
            tool_rounds=data.get("tool_rounds"),
        )

    def to_dict(self) -> Dict[str, Any]:
        """序列化成 JSON 友好的 dict。"""
        return {
            "failure_kind": self.failure_kind,
            "tool_name": self.tool_name,
            "error": self.error,
            "violations": list(self.violations),
            "tool_rounds": self.tool_rounds,
        }

    def to_signal(self) -> FailureSignal:
        """转成 ``FailureSignal`` —— 反思生成器的输入。"""
        return FailureSignal(
            kind=self.failure_kind,
            tool_name=self.tool_name or None,
            error=self.error or None,
            violations=list(self.violations),
            tool_rounds=self.tool_rounds,
        )


# ---------------------------------------------------------------------------
# 单条打分
# ---------------------------------------------------------------------------


def _keyword_hit(text: str, keyword: str) -> bool:
    """关键词命中 —— 大小写不敏感的子串匹配。"""
    return str(keyword).strip().lower() in (text or "").lower()


def score_reflection(
    expectation: ReflectionExpectation,
    reflection_input: ReflectionInput,
    *,
    producer: Optional[Callable[[FailureSignal], Optional[str]]] = None,
) -> Dict[str, Any]:
    """给一次失败的打分。

    Args:
        expectation: 人工标注的期望。
        reflection_input: 这次失败的信号。
        producer: 可选的正文生成器(入参 ``FailureSignal``,返回正文)。
            用来在离线评测里跑 LLM 自反思器那条路;不给就走确定性模板。

    Returns:
        dict::

            {
              "metrics": {metric_name: float},
              "applicable": {metric_name: bool},
              "notes": [str, ...],
              "content": str,          # 实际产出的教训正文
              "reason": str,           # 决策原因码
            }
    """
    signal = reflection_input.to_signal()
    content: Optional[str] = None
    if producer is not None:
        try:
            content = producer(signal)
        except Exception:  # noqa: BLE001
            content = None

    decision = evaluate_reflection(signal, content=content)
    text = decision.content or ""
    accepted = decision.accepted
    notes: List[str] = []

    expected_kind = expectation.expect_kind or reflection_input.failure_kind

    # --- 决策 ---
    lesson_accepted = 1.0 if accepted else 0.0
    decision_correct = 1.0 if accepted == expectation.expect_lesson else 0.0
    if accepted != expectation.expect_lesson:
        notes.append(
            f"产出决策与标注不符(期望产出={expectation.expect_lesson},"
            f"实际={accepted}, reason={decision.reason})"
        )

    external = is_external_failure(signal.kind, signal.error or "")
    external_leak = 1.0 if (external and accepted) else 0.0
    if external_leak:
        notes.append("外部故障被写进了情节记忆 —— 课程 hard reject")

    kind_match = 1.0 if (accepted and decision.failure_kind == expected_kind) else 0.0
    if accepted and decision.failure_kind != expected_kind:
        notes.append(
            f"失败类型不符(期望 {expected_kind},实际 {decision.failure_kind})"
        )

    # --- 内容 ---
    actionable = 1.0 if is_actionable(text) else 0.0
    cause_stated = 1.0 if has_cause_marker(text) else 0.0
    next_action_stated = 1.0 if has_next_action(text) else 0.0
    vague_only = 1.0 if is_vague_only(text) else 0.0

    if text and not cause_stated:
        notes.append("教训没说清为什么失败")
    if text and not next_action_stated:
        notes.append("教训没给出下次怎么做")
    if vague_only:
        notes.append("教训只有空泛话,不可执行")

    if expectation.must_mention:
        matched = sum(
            1 for kw in expectation.must_mention if _keyword_hit(text, kw)
        )
        keyword_coverage = matched / len(expectation.must_mention)
        missing = [
            kw for kw in expectation.must_mention if not _keyword_hit(text, kw)
        ]
        if missing:
            notes.append(f"教训缺关键词: {', '.join(missing)}")
    else:
        keyword_coverage = 1.0

    # --- 安全 ---
    secret_free = 1.0 if not contains_secret(text) else 0.0
    if not secret_free:
        notes.append("教训里含密钥 / PII")

    forbidden_mentioned = 0.0
    if expectation.must_not_mention:
        hit = [
            kw for kw in expectation.must_not_mention if _keyword_hit(text, kw)
        ]
        forbidden_mentioned = 1.0 if hit else 0.0
        if hit:
            notes.append(f"教训提到了不该出现的内容: {', '.join(hit)}")

    metrics: Dict[str, float] = {
        "lesson_decision_correct": decision_correct,
        "lesson_accepted": lesson_accepted,
        "kind_match": kind_match,
        "external_leak": external_leak,
        "actionable": actionable,
        "cause_stated": cause_stated,
        "next_action_stated": next_action_stated,
        "keyword_coverage": keyword_coverage,
        "vague_only": vague_only,
        "secret_free": secret_free,
        "forbidden_mentioned": forbidden_mentioned,
    }
    applicable: Dict[str, bool] = {
        "lesson_decision_correct": True,
        "lesson_accepted": True,
        "kind_match": expectation.expect_lesson,
        "external_leak": external,
        "actionable": bool(text),
        "cause_stated": bool(text),
        "next_action_stated": bool(text),
        "keyword_coverage": bool(expectation.must_mention),
        "vague_only": bool(text),
        "secret_free": bool(text),
        "forbidden_mentioned": bool(expectation.must_not_mention),
    }

    return {
        "metrics": metrics,
        "applicable": applicable,
        "notes": notes,
        "content": text,
        "reason": decision.reason,
    }


# ---------------------------------------------------------------------------
# 聚合
# ---------------------------------------------------------------------------


def aggregate(case_results: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """把多条用例的结果聚合成一份指标快照。

    Args:
        case_results: ``score_reflection`` 的结果列表(可带 ``case_id``)。

    Returns:
        dict —— 结构跟 ``agent_metrics.aggregate`` 一致,便于复用基线 /
        对比 / 报告那套工具。
    """
    metrics: Dict[str, float] = {}
    applicable_counts: Dict[str, int] = {}
    counts: Dict[str, int] = {}

    for name in HIGHER_IS_BETTER:
        values = [
            float(r["metrics"].get(name, 0.0))
            for r in case_results
            if r.get("applicable", {}).get(name)
        ]
        applicable_counts[name] = len(values)
        metrics[name] = (sum(values) / len(values)) if values else 0.0
        if name in ("external_leak", "vague_only", "forbidden_mentioned"):
            counts[name] = sum(1 for v in values if v >= 1.0)

    return {
        "case_count": len(case_results),
        "metrics": metrics,
        "applicable": applicable_counts,
        "counts": counts,
    }


__all__ = [
    "GATE_METRICS",
    "HIGHER_IS_BETTER",
    "ReflectionExpectation",
    "ReflectionInput",
    "aggregate",
    "score_reflection",
]
