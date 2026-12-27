"""Regression tests for route ordering (static paths must win over dynamic ones).

背景
----
Starlette 按**注册顺序**匹配路由(先注册先赢),不会自动优先静态段。
2026-12-27 上线前审查发现,``/api/v1/agents/count`` 和
``/api/v1/knowledge/count`` 被同 router 的 ``/{id}`` 抢占 → 请求返回
422 int_parsing,而不是命中计数端点。

修复见 ``lumen_core/route_order.py``:挂载子 router 前统一按
「静态段优先」重排。
"""
import pytest
from fastapi import APIRouter

from lumen_core.route_order import sort_static_first


def test_static_route_sorted_before_dynamic_sibling():
    """``/count`` 必须排在 ``/{id}`` 前面。"""
    r = APIRouter()

    @r.get("/{item_id}")
    def get_item(item_id: int): ...

    @r.get("/count")
    def get_count(): ...

    sort_static_first(r)
    paths = [rt.path for rt in r.routes]
    assert paths.index("/count") < paths.index("/{item_id}")


def test_segment_position_matters():
    """参数位置不同的同长度路径也要排对。

    ``/workflows/runs/{run_id}`` 必须赢过 ``/workflows/{workflow_id}/runs``,
    否则请求 ``/workflows/runs/123`` 会被后者当成 workflow_id="runs"。
    """
    r = APIRouter()

    @r.get("/workflows/{workflow_id}/runs")
    def a(): ...

    @r.get("/workflows/runs/{run_id}")
    def b(): ...

    sort_static_first(r)
    paths = [rt.path for rt in r.routes]
    assert paths.index("/workflows/runs/{run_id}") < paths.index("/workflows/{workflow_id}/runs")


def test_sort_is_stable_for_non_conflicting_routes():
    """同 key 的路由保持原有相对顺序(排序不得引入新的不确定性)。"""
    r = APIRouter()

    @r.get("/a/{x}")
    def a(): ...

    @r.get("/b/{x}")
    def b(): ...

    @r.get("/c/{x}")
    def c(): ...

    sort_static_first(r)
    assert [rt.path for rt in r.routes] == ["/a/{x}", "/b/{x}", "/c/{x}"]


# ---------------------------------------------------------------------------
# 集成:真实 app 里这些端点不能再被遮蔽
# ---------------------------------------------------------------------------
# 注意:只有这两个是 OpenAPI 里**真实声明过**的计数端点。别的资源
# (models / skills / workflows / customers …)压根没有 count 端点 ——
# 请求 /models/count 会落到 /models/{model_id},返回 422 int_parsing 是
# 正确行为,不是缺陷。
SHADOWED_COUNTS = [
    "/api/v1/knowledge/count",
    "/api/v1/agents/count",
]


@pytest.mark.parametrize("path", SHADOWED_COUNTS)
def test_count_endpoint_not_shadowed_by_dynamic_route(path):
    """注册顺序里,count 端点必须排在同前缀的动态段之前。"""
    from lumen_main import app

    matched = None
    for i, route in enumerate(app.router.routes):
        if getattr(route, "path", None) == path:
            matched = i
            break
    assert matched is not None, f"{path} 未注册"

    prefix = path.rsplit("/", 1)[0]
    dynamic_prefix = prefix + "/{"
    for j, route in enumerate(app.router.routes):
        rpath = getattr(route, "path", "")
        if not rpath.startswith(dynamic_prefix):
            continue
        # 同前缀下、该段是参数的路由 —— 若它排在前面就会遮蔽 count
        if rpath.split("/")[-1].startswith("{"):
            assert j > matched, (
                f"{rpath}(#{j}) 排在 {path}(#{matched}) 之前 → 会遮蔽计数端点"
            )


def test_no_static_route_is_shadowed_anywhere():
    """通用回归锁:整个 app 里不允许存在被动态路由遮蔽的静态路径。

    这是本轮上线审查里最有价值的一条 —— 之前是逐个端点实测才发现
    ``/agents/count`` ``/knowledge/count`` 被遮蔽;有了这条断言,以后
    任何人往 router 文件底部追加一个 ``/{id}`` 都不会再悄悄遮蔽别的端点。
    """
    from starlette.routing import compile_path
    from lumen_main import app

    routes = [
        (getattr(r, "path", "") or "", getattr(r, "methods", None))
        for r in app.router.routes
    ]
    shadowed = []
    for i, (spath, smethods) in enumerate(routes):
        if not spath or "{" in spath or not smethods:
            continue
        for j in range(i):
            ppath, pmethods = routes[j]
            if "{" not in ppath or not pmethods:
                continue
            if not (set(smethods) & set(pmethods)):
                continue
            regex, _, _ = compile_path(ppath)
            if regex.match(spath):
                shadowed.append(f"{spath}(#{i}) 被 {ppath}(#{j}) 遮蔽")
                break
    assert not shadowed, "存在被遮蔽的静态路由:\n  " + "\n  ".join(shadowed)


def test_count_endpoints_reachable():
    """端到端:请求这些路径不能再收到 int_parsing 422。"""
    from fastapi.testclient import TestClient
    from lumen_main import app

    client = TestClient(app)
    login = client.post(
        "/api/v1/auth/login",
        data={"username": "admin", "password": "admin123"},
    )
    assert login.status_code == 200, login.text
    token = login.json()["data"]["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    for path in SHADOWED_COUNTS:
        r = client.get(path, headers=headers)
        assert r.status_code != 422, f"{path} 仍被动态路由遮蔽: {r.text[:200]}"
        assert r.status_code < 500, f"{path} 返回 {r.status_code}: {r.text[:200]}"
