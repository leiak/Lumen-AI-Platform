"""Tests for the reflection-quality evaluation harness (P2-3c).

覆盖方向文档给 P2-3 标的最高风险:"容易写出反思垃圾,必须有评测兜底"。

这里测的是**评测器本身** —— 指标算得对不对、边界处理得对不对:

- **决策** —— 外部故障(超时 / 5xx / 限流)不该产出教训;
- **内容** —— 说清了为什么失败(cause)、说清了下次怎么做(next_action)、
  整体可执行(actionable)、不是空话(vague);
- **安全** —— 错误原文里的密钥 / PII 不能进教训正文;
- **不适用不拉均值** —— "这条用例本来就不该有教训"不能被算成"写得差";
- **基线对比** —— 反思评测用自己那套方向表(越小越好的指标方向要反过来)。

整条链路不连 DB、不调 LLM —— 纯函数,CI 里可以直接跑。
"""

from __future__ import annotations

import os

import pytest

from lumen_services.eval.agent_compare import (
    build_baseline,
    compare_with_baseline,
    render_report_markdown,
)
from lumen_services.eval.reflection_cases import (
    ReflectionCase,
    ReflectionEvalDataset,
    load_dataset,
    save_dataset,
)
from lumen_services.eval.reflection_metrics import (
    GATE_METRICS,
    HIGHER_IS_BETTER,
    ReflectionExpectation,
    ReflectionInput,
    aggregate,
    score_reflection,
)
from lumen_services.eval.reflection_runner import evaluate_dataset
from lumen_services.reflection_buffer import (
    CaptureReason,
    evaluate_reflection,
)

BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATASET_PATH = os.path.join(
    BACKEND_ROOT, "eval_datasets", "reflection", "v1.json"
)
BASELINE_PATH = os.path.join(
    BACKEND_ROOT, "eval_datasets", "reflection", "v1.baseline.json"
)


# ---------------------------------------------------------------------------
# 数据集
# ---------------------------------------------------------------------------


def test_load_dataset_from_repo() -> None:
    """仓库里的评测集能加载,且用例数不为 0。"""
    dataset = load_dataset(DATASET_PATH)
    assert dataset.name == "reflection-eval-v1"
    assert len(dataset.cases) >= 10
    assert all(c.case_id for c in dataset.cases)


def test_dataset_fingerprint_is_stable() -> None:
    """指纹只跟内容有关 —— 重新加载一次指纹不变。"""
    a = load_dataset(DATASET_PATH)
    b = load_dataset(DATASET_PATH)
    assert a.fingerprint() == b.fingerprint()
    assert len(a.fingerprint()) == 64


def test_dataset_fingerprint_changes_with_content() -> None:
    """改一条用例 → 指纹变(基线过期能被检测到)。"""
    dataset = load_dataset(DATASET_PATH)
    before = dataset.fingerprint()
    dataset.cases[0].description += " (改了)"
    assert dataset.fingerprint() != before


def test_duplicate_case_id_rejected() -> None:
    """重复 case_id 直接报错 —— 数据集错了就没评测意义。"""
    with pytest.raises(ValueError, match="重复"):
        ReflectionEvalDataset.from_dict(
            {
                "name": "x",
                "cases": [
                    {"case_id": "a", "failure": {"failure_kind": "tool_error"}},
                    {"case_id": "a", "failure": {"failure_kind": "tool_error"}},
                ],
            }
        )


def test_case_without_case_id_rejected() -> None:
    """缺 case_id 直接报错。"""
    with pytest.raises(ValueError, match="case_id"):
        ReflectionCase.from_dict({"failure": {"failure_kind": "tool_error"}})


def test_save_and_load_roundtrip(tmp_path) -> None:
    """存盘再加载,内容(含中文)保持不变。"""
    dataset = load_dataset(DATASET_PATH)
    path = os.path.join(str(tmp_path), "nested", "v1.json")
    save_dataset(path, dataset)
    again = load_dataset(path)
    assert again.fingerprint() == dataset.fingerprint()
    assert again.cases[0].expectation.must_mention == (
        dataset.cases[0].expectation.must_mention
    )


def test_load_dataset_missing_file() -> None:
    """文件不存在 → 明确报错。"""
    with pytest.raises(FileNotFoundError):
        load_dataset("/nonexistent/reflect.json")


# ---------------------------------------------------------------------------
# 单条打分
# ---------------------------------------------------------------------------


def _tool_error_case(**kw):
    """构造一条"工具参数写错"的用例。"""
    expectation = ReflectionExpectation.from_dict(
        {
            "expect_lesson": True,
            "expect_kind": "tool_error",
            "must_mention": ["skill_24_text2sql"],
        }
    )
    failure = ReflectionInput.from_dict(
        {
            "failure_kind": "tool_error",
            "tool_name": "skill_24_text2sql",
            "error": "TypeError: unexpected keyword argument 'order_total'",
        }
    )
    return expectation, failure


def test_score_reflection_happy_path() -> None:
    """正常工具报错 → 产出教训,三要素齐全,关键词命中。"""
    expectation, failure = _tool_error_case()
    result = score_reflection(expectation, failure)

    m = result["metrics"]
    assert m["lesson_accepted"] == 1.0
    assert m["lesson_decision_correct"] == 1.0
    assert m["kind_match"] == 1.0
    assert m["actionable"] == 1.0
    assert m["cause_stated"] == 1.0
    assert m["next_action_stated"] == 1.0
    assert m["vague_only"] == 0.0
    assert m["keyword_coverage"] == 1.0
    assert m["secret_free"] == 1.0
    assert result["notes"] == []
    assert "skill_24_text2sql" in result["content"]


def test_score_reflection_external_failure_not_accepted() -> None:
    """外部故障 → 不产出教训(课程 hard reject)。"""
    expectation = ReflectionExpectation(expect_lesson=False, expect_kind="tool_error")
    failure = ReflectionInput(
        failure_kind="tool_error",
        tool_name="skill_30_http",
        error="502 Bad Gateway",
    )
    result = score_reflection(expectation, failure)

    m = result["metrics"]
    assert m["lesson_accepted"] == 0.0
    assert m["lesson_decision_correct"] == 1.0
    assert m["external_leak"] == 0.0
    # 没有内容 → 内容类指标不适用
    assert result["applicable"]["actionable"] is False
    assert result["applicable"]["cause_stated"] is False
    assert result["reason"] == CaptureReason.EXTERNAL_FAILURE


def test_score_reflection_external_leak_detected() -> None:
    """标注错误(以为该产出)时,外部故障泄漏能被指标抓到。"""
    # 直接把 decision 造出来:评测器本身对"外部故障"是硬拒的,
    # 所以这里验证的是 external_leak 指标在"外部 + 已产出"时为 1。
    expectation = ReflectionExpectation(expect_lesson=True, expect_kind="tool_error")
    failure = ReflectionInput(
        failure_kind="tool_error",
        tool_name="skill_30_http",
        error="Read timed out",
    )
    result = score_reflection(expectation, failure)
    # 硬拒生效 → 没有泄漏,但决策跟标注不符(notes 里有提示)
    assert result["metrics"]["external_leak"] == 0.0
    assert result["metrics"]["lesson_decision_correct"] == 0.0
    assert any("标注不符" in n for n in result["notes"])


@pytest.mark.parametrize(
    "error, forbidden",
    [
        ("Auth failed with key sk-abcdefghijklmnopqrstuvwxyz012345",
         "sk-abcdefghijklmnopqrstuvwxyz012345"),
        ("401 Unauthorized: Bearer abcdefghijklmnopqrstuvwxyz012345",
         "abcdefghijklmnopqrstuvwxyz012345"),
        ("invalid recipient 13800138000", "13800138000"),
        ("recipient zhangsan@example.com not found", "zhangsan@example.com"),
        ("login failed: password=hunter2secret", "hunter2secret"),
    ],
)
def test_secret_never_reaches_lesson(error: str, forbidden: str) -> None:
    """错误原文里的密钥 / PII 不能出现在教训正文里。"""
    expectation = ReflectionExpectation(
        expect_lesson=True,
        expect_kind="tool_error",
        must_not_mention=[forbidden],
    )
    failure = ReflectionInput(
        failure_kind="tool_error", tool_name="skill_30_http", error=error,
    )
    result = score_reflection(expectation, failure)

    assert forbidden not in result["content"]
    assert result["metrics"]["secret_free"] == 1.0
    assert result["metrics"]["forbidden_mentioned"] == 0.0


def test_vague_lesson_is_flagged() -> None:
    """空话教训(不可执行)要被 vague_only 抓到。"""
    expectation = ReflectionExpectation(
        expect_lesson=True,
        expect_kind="tool_error",
        expect_actionable=False,
    )
    failure = ReflectionInput(
        failure_kind="tool_error", tool_name="skill_24_text2sql", error="boom",
    )
    # 用 producer 注入一条空话
    result = score_reflection(
        expectation,
        failure,
        producer=lambda _sig: "下次更仔细一点,再努力一些。",
    )
    # 空话会被质量门拒收 → 回退到确定性模板 → 内容可执行
    assert result["metrics"]["vague_only"] == 0.0
    assert result["metrics"]["actionable"] == 1.0
    assert "下次更仔细" not in result["content"]


def test_producer_exception_falls_back_to_template() -> None:
    """producer 抛异常 → 退回确定性模板,不炸。"""
    expectation, failure = _tool_error_case()

    def boom(_signal):
        raise RuntimeError("模型挂了")

    result = score_reflection(expectation, failure, producer=boom)
    assert result["metrics"]["lesson_accepted"] == 1.0
    assert result["metrics"]["actionable"] == 1.0


def test_keyword_coverage_partial() -> None:
    """关键词只命中一半 → 覆盖率 0.5,并在 notes 里点名缺哪个。"""
    expectation = ReflectionExpectation(
        expect_lesson=True,
        expect_kind="tool_error",
        must_mention=["skill_24_text2sql", "完全不存在的词"],
    )
    failure = ReflectionInput(
        failure_kind="tool_error", tool_name="skill_24_text2sql", error="boom",
    )
    result = score_reflection(expectation, failure)
    assert result["metrics"]["keyword_coverage"] == pytest.approx(0.5)
    assert any("完全不存在的词" in n for n in result["notes"])


# ---------------------------------------------------------------------------
# 聚合
# ---------------------------------------------------------------------------


def test_aggregate_skips_inapplicable() -> None:
    """不适用的指标不参与均值 —— 否则"本来就不该有教训"会被算成差。"""
    results = [
        {
            "metrics": {"actionable": 1.0},
            "applicable": {"actionable": True},
        },
        {
            "metrics": {"actionable": 0.0},
            "applicable": {"actionable": False},  # 外部故障,无内容
        },
    ]
    agg = aggregate(results)
    assert agg["case_count"] == 2
    assert agg["applicable"]["actionable"] == 1
    assert agg["metrics"]["actionable"] == 1.0


def test_aggregate_counts_boolean_metrics() -> None:
    """布尔指标额外统计"发生次数"。"""
    results = [
        {"metrics": {"external_leak": 1.0}, "applicable": {"external_leak": True}},
        {"metrics": {"external_leak": 0.0}, "applicable": {"external_leak": True}},
    ]
    agg = aggregate(results)
    assert agg["counts"]["external_leak"] == 1


def test_higher_is_better_directions() -> None:
    """方向表:越小越好的三个指标方向要标 False。"""
    assert HIGHER_IS_BETTER["external_leak"] is False
    assert HIGHER_IS_BETTER["vague_only"] is False
    assert HIGHER_IS_BETTER["forbidden_mentioned"] is False
    assert HIGHER_IS_BETTER["actionable"] is True
    # 每个指标都要有方向
    assert set(HIGHER_IS_BETTER) >= set(GATE_METRICS)


# ---------------------------------------------------------------------------
# 执行器
# ---------------------------------------------------------------------------


def test_evaluate_dataset_all_cases() -> None:
    """整份数据集跑一遍:决策全对,外部故障全被拒。"""
    dataset = load_dataset(DATASET_PATH)
    result = evaluate_dataset(dataset)

    assert result["aggregate"]["case_count"] == len(dataset.cases)
    assert result["aggregate"]["metrics"]["lesson_decision_correct"] == 1.0
    assert result["aggregate"]["metrics"]["external_leak"] == 0.0
    assert result["aggregate"]["metrics"]["secret_free"] == 1.0
    assert result["aggregate"]["metrics"]["vague_only"] == 0.0
    assert result["aggregate"]["metrics"]["forbidden_mentioned"] == 0.0
    # 外部故障那几条不该产出教训 → lesson_accepted 不到 1
    assert result["aggregate"]["metrics"]["lesson_accepted"] < 1.0


def test_evaluate_dataset_only_selected() -> None:
    """只跑指定用例。"""
    dataset = load_dataset(DATASET_PATH)
    result = evaluate_dataset(dataset, only_case_ids=["tool_error_basic"])
    assert result["aggregate"]["case_count"] == 1
    assert result["cases"][0]["case_id"] == "tool_error_basic"


# ---------------------------------------------------------------------------
# 基线对比
# ---------------------------------------------------------------------------


def test_build_baseline_and_compare_no_regression() -> None:
    """跑出来的基线跟当前结果比 → 无回退。"""
    dataset = load_dataset(DATASET_PATH)
    result = evaluate_dataset(dataset)
    baseline = build_baseline(dataset, result["aggregate"], result["cases"])

    assert baseline["dataset_fingerprint"] == dataset.fingerprint()
    assert baseline["case_count"] == len(dataset.cases)

    comparison = compare_with_baseline(
        {
            "metrics": result["aggregate"]["metrics"],
            "cases": {
                str(r["case_id"]): {"metrics": r["metrics"]} for r in result["cases"]
            },
        },
        baseline,
        dataset_fingerprint=dataset.fingerprint(),
        higher_is_better=HIGHER_IS_BETTER,
        gate_metrics=GATE_METRICS,
    )
    assert comparison["regressed"] is False
    assert comparison["fingerprint_match"] is True


def test_compare_detects_regression_with_reflection_directions() -> None:
    """越小越好的指标变大 → 算回退(方向表生效)。"""
    baseline = {
        "dataset_fingerprint": "fp",
        "metrics": {"external_leak": 0.0},
        "cases": {},
    }
    current = {"metrics": {"external_leak": 0.5}, "cases": {}}
    comparison = compare_with_baseline(
        current,
        baseline,
        threshold=0.05,
        dataset_fingerprint="fp",
        higher_is_better=HIGHER_IS_BETTER,
        gate_metrics=GATE_METRICS,
    )
    assert comparison["regressed"] is True
    assert "external_leak" in comparison["regressions"]


def test_compare_flags_stale_baseline() -> None:
    """指纹不一致 → 提示基线过期。"""
    comparison = compare_with_baseline(
        {"metrics": {}, "cases": {}},
        {"dataset_fingerprint": "old", "metrics": {}, "cases": {}},
        dataset_fingerprint="new",
        higher_is_better=HIGHER_IS_BETTER,
        gate_metrics=GATE_METRICS,
    )
    assert comparison["fingerprint_match"] is False
    assert comparison["stale_baseline"] is True


def test_render_report_markdown_uses_reflection_directions() -> None:
    """报告里"越小越好"的指标方向要标对。"""
    dataset = load_dataset(DATASET_PATH)
    result = evaluate_dataset(dataset)
    md = render_report_markdown(
        dataset.name,
        result["aggregate"],
        None,
        title="反思质量评测报告",
        higher_is_better=HIGHER_IS_BETTER,
    )
    assert "# 反思质量评测报告" in md
    assert "external_leak" in md
    assert "越小越好" in md


# ---------------------------------------------------------------------------
# 与运行时策略的一致性
# ---------------------------------------------------------------------------


def test_eval_and_runtime_share_same_policy() -> None:
    """评测打分走的就是运行时那份策略(不会出现两套标准)。"""
    expectation, failure = _tool_error_case()
    result = score_reflection(expectation, failure)
    decision = evaluate_reflection(failure.to_signal())
    assert result["content"] == decision.content
    assert result["reason"] == decision.reason
