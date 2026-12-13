"""P2-3c — 反思质量评测执行器(离线打分一条数据集)。

跟 ``agent_runner`` 平行,只是打分对象不同:

- ``agent_runner`` 跑的是"agent 做得对不对"(需要录好的轨迹);
- 这里跑的是"反思写得好不好" —— 输入是一次失败信号,输出由**纯函数**
  ``reflection_buffer.evaluate_reflection`` 现场算出来。

因此这里的"执行"= 读数据集 → 逐条 ``score_reflection`` → 聚合。整条链路
不连 DB、不调 LLM,所以能直接进 CI 当门禁。

可选:传一个 ``producer``(LLM 自反思器)就能把"模型生成正文"那条路也
离线评一遍 —— 但那需要模型,默认不启用。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from lumen_services.eval.reflection_cases import ReflectionEvalDataset
from lumen_services.eval.reflection_metrics import aggregate, score_reflection
from lumen_services.reflection_buffer import FailureSignal


def evaluate_dataset(
    dataset: ReflectionEvalDataset,
    *,
    only_case_ids: Optional[List[str]] = None,
    producer: Optional[Callable[[FailureSignal], Optional[str]]] = None,
) -> Dict[str, Any]:
    """给一整批反思用例打分。

    Args:
        dataset: 评测数据集。
        only_case_ids: 只跑这几条用例(``None`` = 全跑)。
        producer: 可选的正文生成器(默认走确定性模板)。

    Returns:
        dict::

            {
              "cases": [ {case_id, category, metrics, applicable, notes,
                          content, reason}, ... ],
              "aggregate": {case_count, metrics, applicable, counts},
              "skipped": [case_id, ...],
            }
    """
    wanted = set(only_case_ids) if only_case_ids else None
    case_results: List[Dict[str, Any]] = []
    skipped: List[str] = []

    for case in dataset.cases:
        if wanted is not None and case.case_id not in wanted:
            continue
        scored = score_reflection(
            case.expectation, case.failure, producer=producer,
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
