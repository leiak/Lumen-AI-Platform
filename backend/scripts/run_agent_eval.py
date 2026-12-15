"""P1-1 / P1-2 — Agent 评测 CLI(离线跑数据集 + 对比基线;可选活跑)。

Usage::

    cd backend && python -m scripts.run_agent_eval \
        --dataset eval_datasets/agent/v1_baseline.json \
        --fail-on-regression

常用场景:

- **本地回归**:改完 agent 逻辑后跑一遍,看指标有没有掉。
- **更新基线**:确认当前行为是"新的正常"之后,``--update-baseline``。
- **CI 门禁**(P1-2 接这个):``--fail-on-regression`` → 有回退就退出码 1。
- **导出真实轨迹**:``--export-run <run_id>`` 把 DB 里那次运行导成 JSON,
  贴进数据集当 ``live`` 轨迹用。
- **活跑**(P1-2):``--live --live-agent-id 12 --live-user admin`` ——
  每条用例真的跑一遍 agent 再打分。**需要模型**,所以是显式开关。

两种模式的基线是分开的:离线基线打的是"录好的轨迹",活跑基线打的是"当场
跑的轨迹",两者不可比 —— 混用会得到一堆假回退。所以活跑默认写
``<数据集>.live.baseline.json``。

风格参考 ``run_rag_eval.py``:sys.path 修正 + argparse + 显式 ``sys.exit``。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from contextlib import ExitStack
from typing import Any, Dict, Optional

# 把 backend 根加进 sys.path —— 允许任何 cwd 下 `python -m scripts.run_agent_eval`
_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

logger = logging.getLogger("run_agent_eval")
logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

# Windows 控制台默认 GBK codepage,输出里的中文/emoji 会让 print() 抛
# UnicodeEncodeError(跟 run_rag_eval.py 同一个坑)。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

DEFAULT_DATASET = os.path.join(
    _HERE, "eval_datasets", "agent", "v1_baseline.json"
)


def _default_baseline(dataset_path: str, *, live: bool = False) -> str:
    """基线文件默认放在数据集旁边:``x.json`` → ``x.baseline.json``。

    活跑模式用另一个名字(``x.live.baseline.json``)—— 离线基线打的是"录好
    的轨迹",活跑基线打的是"当场跑的轨迹",拿它们互比会得到一堆假回退。
    """
    if dataset_path.endswith(".json"):
        stem = dataset_path[: -len(".json")]
    else:
        stem = dataset_path
    return stem + (".live.baseline.json" if live else ".baseline.json")


def parse_args() -> argparse.Namespace:
    """argparse 解析命令行参数。"""
    p = argparse.ArgumentParser(
        description="P1-1 — 跑 agent 级评测并跟基线对比",
    )
    p.add_argument(
        "--dataset", type=str, default=DEFAULT_DATASET,
        help="评测数据集 JSON 路径",
    )
    p.add_argument(
        "--baseline", type=str, default=None,
        help="基线快照路径;默认取数据集同名 .baseline.json",
    )
    p.add_argument(
        "--update-baseline", action="store_true",
        help="用当前结果覆盖基线快照(确认当前行为正常后再用)",
    )
    p.add_argument(
        "--no-compare", action="store_true",
        help="只跑指标,不跟基线比",
    )
    p.add_argument(
        "--fail-on-regression", action="store_true",
        help="有回退指标就退出码 1(CI 门禁用)",
    )
    p.add_argument(
        "--strict-fingerprint", action="store_true",
        help="数据集指纹跟基线不一致也算失败",
    )
    p.add_argument(
        "--threshold", type=float, default=0.05,
        help="回退阈值(相对变化,D3 拍板 5%%)",
    )
    p.add_argument(
        "--case", action="append", dest="cases", default=None,
        help="只跑指定 case_id(可重复)",
    )
    p.add_argument(
        "--json-report", type=str, default=None,
        help="把完整报告写到这个 JSON 文件",
    )
    p.add_argument(
        "--export-run", type=int, default=None,
        help="从 DB 导出某次 agent 运行的轨迹 JSON(不跑评测)",
    )
    # —— 活跑(P1-2)——
    p.add_argument(
        "--live", action="store_true",
        help="活跑模式:每条用例真的跑一遍 agent 再打分(需要模型,默认关闭)",
    )
    p.add_argument(
        "--live-agent-id", type=int, default=None,
        help="活跑时被测的 agent id(不给就用租户默认模型)",
    )
    p.add_argument(
        "--live-user", type=str, default=None,
        help="活跑时以哪个用户名登录(给已存在的用户签一个临时 token)",
    )
    p.add_argument(
        "--live-token", type=str, default=None,
        help="活跑时用的 Bearer token(优先于 --live-user)",
    )
    p.add_argument(
        "--live-base-url", type=str, default=None,
        help="活跑时打到哪个服务(默认进程内起 TestClient 走本地 app)",
    )
    p.add_argument(
        "--live-keep-runs", action="store_true",
        help="活跑完保留会话 / 运行记录(默认清掉,免得污染 dev DB)",
    )
    return p.parse_args()


def _mint_token(username: str) -> str:
    """给指定用户名签一个 access token(本地脚本用)。

    只认**已存在**的用户 —— 不创建用户、不改密码。这个脚本本来就能直连
    DB(``--export-run`` 就是),所以签 token 不算额外的权限面。
    """
    from lumen_core.database import SessionLocal
    from lumen_models.user import User
    from lumen_services.auth_service import AuthService

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.username == username).first()
        if user is None:
            raise SystemExit(f"❌ 找不到用户: {username}")
        if not user.is_active:
            raise SystemExit(f"❌ 用户已停用: {username}")
        return AuthService.create_token(user)
    finally:
        db.close()


def _build_live_client(args: argparse.Namespace, stack: "ExitStack") -> Any:
    """构造活跑用的 HTTP 客户端。

    默认在**进程内**起 ``TestClient`` —— 走的是本地 app 的完整路径(中间件、
    依赖注入、鉴权),不用先把服务跑起来。给了 ``--live-base-url`` 就打那个
    地址(测远端部署时用)。
    """
    if args.live_base_url:
        import httpx

        return stack.enter_context(
            httpx.Client(
                base_url=args.live_base_url.rstrip("/"), timeout=600.0,
            )
        )
    from fastapi.testclient import TestClient

    from lumen_main import app

    # 用 context manager 进 TestClient —— 这样 app 的 lifespan(startup 里的
    # ensure_* 迁移)会跑一遍,不用手动 import lumen_main 的副作用。
    return stack.enter_context(TestClient(app))


def _run_live(dataset: Any, args: argparse.Namespace, *, only: Any) -> Dict[str, Any]:
    """活跑评测 —— 真把 agent 跑一遍再打分。

    返回结构跟离线 ``evaluate_dataset`` 一致(多一个 ``errors``)。
    """
    from lumen_services.eval.agent_live import (
        ChatStreamExecutor,
        evaluate_dataset_live,
    )

    token = args.live_token
    if not token:
        if not args.live_user:
            raise SystemExit(
                "❌ 活跑需要鉴权:给 --live-token,或者 --live-user <用户名>"
            )
        token = _mint_token(args.live_user)
    headers = {"Authorization": f"Bearer {token}"}

    with ExitStack() as stack:
        client = _build_live_client(args, stack)
        executor = ChatStreamExecutor(
            client=client,
            headers=headers,
            agent_id=args.live_agent_id,
            keep_runs=args.live_keep_runs,
        )
        print(
            f"▶️ 活跑模式: agent_id={args.live_agent_id or '(租户默认模型)'} "
            f"共 {len(dataset.cases)} 条用例",
            file=sys.stderr,
        )
        result = evaluate_dataset_live(
            dataset, executor=executor, only_case_ids=only,
        )
    return result


def _export_run(run_id: str) -> int:
    """从 DB 导出一次 agent 运行的轨迹。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent_run import AgentRunRecord, AgentStepRecord
    from lumen_services.eval.agent_cases import trajectory_from_run

    db = SessionLocal()
    try:
        row = (
            db.query(AgentRunRecord)
            .filter(AgentRunRecord.run_id == run_id)
            .first()
        )
        if row is None:
            print(f"❌ agent_runs 里找不到 run_id={run_id}", file=sys.stderr)
            return 1
        steps = (
            db.query(AgentStepRecord)
            .filter(AgentStepRecord.run_id == run_id)
            .order_by(AgentStepRecord.seq)
            .all()
        )
        trajectory = trajectory_from_run(row, steps)
        print(json.dumps(trajectory, ensure_ascii=False, indent=2))
        return 0
    finally:
        db.close()


def main() -> int:
    """CLI 主流程。返回进程退出码。"""
    args = parse_args()

    if args.export_run is not None:
        return _export_run(args.export_run)

    # --- 加载数据集 ---
    from lumen_services.eval.agent_cases import load_dataset
    from lumen_services.eval.agent_compare import (
        build_baseline,
        compare_with_baseline,
        render_report_markdown,
    )
    from lumen_services.eval.agent_runner import evaluate_dataset

    try:
        dataset = load_dataset(args.dataset)
    except (OSError, ValueError) as exc:
        print(f"❌ 数据集加载失败: {exc}", file=sys.stderr)
        return 2

    only = list(args.cases) if args.cases else None
    if args.live:
        result = _run_live(dataset, args, only=only)
    else:
        result = evaluate_dataset(dataset, only_case_ids=only)
    aggregate_result = result["aggregate"]
    case_results = result["cases"]

    if result.get("errors"):
        for item in result["errors"]:
            print(
                f"⚠️  用例 {item['case_id']} 活跑失败: {item['error']}",
                file=sys.stderr,
            )
    if result["skipped"]:
        print(
            f"⚠️  {len(result['skipped'])} 条用例没有轨迹,已跳过: "
            f"{', '.join(result['skipped'])}",
            file=sys.stderr,
        )
    if not case_results:
        print("❌ 没有可评测的用例(都没有轨迹?)", file=sys.stderr)
        return 2

    # --- 更新基线 ---
    if args.update_baseline:
        baseline_path = args.baseline or _default_baseline(
            args.dataset, live=args.live,
        )
        baseline = build_baseline(dataset, aggregate_result, case_results)
        parent = os.path.dirname(os.path.abspath(baseline_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(baseline_path, "w", encoding="utf-8") as f:
            json.dump(baseline, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print(f"✅ 基线已更新: {baseline_path}")

    # --- 对比基线 ---
    comparison: Optional[Dict[str, Any]] = None
    if not args.no_compare and not args.update_baseline:
        baseline_path = args.baseline or _default_baseline(
            args.dataset, live=args.live,
        )
        if not os.path.exists(baseline_path):
            print(
                f"⚠️  基线不存在({baseline_path}),跳过对比。"
                f"先跑一次 --update-baseline 生成基线。",
                file=sys.stderr,
            )
        else:
            with open(baseline_path, "r", encoding="utf-8") as f:
                baseline = json.load(f)
            comparison = compare_with_baseline(
                {"metrics": aggregate_result["metrics"], "cases": {
                    str(r.get("case_id")): {"metrics": r.get("metrics", {})}
                    for r in case_results
                }},
                baseline,
                threshold=args.threshold,
                dataset_fingerprint=dataset.fingerprint(),
            )

    # --- 输出 ---
    markdown = render_report_markdown(
        dataset.name, aggregate_result, comparison,
    )
    print(markdown)

    report: Dict[str, Any] = {
        "dataset": dataset.name,
        "dataset_version": dataset.version,
        "dataset_fingerprint": dataset.fingerprint(),
        # offline = 打录好的轨迹;live = 当场跑一遍再打。
        "mode": "live" if args.live else "offline",
        "case_count": aggregate_result.get("case_count", 0),
        "skipped": result["skipped"],
        "errors": result.get("errors", []),
        "aggregate": aggregate_result,
        "cases": case_results,
        "comparison": comparison,
    }
    if args.json_report:
        parent = os.path.dirname(os.path.abspath(args.json_report))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(args.json_report, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2, default=str)
            f.write("\n")
        print(f"✅ 报告已写入: {args.json_report}")

    # --- 退出码 ---
    if comparison is not None and comparison.get("regressed"):
        print(
            f"❌ 检测到回退: {', '.join(comparison['regressions'])}",
            file=sys.stderr,
        )
        if args.fail_on_regression:
            return 1
    if (
        comparison is not None
        and args.strict_fingerprint
        and not comparison.get("fingerprint_match", True)
    ):
        print(
            "❌ 数据集指纹与基线不一致 —— 基线已过期,先更新基线",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
