"""S6 —— 召回质量评测 CLI(导出评测集 / 跑评测 / 门禁)。

Usage::

    cd backend && python -m scripts.run_memory_recall_eval --print
    cd backend && python -m scripts.run_memory_recall_eval --export /tmp/eval_set.json
    cd backend && python -m scripts.run_memory_recall_eval --report /tmp/report.json
    cd backend && python -m scripts.run_memory_recall_eval --fail-on-regression

干什么用:

- **导出评测集**(:meth:`export_eval_set`)—— 给「人工标注」用。产出里
  只有 label(不是数据库 id),人读得懂、机器能 diff。标注流程就是:
  导出 → 人改 ``expected`` → 把改完的 JSON 贴回代码里的 ``CASES``。
- **跑评测** —— 走真实的 ``MemoryBlockStore.search()``,输出 recall@5 /
  nDCG@5。
- **门禁**(:option:`--fail-on-regression`)—— 指标低于阈值退出码 1,
  给 CI 用。阈值是「当前实现实测值向下取整」,不是目标值。

风格参考 ``run_agent_eval.py``:sys.path 修正 + argparse + 显式 ``sys.exit``。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Dict, Optional

# 把 backend 根加进 sys.path —— 允许任何 cwd 下 `python -m scripts.run_memory_recall_eval`
_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# Windows 控制台默认 GBK codepage,输出里的中文会让 print() 抛
# UnicodeEncodeError(跟 run_agent_eval.py 同一个坑)。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]


#: 回归门禁阈值 —— 与 ``tests/unit/test_memory_recall_eval.py`` 保持一致。
#: 两者取同值:pytest 跑得快(CI 门禁),脚本跑得全(出报告)。
GATE_MACRO_RECALL = 0.80
GATE_MACRO_NDCG = 0.70


def _write_json(path: str, payload: Dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    print(f"已写入 {path}")


def _print_report(report: Any) -> None:
    print(
        "recall@{k} (macro) = {r:.4f}    nDCG@{k} (macro) = {n:.4f}    "
        "完全命中 {p}/{c}".format(
            k=report.k,
            r=report.macro_recall,
            n=report.macro_ndcg,
            p=report.perfect_cases,
            c=len(report.cases),
        )
    )
    print()
    print("最差 10 条:")
    for case in report.worst_cases(10):
        print(
            "  {id:<18} recall={r:.2f} ndcg={n:.2f}".format(
                id=case.case_id, r=case.recall, n=case.ndcg
            )
        )


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        description="S6 召回质量评测(记忆块 pull 召回)",
    )
    parser.add_argument(
        "--export",
        metavar="PATH",
        help="导出评测集(语料 + 标注过的用例)成 JSON,供人工审阅 / 标注",
    )
    parser.add_argument(
        "--report",
        metavar="PATH",
        help="跑评测并把报告写成 JSON",
    )
    parser.add_argument(
        "--print",
        action="store_true",
        help="在终端打印报告摘要",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=5,
        help="召回条数(默认 5)",
    )
    parser.add_argument(
        "--tenant-id",
        type=int,
        default=1,
        help="租户 id(默认 1 = default 租户)",
    )
    parser.add_argument(
        "--fail-on-regression",
        action="store_true",
        help=(
            "指标低于门禁阈值时退出码 1(CI 用)。"
            f"阈值:recall>={GATE_MACRO_RECALL}, nDCG>={GATE_MACRO_NDCG}"
        ),
    )
    args = parser.parse_args(argv)

    from lumen_services.memory_recall_eval import export_eval_set, run_recall_eval

    if args.export:
        _write_json(args.export, export_eval_set())

    if not (args.report or args.print or args.fail_on_regression):
        parser.print_help()
        return 0

    from lumen_core.database import SessionLocal

    db = SessionLocal()
    try:
        report = run_recall_eval(
            db, tenant_id=args.tenant_id, top_k=args.top_k
        )
    finally:
        db.close()

    if args.print:
        _print_report(report)
    if args.report:
        _write_json(args.report, report.to_dict())

    if args.fail_on_regression:
        failed = []
        if report.macro_recall < GATE_MACRO_RECALL:
            failed.append(
                f"recall@{args.top_k}={report.macro_recall:.4f} < {GATE_MACRO_RECALL}"
            )
        if report.macro_ndcg < GATE_MACRO_NDCG:
            failed.append(
                f"nDCG@{args.top_k}={report.macro_ndcg:.4f} < {GATE_MACRO_NDCG}"
            )
        if failed:
            print("召回质量回退:" + "; ".join(failed), file=sys.stderr)
            return 1
        print("召回质量门禁通过")

    return 0


if __name__ == "__main__":
    sys.exit(main())
