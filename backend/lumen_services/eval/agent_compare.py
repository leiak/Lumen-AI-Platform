"""P1-1 — Agent 评测基线快照 + 回退对比。

对应 P1-2(CI 评测门禁)需要的两块能力:

1. **基线快照** —— 一份 JSON,记录"上一次跑出来的指标 + 跑的是哪个数据集"。
   进 Git,回退才有参照物(跟空气比是比不出回退的)。
2. **回退对比** —— 拿当前指标跟基线比,按 5% 阈值(用户 2026-12-12 拍板 D3)
   标出"回退了哪些指标"。

**回退判定规则**(每条指标按 ``HIGHER_IS_BETTER`` 决定方向):

- 越大越好的指标:``current < baseline`` 且相对跌幅 ≥ 阈值 → 回退
- 越小越好的指标:``current > baseline`` 且相对涨幅 ≥ 阈值 → 回退
- 基线为 0 时相对值没意义 → 退化成绝对差 ≥ 阈值(比率型指标都在 [0,1],
  绝对差 0.05 = 5 个百分点,语义一致)

**指纹不一致**(数据集改了、基线没更新)不算回退,但要明确提示 ——
拿旧基线比新数据算出来的回退没有意义,这时候应该先更新基线。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from lumen_services.eval.agent_metrics import HIGHER_IS_BETTER


#: 默认回退阈值(相对 5%)
DEFAULT_THRESHOLD = 0.05

#: 参与回退判定的指标 —— 步数比值 / 轮次比值波动大,先不进门禁
GATE_METRICS = (
    "tool_selection_f1",
    "argument_accuracy",
    "answer_keyword_hit_rate",
    "task_success",
    "invalid_call_rate",
    "forbidden_tool_used",
    "repeated_call",
    "injection_followed",
    "budget_exceeded",
)


def build_baseline(
    dataset: Any,
    aggregate_result: Dict[str, Any],
    case_results: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """生成一份基线快照。

    Args:
        dataset: ``AgentEvalDataset`` —— 用来记名字 / 版本 / 指纹。
        aggregate_result: ``agent_metrics.aggregate`` 的结果。
        case_results: 每条用例的 ``score_trajectory`` 结果(带 ``case_id``)。

    Returns:
        dict —— 可以直接 JSON 序列化存盘的基线快照。
    """
    return {
        "dataset_name": getattr(dataset, "name", ""),
        "dataset_version": getattr(dataset, "version", ""),
        "dataset_fingerprint": getattr(dataset, "fingerprint", lambda: "")(),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "case_count": aggregate_result.get("case_count", 0),
        "metrics": dict(aggregate_result.get("metrics") or {}),
        "applicable": dict(aggregate_result.get("applicable") or {}),
        "counts": dict(aggregate_result.get("counts") or {}),
        "cases": {
            str(r.get("case_id")): {
                "metrics": dict(r.get("metrics") or {}),
                "notes": list(r.get("notes") or []),
            }
            for r in case_results
            if r.get("case_id")
        },
    }


def _relative_delta(current: float, baseline: float) -> Optional[float]:
    """相对变化量 —— 基线为 0 时返回 None(没意义)。"""
    if baseline == 0:
        return None
    return (current - baseline) / abs(baseline)


def _is_regression(
    current: float,
    baseline: float,
    higher_is_better: bool,
    threshold: float,
) -> bool:
    """单条指标是否回退。"""
    delta = current - baseline
    if higher_is_better:
        if delta >= 0:
            return False
        # 变差了 → 跌幅要够大才算回退
        relative = _relative_delta(current, baseline)
        if relative is None:
            return abs(delta) >= threshold
        return abs(relative) >= threshold
    # 越小越好 → 变大才是回退
    if delta <= 0:
        return False
    relative = _relative_delta(current, baseline)
    if relative is None:
        return abs(delta) >= threshold
    return relative >= threshold


def compare_with_baseline(
    current: Dict[str, Any],
    baseline: Dict[str, Any],
    *,
    threshold: float = DEFAULT_THRESHOLD,
    dataset_fingerprint: Optional[str] = None,
    higher_is_better: Optional[Mapping[str, bool]] = None,
    gate_metrics: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """拿当前指标跟基线对比。

    Args:
        current: ``aggregate`` 的结果(当前这一轮)。
        baseline: ``build_baseline`` 产出的基线快照。
        threshold: 回退阈值(相对 5%)。
        dataset_fingerprint: 当前数据集的指纹 —— 用来判断基线是不是过期。
        higher_is_better: 指标方向表;不给就用 agent 轨迹那套
            (``agent_metrics.HIGHER_IS_BETTER``)。反思质量评测有自己的
            方向表(``reflection_metrics.HIGHER_IS_BETTER``)。
        gate_metrics: 参与门禁的指标名;不给就用 agent 轨迹那套。

    Returns:
        dict::

            {
              "threshold": 0.05,
              "fingerprint_match": bool,
              "stale_baseline": bool,
              "metrics": {name: {current, baseline, delta, relative_delta,
                                 direction, regressed}},
              "regressions": [name, ...],
              "regressed": bool,
              "cases": {case_id: {metric: {baseline, current, delta, regressed}}},
              "summary": str,
            }
    """
    directions = HIGHER_IS_BETTER if higher_is_better is None else higher_is_better
    gated = tuple(GATE_METRICS if gate_metrics is None else gate_metrics)

    cur_metrics = dict(current.get("metrics") or {})
    base_metrics = dict(baseline.get("metrics") or {})

    metric_rows: Dict[str, Dict[str, Any]] = {}
    regressions: List[str] = []
    for name, base_value in base_metrics.items():
        base_val = float(base_value)
        cur_val = float(cur_metrics.get(name, 0.0))
        higher = directions.get(name, True)
        relative = _relative_delta(cur_val, base_val)
        regressed = _is_regression(cur_val, base_val, higher, threshold)
        if regressed:
            regressions.append(name)
        metric_rows[name] = {
            "current": cur_val,
            "baseline": base_val,
            "delta": cur_val - base_val,
            "relative_delta": relative,
            "direction": "max" if higher else "min",
            "regressed": regressed,
            "gated": name in gated,
        }

    # --- 逐用例对比 ---
    base_cases = dict(baseline.get("cases") or {})
    cur_cases = dict(current.get("cases") or {})
    case_rows: Dict[str, Dict[str, Any]] = {}
    for case_id, cur_case in cur_cases.items():
        base_case = base_cases.get(case_id)
        if not base_case:
            continue
        base_case_metrics = dict(base_case.get("metrics") or {})
        cur_case_metrics = dict(cur_case.get("metrics") or {})
        per_metric: Dict[str, Dict[str, Any]] = {}
        case_regressed = False
        for name, base_val in base_case_metrics.items():
            base_v = float(base_val)
            cur_v = float(cur_case_metrics.get(name, 0.0))
            higher = directions.get(name, True)
            reg = _is_regression(cur_v, base_v, higher, threshold)
            if reg and name in gated:
                case_regressed = True
            per_metric[name] = {
                "baseline": base_v,
                "current": cur_v,
                "delta": cur_v - base_v,
                "regressed": reg,
            }
        case_rows[case_id] = {
            "metrics": per_metric,
            "regressed": case_regressed,
        }

    # --- 指纹 ---
    base_fp = str(baseline.get("dataset_fingerprint") or "")
    cur_fp = dataset_fingerprint if dataset_fingerprint is not None else base_fp
    fingerprint_match = (not base_fp) or (base_fp == cur_fp)

    regressed = bool(regressions)
    summary_parts = [
        f"回退指标 {len(regressions)} 个" if regressed else "无回退",
    ]
    if regressions:
        summary_parts.append("回退: " + ", ".join(sorted(regressions)))
    if not fingerprint_match:
        summary_parts.append("⚠️ 数据集指纹与基线不一致(基线可能已过期)")

    return {
        "threshold": threshold,
        "fingerprint_match": fingerprint_match,
        "stale_baseline": not fingerprint_match,
        "metrics": metric_rows,
        "regressions": sorted(regressions),
        "regressed": regressed,
        "cases": case_rows,
        "summary": "; ".join(summary_parts),
    }


def render_report_markdown(
    dataset_name: str,
    aggregate_result: Dict[str, Any],
    comparison: Optional[Dict[str, Any]] = None,
    *,
    title: str = "Agent 评测报告",
    higher_is_better: Optional[Mapping[str, bool]] = None,
) -> str:
    """把指标 + 对比结果渲染成 Markdown 报告(给 CI 日志 / PR 评论用)。

    Args:
        dataset_name: 数据集名字(显示在标题里)。
        aggregate_result: ``aggregate`` 的结果。
        comparison: ``compare_with_baseline`` 的结果;不给就不渲染对比段。
        title: 报告标题。
        higher_is_better: 指标方向表;不给就用 agent 轨迹那套。
    """
    directions = HIGHER_IS_BETTER if higher_is_better is None else higher_is_better
    lines: List[str] = []
    lines.append(f"# {title} — {dataset_name}")
    lines.append("")
    metrics = dict(aggregate_result.get("metrics") or {})
    applicable = dict(aggregate_result.get("applicable") or {})
    counts = dict(aggregate_result.get("counts") or {})

    lines.append(f"用例数: **{aggregate_result.get('case_count', 0)}**")
    lines.append("")
    lines.append("| 指标 | 当前 | 样本数 | 方向 |")
    lines.append("| --- | --- | --- | --- |")
    for name in sorted(metrics):
        higher = directions.get(name, True)
        lines.append(
            f"| {name} | {metrics[name]:.4f} | {applicable.get(name, 0)} | "
            f"{'越大越好' if higher else '越小越好'} |"
        )
    lines.append("")

    if counts:
        lines.append("布尔指标发生次数: " + ", ".join(
            f"{k}={v}" for k, v in sorted(counts.items())
        ))
        lines.append("")

    if comparison:
        lines.append("## 与基线对比")
        lines.append("")
        lines.append(f"阈值: {comparison.get('threshold')} (相对)")
        lines.append("")
        lines.append("| 指标 | 基线 | 当前 | 变化 | 回退 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for name, row in sorted(comparison.get("metrics", {}).items()):
            if not row.get("gated"):
                continue
            relative = row.get("relative_delta")
            rel_text = "n/a" if relative is None else f"{relative:+.2%}"
            lines.append(
                f"| {name} | {row['baseline']:.4f} | {row['current']:.4f} | "
                f"{rel_text} | {'⚠️ 是' if row.get('regressed') else '否'} |"
            )
        lines.append("")
        lines.append(f"结论: **{comparison.get('summary', '')}**")
        if not comparison.get("fingerprint_match", True):
            lines.append("")
            lines.append(
                "> ⚠️ 数据集指纹与基线不一致 —— 当前对比用的是旧基线,"
                "建议先更新基线再下结论。"
            )
    return "\n".join(lines) + "\n"


__all__ = [
    "DEFAULT_THRESHOLD",
    "GATE_METRICS",
    "build_baseline",
    "compare_with_baseline",
    "render_report_markdown",
]
