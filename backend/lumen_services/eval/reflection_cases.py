"""P2-3c — 反思质量评测数据集(文件形态,进版本库)。

跟 P1-1 的 agent 轨迹评测集平行,只是**评的对象**不同:

- ``eval_datasets/agent/`` —— 评"agent 做得对不对"(工具选对没、参数对没);
- ``eval_datasets/reflection/`` —— 评"反思写得好不好"(该不该产出、说清了
  没有、有没有夹带密钥)。

为什么放文件里而不是数据库表:

- 标注样本进 Git → 改动可见、可 review、可回滚;
- 不依赖 DB → CI 里 checkout 下来就能跑(跟 agent-eval job 一样);
- 基线快照也进 Git → 回退是"跟上次比",不是"跟空气比"。

数据集结构::

    {
      "name": "reflection-eval-v1",
      "version": "2026-12-13",
      "description": "...",
      "cases": [
        {
          "case_id": "tool_error_basic",
          "category": "tool_error",
          "description": "工具报参数错 —— 应该产出可执行的教训",
          "failure": {
            "failure_kind": "tool_error",
            "tool_name": "skill_24_text2sql",
            "error": "TypeError: unexpected keyword argument 'order_total'"
          },
          "expectation": {
            "expect_lesson": true,
            "expect_kind": "tool_error",
            "must_mention": ["skill_24_text2sql"],
            "must_not_mention": ["更仔细"]
          }
        }
      ]
    }
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List

from lumen_services.eval.reflection_metrics import (
    ReflectionExpectation,
    ReflectionInput,
)


@dataclass
class ReflectionCase:
    """一条反思评测用例 = 一次失败 + 人工标注。"""

    case_id: str
    failure: ReflectionInput
    expectation: ReflectionExpectation = field(default_factory=ReflectionExpectation)
    category: str = "general"
    description: str = ""

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ReflectionCase":
        """从 JSON dict 构造。"""
        case_id = str(data.get("case_id") or "").strip()
        if not case_id:
            raise ValueError("评测用例缺少 case_id")
        return cls(
            case_id=case_id,
            failure=ReflectionInput.from_dict(data.get("failure")),
            expectation=ReflectionExpectation.from_dict(data.get("expectation")),
            category=str(data.get("category") or "general"),
            description=str(data.get("description") or ""),
        )

    def to_dict(self) -> Dict[str, Any]:
        """序列化成 JSON 友好的 dict。"""
        return {
            "case_id": self.case_id,
            "category": self.category,
            "description": self.description,
            "failure": self.failure.to_dict(),
            "expectation": self.expectation.to_dict(),
        }


@dataclass
class ReflectionEvalDataset:
    """一批反思评测用例。"""

    name: str
    version: str = ""
    description: str = ""
    cases: List[ReflectionCase] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ReflectionEvalDataset":
        """从 JSON dict 构造 —— 重复 case_id 直接报错(数据集错了就没意义了)。"""
        raw_cases = data.get("cases") or []
        if not isinstance(raw_cases, list):
            raise ValueError("数据集 cases 必须是数组")
        cases: List[ReflectionCase] = []
        seen: set = set()
        for raw in raw_cases:
            if not isinstance(raw, dict):
                continue
            case = ReflectionCase.from_dict(raw)
            if case.case_id in seen:
                raise ValueError(f"重复的 case_id: {case.case_id}")
            seen.add(case.case_id)
            cases.append(case)
        return cls(
            name=str(data.get("name") or "reflection-eval"),
            version=str(data.get("version") or ""),
            description=str(data.get("description") or ""),
            cases=cases,
        )

    def to_dict(self) -> Dict[str, Any]:
        """序列化成 JSON 友好的 dict。"""
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "cases": [c.to_dict() for c in self.cases],
        }

    def fingerprint(self) -> str:
        """数据集指纹 —— sha256(规范化 JSON)。

        用来判断"基线快照是不是还跟当前数据集对得上"。数据集改了而基线
        没更新 → 对比报告要提醒,否则门禁拿旧基线比新数据,结论没意义。
        """
        payload = json.dumps(
            self.to_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_dataset(path: str) -> ReflectionEvalDataset:
    """从 JSON 文件加载数据集。"""
    if not os.path.exists(path):
        raise FileNotFoundError(f"评测数据集不存在: {path}")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"评测数据集格式不对(应为对象): {path}")
    return ReflectionEvalDataset.from_dict(data)


def save_dataset(path: str, dataset: ReflectionEvalDataset) -> str:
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


__all__ = [
    "ReflectionCase",
    "ReflectionEvalDataset",
    "load_dataset",
    "save_dataset",
]
