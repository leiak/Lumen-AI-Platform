"""CRUD 闭环冒烟 —— 上线前验证每个功能域的「写」链路。

为什么需要它
------------
``smoke_api.py`` 是**零副作用**的:GET 全打,写操作只打不存在的 id。
它能证明「路由 + 鉴权 + 参数校验 + 序列化」没断,但**证明不了写路径真能跑通** ——
比如 ``POST /customers`` 能不能建出来、``DELETE`` 会不会软删、软删的东西能不能恢复。

本脚本对每个功能域跑一条**完整 CRUD 闭环**:

    create → read back → update → delete → (restore, 若支持)

每一步都断言状态码;任何一步不达预期就记 FAIL 并继续跑完整个域
(一个域炸了不该挡住其它域)。

数据卫生
--------
- 每条资源都带唯一前缀 ``E2E-CRUD-<uuid8>``,便于事后用 SQL 清理;
- 每个域跑完立刻删除(除非该域的 delete 本身就是被测对象);
- 部分域只支持软删,会在报告里标 ``SOFT`` —— 软删行留在 dev DB,
  用前缀就能捞出来批量清。

用法
----
    cd backend && python scripts/crud_smoke.py
    python scripts/crud_smoke.py --only customers
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Optional

BASE = "http://127.0.0.1:11335"
PREFIX = "E2E-CRUD"


def _req(
    method: str,
    path: str,
    token: Optional[str],
    body: Optional[dict] = None,
    timeout: int = 30,
) -> tuple[int, Any]:
    """打一个请求,返回 (status, 解析后的 body)。body 可能是 dict / str。"""
    url = BASE.rstrip("/") + path
    data = None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method.upper(), headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, _parse(raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        return e.code, _parse(raw)
    except Exception as e:  # noqa: BLE001
        return 0, f"{type(e).__name__}: {e}"


def _parse(raw: str) -> Any:
    try:
        return json.loads(raw)
    except Exception:
        return raw[:300]


def _unwrap(body: Any) -> Any:
    """从响应信封里取 data。"""
    if isinstance(body, dict) and "data" in body:
        return body["data"]
    return body


def _id_of(body: Any) -> Optional[int]:
    d = _unwrap(body)
    if isinstance(d, dict):
        for k in ("id", "customer_id", "dataset_id", "workflow_id", "skill_id", "app_id"):
            if isinstance(d.get(k), int):
                return d[k]
    if isinstance(d, int):
        return d
    return None


class Case:
    """一个功能域的 CRUD 闭环。"""

    def __init__(
        self,
        name: str,
        create: tuple[str, str, Any],
        read: Optional[tuple[str, str]] = None,
        update: Optional[tuple[str, str, Any]] = None,
        delete: Optional[tuple[str, str]] = None,
        restore: Optional[tuple[str, str]] = None,
        expect_delete_status: tuple[int, ...] = (200, 204),
        expect_read_after_delete: tuple[int, ...] = (404, 410),
        post_delete_read: Optional[tuple[str, str]] = None,
        skip: str = "",
        delete_body: Optional[dict] = None,
        delete_name: Optional[str] = None,
        no_delete_reason: str = "",
    ):
        self.name = name
        self.create = create
        self.read = read
        self.update = update
        self.delete = delete
        self.restore = restore
        self.expect_delete_status = expect_delete_status
        self.expect_read_after_delete = expect_read_after_delete
        self.post_delete_read = post_delete_read
        self.skip = skip
        # 部分端点的 delete 不是「DELETE + id」,而是:
        #   - 需要请求体(记忆块 invalidate 要 body.reason);
        #   - 路径参数不是 id 而是业务名(MCP 是 DELETE /mcp/servers/{name})。
        self.delete_body = delete_body
        self.delete_name = delete_name
        # 「这个资源压根没有删除能力」的说明(后端无 DELETE 路由)。
        # 有这句话就不把 delete 步骤算作 FAIL —— 免得把「设计上不可删」
        # 误报成缺陷。
        self.no_delete_reason = no_delete_reason


def run_case(c: Case, token: str, tag: str) -> dict:
    steps: list[str] = []
    failures: list[str] = []
    soft = False
    new_id: Optional[int] = None

    if c.skip:
        return {
            "name": c.name, "verdict": "SKIP", "steps": [f"SKIP: {c.skip}"],
            "failures": [], "id": None,
        }

    # --- create ---
    st, body = _req(c.create[0], c.create[1], token, c.create[2])
    if st not in (200, 201):
        failures.append(f"create {c.create[1]} → {st} {str(_unwrap(body))[:180]}")
    else:
        new_id = _id_of(body)
        steps.append(f"create → {st} id={new_id}")
        if new_id is None:
            failures.append("create 成功但响应里取不到 id")

    # --- read back ---
    if c.read and new_id is not None:
        path = c.read[1].replace("{id}", str(new_id))
        st, body = _req(c.read[0], path, token)
        if st != 200:
            failures.append(f"read {path} → {st} {str(_unwrap(body))[:150]}")
        else:
            steps.append(f"read → {st}")

    # --- update ---
    if c.update and new_id is not None:
        path = c.update[1].replace("{id}", str(new_id))
        st, body = _req(c.update[0], path, token, c.update[2])
        if st not in (200, 201):
            failures.append(f"update {path} → {st} {str(_unwrap(body))[:180]}")
        else:
            steps.append(f"update → {st}")

    # --- delete ---
    if c.delete is None and c.no_delete_reason:
        steps.append(f"delete → N/A({c.no_delete_reason})")
    elif c.delete and new_id is not None:
        path = c.delete[1].replace("{id}", str(new_id))
        if c.delete_name:
            path = path.replace("{name}", c.delete_name)
        st, body = _req(c.delete[0], path, token, c.delete_body)
        if st not in c.expect_delete_status:
            failures.append(f"delete {path} → {st} (期望 {c.expect_delete_status}) {str(_unwrap(body))[:150]}")
        else:
            steps.append(f"delete → {st}")
            soft = st == 200 and "soft" in str(_unwrap(body)).lower()
            # 软删接口通常返回 status/message 标识;统一靠「删后再读」判定
            if c.post_delete_read:
                rpath = c.post_delete_read[1].replace("{id}", str(new_id))
                rst, rbody = _req(c.post_delete_read[0], rpath, token)
                if rst not in c.expect_read_after_delete:
                    failures.append(
                        f"删后读 {rpath} → {rst} (期望 {c.expect_read_after_delete})"
                    )
                else:
                    steps.append(f"删后读 → {rst}(已不可见)")

    # --- restore ---
    if c.restore and new_id is not None:
        path = c.restore[1].replace("{id}", str(new_id))
        st, body = _req(c.restore[0], path, token)
        if st not in (200, 201, 204):
            failures.append(f"restore {path} → {st} {str(_unwrap(body))[:150]}")
        else:
            steps.append(f"restore → {st}")
            # 恢复后再删一次,别留垃圾
            if c.delete:
                dpath = c.delete[1].replace("{id}", str(new_id))
                _req(c.delete[0], dpath, token)

    verdict = "FAIL" if failures else "PASS"
    return {
        "name": c.name, "verdict": verdict, "steps": steps, "failures": failures,
        "id": new_id, "soft": soft, "tag": tag,
    }


def build_cases(tag: str, owner_user_id: int = 0) -> list[Case]:
    """按真实 API 契约拼装各域的 CRUD 闭环。

    ``owner_user_id`` 是当前登录用户 id —— CRM 客户的销售负责人必填
    (lumen_schemas/customer.py CustomerCreate.owner_user_id: int)。
    """
    name = lambda s: f"{PREFIX}-{tag}-{s}"  # noqa: E731

    cases = [
        Case(
            "CRM 客户",
            create=("POST", "/api/v1/customers", {
                "name": name("客户"),
                "owner_user_id": owner_user_id,
            }),
            read=("GET", "/api/v1/customers/{id}"),
            update=("PUT", "/api/v1/customers/{id}", {"name": name("客户-改名")}),
            delete=("DELETE", "/api/v1/customers/{id}"),
            restore=("POST", "/api/v1/customers/{id}/restore"),
            post_delete_read=("GET", "/api/v1/customers/{id}"),
        ),
        Case(
            "CRM 客户字段",
            create=("POST", "/api/v1/customer-fields", {
                "field_key": name("k").lower().replace("-", "_"),
                "field_label": name("标签"),
                "field_type": "text",
            }),
            read=("GET", "/api/v1/customer-fields"),
            update=("PUT", "/api/v1/customer-fields/{id}", {"field_label": name("标签2")}),
            delete=("DELETE", "/api/v1/customer-fields/{id}"),
        ),
        Case(
            "工作流",
            create=("POST", "/api/v1/workflows/", {
                "name": name("工作流"),
                "definition": {"nodes": [], "edges": []},
            }),
            read=("GET", "/api/v1/workflows/{id}"),
            update=("PUT", "/api/v1/workflows/{id}", {"name": name("工作流-改名")}),
            delete=("DELETE", "/api/v1/workflows/{id}"),
        ),
        Case(
            "技能",
            create=("POST", "/api/v1/skills/", {"name": name("技能")}),
            read=("GET", "/api/v1/skills/{id}"),
            update=("PUT", "/api/v1/skills/{id}", {"name": name("技能-改名")}),
            delete=("DELETE", "/api/v1/skills/{id}"),
        ),
        Case(
            # workflow_json 与 workflow_id 二选一必填(后端 400 "workflow_json is
            # required")—— 直接传一份最小 workflow_json。
            # 该资源**没有删除端点**(后端只有 GET / POST / import,前端模板
            # 中心也没有删除按钮)—— 所以 delete 步骤记 N/A 而不是 FAIL。
            "工作流模板",
            create=("POST", "/api/v1/workflow-templates/", {
                "name": name("模板"),
                "workflow_json": {"nodes": [], "edges": []},
            }),
            read=("GET", "/api/v1/workflow-templates/{id}"),
            delete=None,
            no_delete_reason="后端未提供 DELETE 路由(模板只增不删)",
        ),
        Case(
            "公众号排版模板",
            create=("POST", "/api/v1/wx-publisher/templates/", {
                "name": name("排版"),
                # 枚举:minimal / tech / magazine / literary / business
                "category": "minimal",
                "html_body": "<p>hello</p>",
                "css_variables": {},
            }),
            read=("GET", "/api/v1/wx-publisher/templates/{id}"),
            update=("PUT", "/api/v1/wx-publisher/templates/{id}", {"name": name("排版-改")}),
            delete=("DELETE", "/api/v1/wx-publisher/templates/{id}"),
        ),
        Case(
            "公众号账号",
            create=("POST", "/api/v1/wx-publisher/accounts/", {
                "name": name("公众号"),
                "app_id": f"wx{uuid.uuid4().hex[:16]}",
                "app_secret": uuid.uuid4().hex,
            }),
            read=("GET", "/api/v1/wx-publisher/accounts/{id}"),
            update=("PUT", "/api/v1/wx-publisher/accounts/{id}", {"name": name("公众号-改")}),
            delete=("DELETE", "/api/v1/wx-publisher/accounts/{id}"),
        ),
        Case(
            # MCP 的注销端点是 DELETE /mcp/servers/{name}(按业务名,不是 id)。
            "MCP Server",
            create=("POST", "/api/v1/mcp/servers", {
                "name": name("srv"),
                "url": "http://127.0.0.1:8765/mcp",
            }),
            read=("GET", "/api/v1/mcp/servers"),
            delete=("DELETE", "/api/v1/mcp/servers/{name}"),
            delete_name=name("srv"),
        ),
        Case(
            "模型配置",
            create=("POST", "/api/v1/models/", {
                "name": name("模型"),
                "model_type": "ollama",
                "model_name": "qwen2.5:7b",
            }),
            read=("GET", "/api/v1/models/{id}"),
            update=("PUT", "/api/v1/models/{id}", {"name": name("模型-改")}),
            delete=("DELETE", "/api/v1/models/{id}"),
        ),
        Case(
            "外部应用",
            create=("POST", "/api/v1/external-apps", {"name": name("extapp")}),
            read=("GET", "/api/v1/external-apps/{id}"),
            update=("PATCH", "/api/v1/external-apps/{id}", {"name": name("extapp-改")}),
            delete=("DELETE", "/api/v1/external-apps/{id}"),
        ),
        Case(
            "用户",
            create=("POST", "/api/v1/users/", {
                "username": f"e2e_{uuid.uuid4().hex[:10]}",
                "email": f"e2e_{uuid.uuid4().hex[:8]}@test.local",
                "password": "E2eTest@12345",
            }),
            read=("GET", "/api/v1/users/{id}"),
            update=("PUT", "/api/v1/users/{id}", {"email": f"e2e_{uuid.uuid4().hex[:8]}@test.local"}),
            delete=("DELETE", "/api/v1/users/{id}"),
        ),
        Case(
            # 列表端点 scope 是必填 query 参数;失效端点是 POST + body.reason
            # (记忆块只 invalidate 不删行 —— 保持可审计)。
            "记忆块",
            create=("POST", "/api/v1/memory/blocks", {
                "scope": "user",
                "label": name("mem"),
                "content": "e2e crud smoke content",
            }),
            read=("GET", "/api/v1/memory/blocks?scope=user&include_inactive=true"),
            delete=("POST", "/api/v1/memory/blocks/{id}/invalidate"),
            delete_body={"reason": "e2e crud smoke cleanup"},
        ),
        Case(
            "风格 Playbook",
            create=("POST", "/api/v1/playbooks/", {
                "name": name("playbook"),
                "yaml_content": "name: e2e\nversion: 1\n",
            }),
            read=("GET", "/api/v1/playbooks/{id}"),
            update=("PUT", "/api/v1/playbooks/{id}", {"name": name("playbook-改")}),
            delete=("DELETE", "/api/v1/playbooks/{id}"),
        ),
        Case(
            "智能问数数据源",
            create=("POST", "/api/v1/text2sql/datasources", {
                "name": name("ds"),
                "db_type": "mysql",
                "host": "127.0.0.1",
                "port": 3307,
                "database": "ai_platform",
                "username": "root",
            }),
            read=("GET", "/api/v1/text2sql/datasources"),
            delete=("DELETE", "/api/v1/text2sql/datasources/{id}"),
        ),
    ]
    return cases


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover
        pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=BASE)
    ap.add_argument("--username", default="admin")
    ap.add_argument("--password", default="admin123")
    ap.add_argument("--only", default="")
    args = ap.parse_args()

    globals()["BASE"] = args.base_url

    body = urllib.parse.urlencode({"username": args.username, "password": args.password}).encode()
    req = urllib.request.Request(
        f"{BASE.rstrip('/')}/api/v1/auth/login", data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        token = json.loads(urllib.request.urlopen(req, timeout=20).read())["data"]["access_token"]
    except Exception as e:  # noqa: BLE001
        print(f"❌ 登录失败: {e}", file=sys.stderr)
        return 2
    print(f"✅ 登录成功 ({args.username})")

    # 当前用户 id —— CRM 客户的 owner_user_id 必填,取自己的 id 最稳。
    _st, _me = _req("GET", "/api/v1/auth/me", token)
    owner_user_id = 0
    _me_data = _unwrap(_me)
    if isinstance(_me_data, dict) and isinstance(_me_data.get("id"), int):
        owner_user_id = _me_data["id"]
    print(f"   当前用户 id = {owner_user_id}")

    tag = uuid.uuid4().hex[:8]
    cases = build_cases(tag, owner_user_id)
    if args.only:
        cases = [c for c in cases if args.only in c.name]

    results = []
    for c in cases:
        r = run_case(c, token, tag)
        results.append(r)
        mark = {"PASS": "🟢", "FAIL": "🔴", "SKIP": "⏭"}[r["verdict"]]
        print(f"{mark} {r['name']:22s} {' | '.join(r['steps'])}")
        for f in r["failures"]:
            print(f"      ✗ {f}")

    print("\n" + "=" * 78)
    npass = sum(1 for r in results if r["verdict"] == "PASS")
    nfail = sum(1 for r in results if r["verdict"] == "FAIL")
    nskip = sum(1 for r in results if r["verdict"] == "SKIP")
    print(f"CRUD 闭环结果 — 共 {len(results)} 个功能域")
    print(f"  🟢 PASS {npass} / 🔴 FAIL {nfail} / ⏭ SKIP {nskip}")
    print(f"  数据前缀: {PREFIX}-{tag}-*  (dev DB 里可按此批量清理)")
    print("=" * 78)
    if nfail:
        print("\n🔴 失败明细:")
        for r in results:
            if r["verdict"] == "FAIL":
                print(f"  {r['name']}:")
                for f in r["failures"]:
                    print(f"    - {f}")
    return 1 if nfail else 0


if __name__ == "__main__":
    sys.exit(main())
