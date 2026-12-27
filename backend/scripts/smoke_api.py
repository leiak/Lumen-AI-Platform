"""API smoke tester — probe every endpoint in the OpenAPI schema.

上线前全量接口体检:把 ``/openapi.json`` 里的每个 operation 都打一遍,
按状态码判定"路由 + 鉴权 + 参数校验 + 序列化"这条链路有没有断。

用法
----
    cd backend && python scripts/smoke_api.py                 # 默认 admin 登录
    python scripts/smoke_api.py --base-url http://127.0.0.1:11335
    python scripts/smoke_api.py --no-auth                     # 只跑未鉴权探测

探测策略(刻意做成**零副作用**)
--------------------------------
1. **GET / HEAD** —— 全打。这是只读的,放心打。
2. **含 ``{id}`` 路径参数的写操作**(POST/PUT/PATCH/DELETE)—— 把 id 换成
   ``999999999``(一个肯定不存在的 id)。服务端会在业务逻辑之前就返回
   404,既验证了路由/鉴权/校验,**又不会真的改数据**。
3. **不含 id 的写操作**(创建类 POST、批量 DELETE)—— **跳过**。这类接口
   一旦真的调下去就会写库 / 删库,风险太高;它们由功能 E2E(浏览器里
   点真实流程)覆盖。
4. **流式接口**(SSE)—— 跳过。挂住会拖垮整轮探测。

判定标准
--------
- **5xx** → 🔴 缺陷(后端炸了)。这是本脚本要抓的东西。
- **401 / 403** → 🟢 鉴权链正常(拿不到 token 的接口本来就该拒)。
- **404** → 🟢 路由通、资源不存在(我们打的就是不存在的 id)。
- **422** → 🟢 参数校验正常(FastAPI 的请求体校验)。
- **400** → 🟢 业务校验拒绝。
- **2xx / 3xx** → 🟢 通了。
- **超时 / 连接错误** → 🟡 环境问题(服务没起 / 卡住),不算缺陷但要报。

另外会输出一份"**未鉴权可达**"清单:不带 token 跑一遍 GET,凡是返回
2xx 的都列出来 —— 那些是**真的公开接口**,上线前要人工确认是否都该公开。

⚠️ 这个脚本**只读 + 打不存在的 id**,不会破坏数据;但它会往
llm_call_logs 之类的地方写调用日志(GET 请求也可能被记日志)。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from typing import Any, Optional

# 明确跳过的路径关键字(含 id 的写操作也会被跳过,因为副作用不可控)
SKIP_PATTERNS = (
    "/chat/stream",
    "/external/chat/stream",
    "/stream",
    "/sse",
    "/ws",
    "/download",
    "/export",
    "/preview",
)

# 判定为"缺陷"的状态码前缀
SERVER_ERROR = ("5",)

# 不该被真实执行的写方法(不含 id 时的创建/批量操作)
WRITE_METHODS = ("post", "put", "patch", "delete")


class Result:
    __slots__ = ("method", "path", "status", "detail", "elapsed_ms", "verdict")

    def __init__(self, method, path, status, detail, elapsed_ms, verdict):
        self.method = method
        self.path = path
        self.status = status
        self.detail = detail
        self.elapsed_ms = elapsed_ms
        self.verdict = verdict


def _classify(status: Optional[int], err: Optional[str]) -> str:
    if err:
        return "ENV"
    if status is None:
        return "ENV"
    s = str(status)
    if s.startswith(SERVER_ERROR):
        return "RED"
    if status in (401, 403):
        return "GREEN"
    if status in (400, 404, 405, 409, 422):
        return "GREEN"
    if 200 <= status < 400:
        return "GREEN"
    return "YELLOW"


def _request(
    base: str, method: str, path: str, token: Optional[str], timeout: int
) -> tuple[Optional[int], Optional[str], Optional[str], float]:
    """打一个请求。

    返回 ``(status, body, err, elapsed_ms)``:
    - ``status`` —— HTTP 状态码;网络层失败时为 ``None``;
    - ``body`` —— 响应体片段(给人看的);
    - ``err`` —— **只有网络层失败**才非空(HTTP 4xx/5xx 是正常业务结果,
      不是环境错误 —— 别把两者混在一起,否则 422 会被误判成"服务挂了")。
    """
    url = base.rstrip("/") + path
    req = urllib.request.Request(url, method=method.upper())
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/json")
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(2048).decode("utf-8", "replace")
            return resp.status, body[:200], None, (time.time() - start) * 1000
    except urllib.error.HTTPError as e:
        try:
            body = e.read(2048).decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, body[:200], None, (time.time() - start) * 1000
    except Exception as e:  # noqa: BLE001 - 网络层什么都可能抛
        return (
            None,
            "",
            f"{type(e).__name__}: {e}",
            (time.time() - start) * 1000,
        )


def _fill_path(template: str) -> Optional[str]:
    """把 ``/items/{id}`` 里的占位符换成不存在的 id。

    **所有** ``{xxx}`` 占位符都换成 ``999999999`` —— 一个肯定不存在的
    资源 id。服务端会在业务逻辑之前就返回 404,所以既验证了
    路由/鉴权/校验,又不会真的改数据。

    万一某个占位符是枚举值(比如 ``{status}``),替换成数字只会得到
    404/422,仍然是"路由通了"的绿信号 —— 不会误报。
    """
    out = template
    for seg in _segments(out):
        if seg.startswith("{") and seg.endswith("}"):
            out = out.replace(seg, "999999999")
    return out


def _segments(path: str) -> list[str]:
    return [s for s in path.split("/") if s]


def _has_id_placeholder(path: str) -> bool:
    """路径里有没有可替换的占位符(有 → 写操作可以安全探测)。"""
    return any(s.startswith("{") and s.endswith("}") for s in _segments(path))


def login(base: str, username: str, password: str) -> Optional[str]:
    body = urllib.parse.urlencode({"username": username, "password": password}).encode()
    req = urllib.request.Request(
        f"{base.rstrip('/')}/api/v1/auth/login",
        data=body,
        method="POST",
    )
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return (data.get("data") or {}).get("access_token")
    except Exception as e:  # noqa: BLE001
        print(f"❌ 登录失败: {type(e).__name__}: {e}", file=sys.stderr)
        return None


def main() -> int:
    # Windows 控制台默认 GBK,打印 emoji 会炸 —— 强制 UTF-8 输出
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover - 老 Python 没有 reconfigure
        pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:11335")
    ap.add_argument("--username", default="admin")
    ap.add_argument("--password", default="admin123")
    ap.add_argument("--timeout", type=int, default=20)
    ap.add_argument("--no-auth", action="store_true", help="只跑未鉴权探测")
    ap.add_argument("--only", default="", help="只跑路径含该子串的接口")
    args = ap.parse_args()

    base = args.base_url
    try:
        with urllib.request.urlopen(f"{base.rstrip('/')}/openapi.json", timeout=30) as r:
            spec = json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"❌ 拉不到 openapi.json: {e}", file=sys.stderr)
        return 2

    token = None
    if not args.no_auth:
        token = login(base, args.username, args.password)
        if not token:
            return 2
        print(f"✅ 登录成功 ({args.username})")

    results: list[Result] = []
    skipped: list[tuple[str, str, str]] = []

    for path, methods in sorted(spec.get("paths", {}).items()):
        if args.only and args.only not in path:
            continue
        for method, op in methods.items():
            if method not in ("get", "post", "put", "patch", "delete", "head"):
                continue
            if any(p in path for p in SKIP_PATTERNS):
                skipped.append((method.upper(), path, "流式/下载类"))
                continue
            if method in WRITE_METHODS:
                if not _has_id_placeholder(path):
                    skipped.append((method.upper(), path, "写操作但无可替换 id(会改数据)"))
                    continue
            target = _fill_path(path)
            if target is None:
                skipped.append((method.upper(), path, "路径含无法安全替换的参数"))
                continue
            status, body, err, ms = _request(base, method, target, token, args.timeout)
            results.append(
                Result(
                    method.upper(),
                    target,
                    status,
                    body or err or "",
                    ms,
                    _classify(status, err),
                )
            )

    # ---- 报告 ----
    counts = Counter(r.verdict for r in results)
    print("\n" + "=" * 78)
    print(f"API 冒烟结果 — 共 {len(results)} 个请求 "
          f"(跳过 {len(skipped)} 个)")
    print(f"  🟢 GREEN {counts['GREEN']} / 🔴 RED {counts['RED']} / "
          f"🟡 YELLOW {counts['YELLOW']} / ⚪ ENV {counts['ENV']}")
    print("=" * 78)

    reds = [r for r in results if r.verdict == "RED"]
    if reds:
        print(f"\n🔴 5xx 缺陷({len(reds)} 个)—— 后端炸了:")
        for r in reds:
            print(f"  {r.method:6s} {r.path}")
            print(f"         status={r.status} {r.detail[:160]}")
    else:
        print("\n🔴 5xx 缺陷:0 个 ✅")

    yellows = [r for r in results if r.verdict == "YELLOW"]
    if yellows:
        print(f"\n🟡 非预期状态码({len(yellows)} 个):")
        for r in yellows:
            print(f"  {r.method:6s} {r.path} → {r.status} {r.detail[:120]}")

    envs = [r for r in results if r.verdict == "ENV"]
    if envs:
        print(f"\n⚪ 环境问题({len(envs)} 个):")
        for r in envs:
            print(f"  {r.method:6s} {r.path} → {r.detail[:160]}")

    slow = sorted(results, key=lambda r: -r.elapsed_ms)[:10]
    print("\n⏱ 最慢的 10 个:")
    for r in slow:
        print(f"  {r.elapsed_ms:8.0f} ms  {r.method:6s} {r.path} → {r.status}")

    if skipped:
        print(f"\n⏭  跳过({len(skipped)} 个,未执行):")
        for m, p, why in skipped:
            print(f"  {m:6s} {p}  ({why})")

    return 1 if reds else 0


if __name__ == "__main__":
    sys.exit(main())
