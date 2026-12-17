"""S0 上下文账本(``lumen_services/context_ledger.py``)的单元测试。

锁定的不变量:

1. **分段总和 = 实际注入内容长度** —— 账本不许凭空多算 / 少算
   (spec A.5 第一条验收)。
2. **降级计划永不触碰承重段** —— ``core_memory`` / ``guardrail`` /
   ``current_message`` / ``tools`` 不出现在计划里。
3. **降级顺序是交错的** —— 先摘要历史,再降召回 / KB,再丢历史尾巴
   (spec A.2)。
4. **预算没配就不判定** —— 不猜预算。
5. **观测不抛异常** —— 账本坏了不许把聊天带崩(H5)。

纯函数测试,不碰 DB。
"""
from __future__ import annotations

from lumen_services.context_ledger import (
    CONTEXT_SECTIONS,
    DEGRADE_SEQUENCE,
    SECTION_POLICIES,
    apply_ledger_to_span,
    approx_tokens,
    build_ledger,
    build_ledger_from_chars,
    observe_ledger,
    plan_degradation,
)


# ---------------------------------------------------------------------------
# 计量
# ---------------------------------------------------------------------------


def test_build_ledger_counts_chars_and_tokens_per_section():
    ledger = build_ledger({
        "history": "x" * 400,
        "kb": "y" * 80,
        "core_memory": "z" * 40,
    })

    assert ledger.section("history").chars == 400
    assert ledger.section("history").approx_tokens == 100
    assert ledger.section("kb").chars == 80
    assert ledger.total_chars == 520
    assert ledger.total_approx_tokens == 130


def test_build_ledger_preserves_declared_section_order():
    ledger = build_ledger({
        "current_message": "m",
        "history": "h",
        "core_memory": "c",
    })
    keys = [s.key for s in ledger.sections]
    # 按 CONTEXT_SECTIONS 的声明顺序,不是插入顺序
    assert keys == ["core_memory", "history", "current_message"]
    assert [k for k in keys if k in CONTEXT_SECTIONS] == [
        k for k in CONTEXT_SECTIONS if k in keys
    ]


def test_unknown_section_is_kept_not_dropped():
    """装配期冒出来的新段也要看得见 —— 账本不许悄悄吞内容。"""
    ledger = build_ledger({"history": "h", "brand_new_segment": "b"})
    assert ledger.section("brand_new_segment") is not None
    assert ledger.section("brand_new_segment").chars == 1


def test_build_ledger_from_chars_matches_text_ledger():
    """``section_map``(字符数)算出来的账本,跟拿文本算的**完全一致**。

    这是"装配期打标"和"事后拿文本量"两条路径的一致性保证。
    """
    segments = {
        "history": "x" * 400,
        "kb": "y" * 80,
        "current_message": "z" * 12,
    }
    from_text = build_ledger(segments)
    from_chars = build_ledger_from_chars({k: len(v) for k, v in segments.items()})

    assert from_chars.to_dict() == from_text.to_dict()


def test_tools_section_is_measured():
    """工具 schema 也会进 prompt —— 只算消息不算工具,预算会算低。"""
    tools = [{"name": "search", "description": "d" * 100}]
    ledger = build_ledger({"history": "h"}, tools=tools)
    assert ledger.section("tools") is not None
    assert ledger.section("tools").chars > 0


def test_approx_tokens_is_chars_over_four():
    assert approx_tokens("") == 0
    assert approx_tokens("abcd") == 1
    assert approx_tokens("a" * 400) == 100


# ---------------------------------------------------------------------------
# 预算判定
# ---------------------------------------------------------------------------


def test_over_budget_is_false_when_budget_not_configured():
    """预算没配 = 不判定 —— 不猜。"""
    ledger = build_ledger({"history": "x" * 100000})
    assert ledger.budget_tokens == 0
    assert ledger.over_budget is False


def test_over_budget_true_when_exceeded():
    ledger = build_ledger({"history": "x" * 4000}, budget_tokens=100)
    assert ledger.over_budget is True


def test_over_budget_false_when_within():
    ledger = build_ledger({"history": "x" * 40}, budget_tokens=100)
    assert ledger.over_budget is False


# ---------------------------------------------------------------------------
# 降级计划(只出计划,不执行)
# ---------------------------------------------------------------------------


PROTECTED = ("core_memory", "guardrail", "current_message", "tools")


def test_plan_is_empty_when_budget_not_configured():
    ledger = build_ledger({"history": "x" * 100000})
    plan = plan_degradation(ledger)
    assert plan.is_empty
    assert plan.overage_tokens == 0


def test_plan_is_empty_when_within_budget():
    ledger = build_ledger({"history": "x" * 40}, budget_tokens=1000)
    assert plan_degradation(ledger).is_empty


def test_plan_never_touches_protected_sections():
    """承重段永不动 —— 降级降它们等于改能力 / 改人设 / 开注入面。"""
    ledger = build_ledger(
        {
            "core_memory": "c" * 4000,
            "guardrail": "g" * 4000,
            "current_message": "m" * 4000,
            "tools": "t" * 4000,
            "history": "h" * 4000,
            "recalled_memory": "r" * 4000,
            "kb": "k" * 4000,
            "lessons": "l" * 4000,
        },
        budget_tokens=100,
    )
    plan = plan_degradation(ledger)
    assert plan.steps
    touched = {s.section for s in plan.steps}
    assert not (touched & set(PROTECTED))


def test_plan_follows_interleaved_spec_order():
    """spec A.2:先摘要历史,再降召回 / KB,之后才丢历史尾巴。"""
    ledger = build_ledger(
        {
            "history": "h" * 4000,
            "recalled_memory": "r" * 1000,
            "kb": "k" * 300,
        },
        budget_tokens=100,
    )
    plan = plan_degradation(ledger)
    pairs = [(s.section, s.action) for s in plan.steps]

    assert pairs[0] == ("history", "summarize")
    # 摘要历史之后,先动召回 / KB,历史丢尾巴排在它们后面
    hist_drop_idx = next(
        (i for i, p in enumerate(pairs) if p == ("history", "drop_tail")), None
    )
    recall_idx = next(
        (i for i, p in enumerate(pairs) if p[0] == "recalled_memory"), None
    )
    kb_idx = next((i for i, p in enumerate(pairs) if p[0] == "kb"), None)
    if hist_drop_idx is not None:
        assert recall_idx is None or recall_idx < hist_drop_idx
        assert kb_idx is None or kb_idx < hist_drop_idx


def test_plan_reclaims_at_most_the_overage():
    ledger = build_ledger({"history": "h" * 4000}, budget_tokens=100)
    plan = plan_degradation(ledger)
    reclaimed = sum(s.reclaim_tokens for s in plan.steps)
    assert reclaimed <= plan.overage_tokens


def test_plan_skips_empty_sections():
    """空的段不该出现在计划里 —— 降一个 0 token 的段是空动作。"""
    ledger = build_ledger(
        {"history": "h" * 4000, "kb": ""},
        budget_tokens=100,
    )
    plan = plan_degradation(ledger)
    assert all(s.section != "kb" for s in plan.steps)


def test_every_sequence_section_is_degradable():
    """全局序列里不该出现"永不可降级"的段 —— 否则计划会自相矛盾。"""
    for action in DEGRADE_SEQUENCE:
        policy = SECTION_POLICIES.get(action.section)
        assert policy is not None, f"序列里的段 {action.section} 没有策略"
        assert policy.degradable, f"序列里的段 {action.section} 不可降级"


# ---------------------------------------------------------------------------
# 观测(有副作用的那一半)
# ---------------------------------------------------------------------------


def test_observe_ledger_records_prometheus_and_patches_context():
    from lumen_core.llm_call_context import (
        LLMCallContext,
        get_call_context,
        reset_call_context,
        set_call_context,
    )
    from lumen_core.metrics import get_metric_value, reset_metrics_for_test

    reset_metrics_for_test()
    token = set_call_context(LLMCallContext(
        call_id="c" * 32,
        trace_id="t" * 32,
        parent_call_id=None,
        call_type="chat",
        call_index=0,
    ))
    try:
        ledger = build_ledger({"history": "h" * 400, "kb": "k" * 80})
        result = observe_ledger(ledger)
        assert result is not None

        ctx = get_call_context()
        assert ctx is not None
        assert ctx.context_ledger is not None
        assert ctx.context_ledger["total_approx_tokens"] == 120

        total = get_metric_value(
            "lumen_context_tokens_approx_sum", {"section": "total"}
        )
        assert total == 120
    finally:
        reset_call_context(token)
        reset_metrics_for_test()


def test_observe_ledger_counts_over_budget():
    from lumen_core.metrics import get_metric_value, reset_metrics_for_test

    reset_metrics_for_test()
    ledger = build_ledger({"history": "h" * 4000}, budget_tokens=100)
    observe_ledger(ledger, patch_context=False)

    assert get_metric_value("lumen_context_over_budget_total") == 1
    reset_metrics_for_test()


def test_observe_ledger_never_raises_on_broken_metrics(monkeypatch):
    """观测坏了不许把聊天带崩(H5:fail-to-degrade, never raise)。"""
    import lumen_core.metrics as metrics_mod

    class _Boom:
        def labels(self, *args, **kwargs):
            raise RuntimeError("metrics down")

    # observe_ledger 内部是 ``from lumen_core.metrics import ...`` ——
    # import 语句在函数体里,每次调用都重新读模块属性,所以这里 patch
    # 生效。
    monkeypatch.setattr(metrics_mod, "lumen_context_tokens_approx", _Boom())

    ledger = build_ledger({"history": "h" * 400})
    # 不抛异常就算过
    observe_ledger(ledger, patch_context=False)


def test_apply_ledger_to_span_sets_attributes():
    """OTel:账本的段级计量挂到 span 上(spec A.3)。"""

    class _Span:
        def __init__(self):
            self.attrs = {}

        def set_attribute(self, key, value):
            self.attrs[key] = value

    span = _Span()
    ledger = build_ledger({"history": "h" * 400, "kb": "k" * 80}, budget_tokens=10)
    apply_ledger_to_span(ledger, span)

    assert span.attrs["context.total_tokens_approx"] == 120
    assert span.attrs["context.over_budget"] is True
    assert span.attrs["context.section.history.tokens_approx"] == 100
    assert span.attrs["context.section.kb.tokens_approx"] == 20


def test_apply_ledger_to_span_never_raises():
    class _BadSpan:
        def set_attribute(self, key, value):
            raise RuntimeError("span closed")

    ledger = build_ledger({"history": "h" * 40})
    apply_ledger_to_span(ledger, _BadSpan())  # 不抛异常就算过


def test_apply_ledger_to_span_accepts_none():
    apply_ledger_to_span(build_ledger({"history": "h"}), None)  # 不抛
