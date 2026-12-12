"""P1-1 — Agent 评测执行器(离线打分一条数据集)。

跟 M37 的 ``eval/runner.py`` 的区别:

- M37 跑的是 **RAG 检索**:要连 KB、跑 embedding、调 LLM judge。
- 这里跑的是 **agent 轨迹**:把录好的轨迹按人工标注打分,纯计算,没有 IO。

因此这里的"执行"= 读数据集 → 逐条 ``score_trajectory`` → 聚合。轨迹从哪
来(P0-2 落库的 ``agent_runs`` / ``agent_steps``)由 ``agent_cases`` 负责导出。

带 LLM 的"活跑"模式(重新执行 agent 再打分)留给 P1-2 的 CI 门禁 ——
那一档需要 CI 里有模型,不能作为默认路径。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from lumen_services.eval.agent_cases import AgentEvalDataset
from lumen_services.eval.agent_metrics import aggregate, score_trajectory


def evaluate_dataset(
    dataset: AgentEvalDataset,
    *,
    only_case_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """给一整批用例打分。

    Args:
        dataset: 评测数据集。
        only_case_ids: 只跑这几条用例(``None`` = 全跑)。CI 上想先试一条
            用这个。

    Returns:
        dict::

            {
              "cases": [ {case_id, metrics, applicable, notes}, ... ],
              "aggregate": {case_count, metrics, applicable, counts},
              "skipped": [case_id, ...],   # 没有轨迹、评不了的用例
            }
    """
    wanted = set(only_case_ids) if only_case_ids else None
    case_results: List[Dict[str, Any]] = []
    skipped: List[str] = []

    for case in dataset.cases:
        if wanted is not None and case.case_id not in wanted:
            continue
        if case.trajectory is None:
            skipped.append(case.case_id)
            continue
        scored = score_trajectory(
            case.expectation, case.trajectory, dataset.tool_aliases,
        )
        scored["case_id"] = case.case_id
        scored["category"] = case.category
        case_results.append(scored)

    return {
        "cases": case_results,
        "aggregate": aggregate(case_results),
        "skipped": skipped,
    }


__all__ = ["evaluate_dataset"]
