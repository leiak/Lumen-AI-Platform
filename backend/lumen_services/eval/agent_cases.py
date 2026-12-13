"""P1-1 — Agent 评测数据集(文件形态,进版本库)。

为什么不用数据库表:RAG 评测(M37)那套 ``eval_datasets`` / ``eval_runs``
是 **KB 绑定** 的(``eval_datasets.kb_id`` NOT NULL),agent 级评测不绑知识库,
硬复用会把"agent 用不用检索"和"检索准不准"两件事搅在一起。agent 评测的
标注样本数量小(几十条)、需要 review、需要跟代码一起版本化 —— 放文件里
最省事,CI 也能直接读。

**文件形态的好处**:

- 标注样本进 Git → 改动可见、可 review、可回滚
- 不依赖 DB → CI 里 checkout 下来就能跑
- 基线快照(baseline.json)也进 Git → 回退是"跟上次比",不是"跟空气比"

数据集结构::

    {
      "name": "agent-eval-baseline-v1",
      "version": "2026-12-12",
      "description": "...",
      "cases": [
        {
          "case_id": "tool_choice_001",
          "task": "查询 2026 年 3 月订单总额",
          "category": "tool_choice",
          "description": "...",
          "expectation": { ...AgentExpectation... },
          "trajectory": { ...录制的轨迹... },
          "trajectory_source": "synthetic" | "live"
        }
      ]
    }

**轨迹的来源必须标清楚**:``synthetic`` 是手写/生成的样例(用来覆盖各种
指标路径),``live`` 是从真实运行(``agent_runs`` / ``agent_steps``)导出的。
两者混在一起不标,基线就失去了"真实行为基线"的意义。
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from lumen_services.eval.agent_metrics import AgentExpectation, Trajectory


#: 轨迹来源标记
SOURCE_SYNTHETIC = "synthetic"
SOURCE_LIVE = "live"


@dataclass
class AgentCase:
    """一条 agent 评测用例 = 任务 + 标注 + 一条录制轨迹。"""

    case_id: str
    task: str
    category: str = "general"
    description: str = ""
    expectation: AgentExpectation = field(default_factory=AgentExpectation)
    trajectory: Optional[Trajectory] = None
    trajectory_source: str = SOURCE_SYNTHETIC

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AgentCase":
        """从 JSON dict 构造。"""
        case_id = str(data.get("case_id") or "").strip()
        if not case_id:
            raise ValueError("评测用例缺少 case_id")
        trajectory = data.get("trajectory")
        return cls(
            case_id=case_id,
            task=str(data.get("task") or ""),
            category=str(data.get("category") or "general"),
            description=str(data.get("description") or ""),
            expectation=AgentExpectation.from_dict(data.get("expectation")),
            trajectory=Trajectory.from_dict(trajectory) if trajectory else None,
            trajectory_source=str(
                data.get("trajectory_source") or SOURCE_SYNTHETIC
            ),
        )

    def to_dict(self) -> Dict[str, Any]:
        """序列化成 JSON 友好的 dict。"""
        return {
            "case_id": self.case_id,
            "task": self.task,
            "category": self.category,
            "description": self.description,
            "expectation": self.expectation.to_dict(),
            "trajectory": self.trajectory.to_dict() if self.trajectory else None,
            "trajectory_source": self.trajectory_source,
        }


@dataclass
class AgentEvalDataset:
    """一批 agent 评测用例。

    Attributes:
        name / version / description: 数据集标识。
        tool_aliases: 语义别名 → 运行时工具名的映射(见
            ``agent_metrics.tool_name_matches``)。运行时工具名是
            ``skill_{id}_{type}``,id 每个租户都不一样,所以数据集里用
            ``text2sql`` 这种语义别名标注,靠这张表对上运行时名字。
        cases: 用例列表。
    """

    name: str
    version: str = ""
    description: str = ""
    tool_aliases: Dict[str, str] = field(default_factory=dict)
    cases: List[AgentCase] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AgentEvalDataset":
        """从 JSON dict 构造 —— 重复 case_id 直接报错(数据集错了就没意义了)。"""
        raw_cases = data.get("cases") or []
        if not isinstance(raw_cases, list):
            raise ValueError("数据集 cases 必须是数组")
        cases: List[AgentCase] = []
        seen: set = set()
        for raw in raw_cases:
            if not isinstance(raw, dict):
                continue
            case = AgentCase.from_dict(raw)
            if case.case_id in seen:
                raise ValueError(f"重复的 case_id: {case.case_id}")
            seen.add(case.case_id)
            cases.append(case)
        raw_aliases = data.get("tool_aliases") or {}
        if not isinstance(raw_aliases, dict):
            raise ValueError("tool_aliases 必须是对象")
        return cls(
            name=str(data.get("name") or "agent-eval"),
            version=str(data.get("version") or ""),
            description=str(data.get("description") or ""),
            tool_aliases={str(k): str(v) for k, v in raw_aliases.items()},
            cases=cases,
        )

    def to_dict(self) -> Dict[str, Any]:
        """序列化成 JSON 友好的 dict。"""
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "tool_aliases": dict(self.tool_aliases),
            "cases": [c.to_dict() for c in self.cases],
        }

    def fingerprint(self) -> str:
        """数据集指纹 —— sha256(规范化 JSON)。

        用来判断"基线快照是不是还跟当前数据集对得上"。数据集改了(加了用例 /
        改了标注 / 换了轨迹)而基线没更新 → 对比报告要提醒,否则门禁拿旧基线
        比新数据,结论没意义。
        """
        payload = json.dumps(
            self.to_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def cases_with_trajectory(self) -> List[AgentCase]:
        """只返回带轨迹的用例(没轨迹的用例离线评不了)。"""
        return [c for c in self.cases if c.trajectory is not None]


def load_dataset(path: str) -> AgentEvalDataset:
    """从 JSON 文件加载数据集。"""
    if not os.path.exists(path):
        raise FileNotFoundError(f"评测数据集不存在: {path}")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"评测数据集格式不对(应为对象): {path}")
    return AgentEvalDataset.from_dict(data)


def save_dataset(path: str, dataset: AgentEvalDataset) -> str:
    """把数据集写回 JSON 文件(原子写:先写临时文件再替换)。"""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dataset.to_dict(), f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return path


# ---------------------------------------------------------------------------
# 从 DB 运行导出轨迹
# ---------------------------------------------------------------------------


def _extract_answer(extra: Dict[str, Any], steps: Sequence[Dict[str, Any]]) -> str:
    """取出这次回合的最终答案。

    ``agent_runs.extra`` 里**不存**答案正文(P0-2 只写了 stop_reason /
    truncated / tool_rounds 这类元信息,正文留在会话消息里)。所以线上轨迹
    的答案要回退到"最后一个成功的 llm 步"的 ``content_preview`` ——
    那段就是模型最后一轮输出的正文(截断到 200 字)。
    """
    answer = str(extra.get("answer") or "").strip()
    if answer:
        return answer
    for step in reversed(list(steps)):
        if str(step.get("kind") or "") != "llm":
            continue
        if str(step.get("status") or "") != "success":
            continue
        output_data = step.get("output_data") or {}
        if not isinstance(output_data, dict):
            continue
        preview = str(output_data.get("content_preview") or "").strip()
        if preview:
            return preview
    return ""


def trajectory_from_run(
    run_row: Any,
    step_rows: Sequence[Any],
) -> Dict[str, Any]:
    """把 ``agent_runs`` 一行 + ``agent_steps`` 若干行拼成一条可离线打分的轨迹。

    轨迹字段跟 ``Trajectory`` 一一对应;步骤直接沿用 ``agent_steps`` 的
    列(``input_data`` / ``output_data`` 原样带过来)—— 所以线上跑出来的
    轨迹和手写的样例能用同一套指标函数打分。

    Args:
        run_row: ``AgentRunRecord`` 实例(或任何有同名字段的鸭子类型)。
        step_rows: ``AgentStepRecord`` 实例列表,按 ``seq`` 升序。

    Returns:
        dict —— 可以直接塞进数据集的 ``trajectory`` 字段。
    """
    extra = getattr(run_row, "extra", None) or {}
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except (TypeError, ValueError):
            extra = {}
    if not isinstance(extra, dict):
        extra = {}

    steps: List[Dict[str, Any]] = []
    for row in sorted(step_rows, key=lambda r: int(getattr(r, "seq", 0) or 0)):
        steps.append({
            "seq": int(getattr(row, "seq", 0) or 0),
            "kind": getattr(row, "kind", None),
            "name": getattr(row, "name", None),
            "status": getattr(row, "status", None),
            "tool_call_id": getattr(row, "tool_call_id", None),
            "input_data": getattr(row, "input_data", None),
            "output_data": getattr(row, "output_data", None),
            "duration_ms": getattr(row, "duration_ms", None),
            "error_message": getattr(row, "error_message", None),
        })

    return {
        "run_id": getattr(run_row, "run_id", None),
        "answer": _extract_answer(extra, steps),
        "stop_reason": extra.get("stop_reason"),
        "truncated": bool(extra.get("truncated", False)),
        "tool_rounds": extra.get("tool_rounds"),
        "steps": steps,
    }


__all__ = [
    "AgentCase",
    "AgentEvalDataset",
    "SOURCE_LIVE",
    "SOURCE_SYNTHETIC",
    "load_dataset",
    "save_dataset",
    "trajectory_from_run",
]
