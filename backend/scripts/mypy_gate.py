"""mypy 门禁 —— 类型检查的「债务棘轮」(ratchet)。

背景
----
CI 原来把 ruff 和 mypy 捆在同一个 ``backend lint`` job 里。ruff 那边 2026-12-14
已经清零,但 mypy 侧长期有 1384 个错误 —— 这个 job 因此一直红,久到没人再看它。
直接"把 mypy 关掉"等于放弃类型检查;直接"修完 1384 个"又是一个多天的工程。

这个脚本采用**棘轮**模式:既有债务记在 ``mypy_baseline.json`` 里,门禁只拦
**新增**的类型错误。随着债务被逐个偿还,基线文件同步缩小 —— 数字往下走,
但永远不会因为"没修完"而卡住合并。

用法::

    cd backend && python -m scripts.mypy_gate                 # 对比基线(门禁用)
    cd backend && python -m scripts.mypy_gate --update        # 确认当前是"新的正常"后重写基线
    cd backend && python -m scripts.mypy_gate --report out.json

判定规则
--------
以 ``(文件, 错误码)`` 为粒度计数(不用行号 —— 行号会随无关改动漂移):

- 某个 ``(文件, 错误码)`` 的数量**超过**基线 → 判为新增错误 → 退出码 1。
- 某个 ``(文件, 错误码)`` 少于基线 → 债务减少,正常,不报错。
- 出现基线里**没有**的 ``(文件, 错误码)`` → 同样算新增 → 退出码 1。

风格参考 ``run_agent_eval.py``:sys.path 修正 + argparse + 显式 ``sys.exit``。

配置说明
--------
``backend/mypy.ini`` 必须是**纯 ASCII** —— mypy 用 configparser 按 locale 默认
编码解析 .ini,本机是 GBK,中文注释会直接
``UnicodeDecodeError: 'gbk' codec can't decode byte ...``。选项的中文理由写在
本文件的 docstring 里,理由如下:

- ``plugins = pydantic.mypy``
  - **不启用** sqlalchemy 插件(``sqlalchemy.ext.mypy.plugin``):SQLAlchemy 官方
    已经把它标成 DEPRECATED —— 它只认 1.x 风格的 ``Column()``,认不了 2.0 风格的
    ``mapped_column()``。模型迁到 ``Mapped[T] + mapped_column()`` 之后,插件会
    合成一个**漏掉了所有映射列**的 ``__init__`` 签名,于是 ``User(name="x")``
    这种完全正确的调用会报 "Unexpected keyword argument"(本仓库一度 378 条)。
    SQLAlchemy 2.0 自带 ``Mapped[T]`` 原生类型(属性访问走 ORMDescriptor
    描述符协议),而 ``DeclarativeBase`` 又是**静态可分析**的类,类型检查器
    不再需要插件来补全 —— 见 ``lumen_core/database.py``。
  - pydantic 插件:没有它 mypy 不知道 ``Field(None)`` 是**默认值**,于是每个
    Pydantic 字段都成了必填构造参数 —— 光 lumen_api/v1/multimodal_configs.py
    就有 9 条假的 "Missing named argument"。
- ``follow_imports = silent``:CI 命令只声明检查 ``lumen_api/ lumen_models/
  lumen_core/ lumen_schemas/ lumen_services/`` 这五层,``scripts/`` 跟
  ``tests/`` 不在范围内。默认行为会把**被 import 的**模块的错误也拖进来
  (比如 scripts/ 自己 import 进来的测试辅助代码),silent 保留它们的类型
  信息但丢掉它们自身的错误 —— 门禁只看显式声明的范围。
- ``ignore_missing_imports = true``:第三方库(jina / docling / langchain 部分)
  没有 py.typed,那是环境问题不是代码问题。
- ``warn_unused_ignores = false``:历史上给 legacy Column() 模型写了大量
  ``# type: ignore[arg-type]``,打开这个警告会先淹掉几百条无效提示。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from collections import Counter
from typing import Any, Dict, List, Tuple

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

logger = logging.getLogger("mypy_gate")
# 日志走 stdout 而不是默认的 stderr —— CI 里用 `| tee mypy-gate.log` 捕获,
# stderr 不会被 tee 接住,报告就会是空的。
logging.basicConfig(
    level=logging.INFO, format="%(levelname)s: %(message)s", stream=sys.stdout
)

# Windows 控制台默认 GBK codepage,输出里的中文会抛 UnicodeEncodeError
# (跟 run_agent_eval.py / run_rag_eval.py 同一个坑)。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]

CONFIG_FILE = os.path.join(_HERE, "mypy.ini")
BASELINE_FILE = os.path.join(_HERE, "mypy_baseline.json")
# CI 命令声明的检查范围:API 层 + 模型层 + core/schemas/services 层。
# 跟 .github/workflows/ci.yml 保持一致。
# 2026-12-15 扩大:从 ``lumen_api/ lumen_models/`` 扩到
# ``lumen_api/ lumen_models/ lumen_core/ lumen_schemas/ lumen_services/`` ——
# 这三层的存量债务也已在 2026-12-14~15 清零(lumen_services 从 177 条降到 0),
# 不纳入门禁等于放弃了最大的一块业务代码。
TARGETS = [
    "lumen_api/",
    "lumen_models/",
    "lumen_core/",
    "lumen_schemas/",
    "lumen_services/",
]


def _rel(path: str) -> str:
    """把 mypy 输出的绝对路径转成相对 backend 根的 POSIX 路径。

    基线文件要跨机器可比 —— Windows 上是 ``lumen_api\\v1\\chat.py``,
    Linux CI 上是 ``lumen_api/v1/chat.py``,不归一化的话基线每次都对不上。
    """
    try:
        rel = os.path.relpath(path, _HERE)
    except ValueError:  # pragma: no cover —— 跨盘符时 relpath 会抛
        return path.replace("\\", "/")
    return rel.replace("\\", "/")


def run_mypy() -> Tuple[List[Dict[str, Any]], int]:
    """跑一次 mypy(JSON 输出),返回 (错误列表, 退出码)。

    mypy 的 ``--output=json`` 有两种格式:

    - mypy >= 1.x:JSON Lines —— 每行一个错误对象
      ``{"file": ..., "line": ..., "column": ..., "message": ..., "code": ..., "severity": ...}``
    - 老版本:单个聚合对象 ``{"files": {path: {"errors": [...]}}, "summary": {...}}``

    两种都认,免得 CI 换 mypy 版本时脚本炸掉。
    """
    cmd = [
        sys.executable,
        "-m",
        "mypy",
        "--config-file",
        CONFIG_FILE,
        "--output=json",
        *TARGETS,
    ]
    logger.info("运行 %s", " ".join(cmd))
    proc = subprocess.run(
        cmd,
        cwd=_HERE,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode not in (0, 1):
        # 2 = mypy 自身崩了(配置写错 / 插件炸了),这是脚本问题,不是类型问题
        logger.error("mypy 异常退出,退出码 %s", proc.returncode)
        logger.error(proc.stdout[-4000:])
        logger.error(proc.stderr[-4000:])
        raise SystemExit(2)
    return _parse_mypy_json(proc.stdout), proc.returncode


def _parse_mypy_json(stdout: str) -> List[Dict[str, Any]]:
    """把 mypy 的 JSON 输出解析成错误对象列表(兼容 JSONL 与聚合两种格式)。"""
    stdout = stdout.strip()
    if not stdout:
        return []
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        # JSON Lines:逐行解析
        errors: List[Dict[str, Any]] = []
        for lineno, line in enumerate(stdout.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("第 %s 行不是合法 JSON,跳过", lineno)
                continue
            if isinstance(obj, dict):
                errors.append(obj)
        if not errors:
            logger.error("无法解析 mypy 的 JSON 输出,前 2000 字符:\n%s", stdout[:2000])
            raise SystemExit(2)
        return errors

    # 聚合格式
    if isinstance(payload, dict) and "files" in payload:
        errors = []
        for file_path, info in (payload.get("files") or {}).items():
            for err in info.get("errors") or []:
                merged = dict(err)
                merged.setdefault("file", file_path)
                errors.append(merged)
        return errors
    if isinstance(payload, dict):
        return [payload]
    return []


def count_by_file_code(errors: List[Dict[str, Any]]) -> Counter:
    """统计 ``(相对文件路径, 错误码) -> 出现次数``。

    没有错误码的错误(理论上只有插件内部异常)归到 ``none``。
    """
    counter: Counter = Counter()
    for err in errors:
        if err.get("severity") not in (None, "error"):
            continue
        rel = _rel(err.get("file") or "")
        counter[(rel, err.get("code") or "none")] += 1
    return counter


def load_baseline() -> Dict[str, Any]:
    """读基线文件;不存在时返回空基线(首次运行 = 一切都是新增)。"""
    if not os.path.exists(BASELINE_FILE):
        return {"total": 0, "by_file_code": {}, "generated_at": None}
    with open(BASELINE_FILE, "r", encoding="utf-8") as fh:
        return json.load(fh)


def write_baseline(counter: Counter) -> None:
    """把当前计数写回基线文件。"""
    payload = {
        "total": sum(counter.values()),
        "generated_at": _utcnow(),
        "by_file_code": {f"{f}::{c}": n for (f, c), n in sorted(counter.items())},
    }
    with open(BASELINE_FILE, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.write("\n")
    logger.info("基线已更新:%s 条 → %s", BASELINE_FILE, payload["total"])


def _utcnow() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def diff(
    baseline: Dict[str, Any], current: Counter
) -> Tuple[List[Tuple[str, str, int, int]], List[Tuple[str, str, int]]]:
    """比对基线与当前。

    返回 (新增或增加, 已减少):
      - 新增/增加:(文件, 错误码, 基线数, 当前数)
      - 已减少:(文件, 错误码, 当前数)
    """
    old_map: Dict[str, int] = baseline.get("by_file_code") or {}
    old: Counter = Counter()
    for key, n in old_map.items():
        file_path, _, code = key.rpartition("::")
        old[(file_path, code)] = n

    regressions: List[Tuple[str, str, int, int]] = []
    improved: List[Tuple[str, str, int]] = []
    for key in set(old) | set(current):
        file_path, code = key
        o, c = old.get(key, 0), current.get(key, 0)
        if c > o:
            regressions.append((file_path, code, o, c))
        elif c < o:
            improved.append((file_path, code, c))
    regressions.sort()
    improved.sort()
    return regressions, improved


def main() -> int:
    parser = argparse.ArgumentParser(description="mypy 债务棘轮门禁")
    parser.add_argument(
        "--update",
        action="store_true",
        help="用当前结果重写基线(确认当前状态是新的正常之后才用)",
    )
    parser.add_argument(
        "--report",
        default=None,
        help="把 mypy 的完整 JSON 报告写到指定路径",
    )
    parser.add_argument(
        "--baseline",
        default=BASELINE_FILE,
        help="基线文件路径(默认 backend/mypy_baseline.json)",
    )
    args = parser.parse_args()

    baseline = load_baseline() if args.baseline == BASELINE_FILE else json.load(
        open(args.baseline, "r", encoding="utf-8")
    )

    report, _ = run_mypy()
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        logger.info("完整报告已写入 %s", args.report)

    current = count_by_file_code(report)
    total = sum(current.values())
    base_total = int(baseline.get("total") or 0)

    if args.update:
        write_baseline(current)
        logger.info("当前 %s 条错误,基线已重写", total)
        return 0

    regressions, improved = diff(baseline, current)
    logger.info("当前 %s 条错误 / 基线 %s 条", total, base_total)
    if improved:
        logger.info(
            "债务减少:%s 处(文件::错误码)低于基线 —— 记得跑 --update 收紧基线",
            len(improved),
        )

    if not regressions:
        logger.info("✅ 没有新增类型错误(债务 %s → %s)", base_total, total)
        return 0

    logger.error("❌ 新增 %s 处类型错误(共 %s → %s):", len(regressions), base_total, total)
    for file_path, code, o, c in regressions[:40]:
        logger.error("   %s :: %s  %s → %s", file_path, code, o, c)
    if len(regressions) > 40:
        logger.error("   ...还有 %s 处", len(regressions) - 40)
    logger.error(
        "处理方式:修掉新增的错误;若是误报,加 `# type: ignore[<code>]` 并写清理由。"
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
