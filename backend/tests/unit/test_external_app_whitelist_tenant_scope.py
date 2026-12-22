"""外部应用白名单的**跨租户越权**回归测试(2026-12-22 隔离审查)。

**漏洞**:

- **写入侧** —— ``POST / PATCH /api/v1/external-apps`` 的
  ``allowed_agent_ids`` / ``allowed_team_ids`` 之前是**直接照抄请求体**
  的,没有任何归属校验。租户 A 的管理员可以把**租户 B 的 agent id**
  填进白名单。
- **读取侧** —— 白名单是公开 widget 的唯一入口,越界的 id 会让访客:

  - 看到 B 的 agent(名字 / 描述 / **KB 绑定**);
  - 直接跟 B 的 agent 对话 —— 回答落在 B 的知识库上。

**修法**:

- 写入侧 ``external_apps._validate_whitelist`` fail closed(400);
- 读取侧 ``deps.filter_whitelist_to_tenant`` 兜底剔掉越界 id —— 库里
  可能已经有**修复之前**写入的脏数据,读的时候必须再挡一次。
"""
from __future__ import annotations

import secrets
import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from lumen_core.database import SessionLocal
from lumen_core.security import get_password_hash
from lumen_main import app
from lumen_models.agent import Agent
from lumen_models.agent_team import AgentTeam
from lumen_models.external_app import ExternalApp, ExternalVisitor
from lumen_models.tenant import Tenant
from lumen_models.user import User
from lumen_services.auth_service import create_access_token
from lumen_services.external_auth_service import create_external_token


# Same MDL-defense fixture as the other external-* tests — TestClient +
# full-app import can leak Sessions holding InnoDB metadata locks.
@pytest.fixture(autouse=True)
def _dispose_engine_after_test():
    yield
    from lumen_core.database import engine
    import gc
    gc.collect()
    engine.dispose()


@pytest.fixture
def env():
    """两个租户,各带一个 agent;租户 A 里有一个超管。"""
    db = SessionLocal()
    created: dict = {}
    try:
        suffix = uuid.uuid4().hex[:8]
        tenant_a = Tenant(
            name=f"wl-a-{suffix}", code=f"wla-{suffix}", max_users=5,
        )
        tenant_b = Tenant(
            name=f"wl-b-{suffix}", code=f"wlb-{suffix}", max_users=5,
        )
        db.add_all([tenant_a, tenant_b])
        db.commit()
        db.refresh(tenant_a)
        db.refresh(tenant_b)

        admin = User(
            username=f"wl-admin-{suffix}",
            email=f"wl_admin_{suffix}@test.local",
            hashed_password=get_password_hash("x"),
            tenant_id=tenant_a.id, is_active=True, is_superuser=True,
        )
        db.add(admin)
        db.commit()
        db.refresh(admin)

        agent_a = Agent(
            name=f"wl-agent-a-{suffix}", prompt_template="p",
            model_name="qwen2.5:0.5b", tenant_id=tenant_a.id, is_active=True,
        )
        agent_b = Agent(
            name=f"wl-agent-b-{suffix}", prompt_template="p",
            model_name="qwen2.5:0.5b", tenant_id=tenant_b.id, is_active=True,
        )
        db.add_all([agent_a, agent_b])
        db.commit()
        db.refresh(agent_a)
        db.refresh(agent_b)

        team_a = AgentTeam(
            name=f"wl-team-a-{suffix}", tenant_id=tenant_a.id,
            manager_agent_id=agent_a.id, is_active=True,
        )
        team_b = AgentTeam(
            name=f"wl-team-b-{suffix}", tenant_id=tenant_b.id,
            manager_agent_id=agent_b.id, is_active=True,
        )
        db.add_all([team_a, team_b])
        db.commit()
        db.refresh(team_a)
        db.refresh(team_b)

        created = {
            "tenant_a": tenant_a.id,
            "tenant_b": tenant_b.id,
            "admin_id": admin.id,
            "admin_name": admin.username,
            "agent_a": agent_a.id,
            "agent_b": agent_b.id,
            "team_a": team_a.id,
            "team_b": team_b.id,
        }
        yield created
    finally:
        try:
            if created:
                db.query(Agent).filter(
                    Agent.id.in_([created["agent_a"], created["agent_b"]])
                ).delete(synchronize_session=False)
                db.query(AgentTeam).filter(
                    AgentTeam.id.in_([created["team_a"], created["team_b"]])
                ).delete(synchronize_session=False)
                db.query(ExternalApp).filter(
                    ExternalApp.tenant_id.in_(
                        [created["tenant_a"], created["tenant_b"]]
                    )
                ).delete(synchronize_session=False)
                db.query(User).filter(User.id == created["admin_id"]).delete(
                    synchronize_session=False
                )
                db.query(Tenant).filter(
                    Tenant.id.in_([created["tenant_a"], created["tenant_b"]])
                ).delete(synchronize_session=False)
                db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()


def _auth(env: dict) -> dict:
    token = create_access_token(
        data={"sub": env["admin_name"], "user_id": env["admin_id"]}
    )
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# 写入侧:白名单必须属于本租户
# ---------------------------------------------------------------------------

def test_create_rejects_foreign_tenant_agent(env):
    """租户 A 的管理员不能把租户 B 的 agent 填进白名单。"""
    client = TestClient(app)
    r = client.post(
        "/api/v1/external-apps",
        json={
            "name": "越权白名单",
            "allowed_origins": [],
            "allowed_agent_ids": [env["agent_b"]],
        },
        headers=_auth(env),
    )
    assert r.status_code == 400, f"应被拒,实际 {r.status_code}: {r.text[:400]}"


def test_create_rejects_foreign_tenant_team(env):
    """team 同理 —— team 也会带出 agent 与会话。"""
    client = TestClient(app)
    r = client.post(
        "/api/v1/external-apps",
        json={
            "name": "越权白名单",
            "allowed_origins": [],
            "allowed_team_ids": [env["team_b"]],
        },
        headers=_auth(env),
    )
    assert r.status_code == 400, f"应被拒,实际 {r.status_code}: {r.text[:400]}"


def test_update_rejects_foreign_tenant_agent(env):
    """PATCH 同样要校验 —— 否则先建空应用再改白名单就能绕过。"""
    client = TestClient(app)
    created = client.post(
        "/api/v1/external-apps",
        json={"name": "本租户应用", "allowed_origins": [],
              "allowed_agent_ids": [env["agent_a"]]},
        headers=_auth(env),
    )
    assert created.status_code == 200, created.text
    app_id = created.json()["data"]["id"]

    r = client.patch(
        f"/api/v1/external-apps/{app_id}",
        json={"allowed_agent_ids": [env["agent_b"]]},
        headers=_auth(env),
    )
    assert r.status_code == 400, f"应被拒,实际 {r.status_code}: {r.text[:400]}"


def test_create_accepts_own_tenant_whitelist(env):
    """正向对照:本租户的 agent / team 照常能配。"""
    client = TestClient(app)
    r = client.post(
        "/api/v1/external-apps",
        json={
            "name": "本租户应用",
            "allowed_origins": [],
            "allowed_agent_ids": [env["agent_a"]],
            "allowed_team_ids": [env["team_a"]],
        },
        headers=_auth(env),
    )
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["allowed_agent_ids"] == [env["agent_a"]]
    assert data["allowed_team_ids"] == [env["team_a"]]


# ---------------------------------------------------------------------------
# 读取侧:库里已有的脏数据必须被过滤掉
# ---------------------------------------------------------------------------

def test_read_path_filters_dirty_foreign_whitelist(env):
    """修复之前写入的脏数据(越界 id)读的时候必须被剔掉。

    这条是**读取侧兜底**的护栏:写入侧校验只防新数据,老数据还在库里。
    """
    db = SessionLocal()
    try:
        ext_app = ExternalApp(
            tenant_id=env["tenant_a"],
            name="脏白名单应用",
            app_key=f"lc_pub_{secrets.token_hex(8)}",
            app_secret_hash="x",
            allowed_origins=["https://example.com"],
            # 直接写库,绕过写入侧校验 —— 模拟修复之前的历史脏数据
            allowed_agent_ids=[env["agent_a"], env["agent_b"]],
            allowed_team_ids=[env["team_a"], env["team_b"]],
            scopes="chat:stream",
            rate_limit_per_min=60,
            is_active=True,
        )
        db.add(ext_app)
        db.commit()
        db.refresh(ext_app)

        visitor = ExternalVisitor(
            app_id=ext_app.id,
            visitor_id=f"vis-wl-{uuid.uuid4().hex[:8]}",
            first_seen_at=datetime.utcnow(),
            last_seen_at=datetime.utcnow(),
        )
        db.add(visitor)
        db.commit()
        db.refresh(visitor)
        app_id, tenant_id = ext_app.id, ext_app.tenant_id
        visitor_id, visitor_uuid = visitor.id, visitor.visitor_id
    finally:
        db.close()

    token = create_external_token({
        "app_id": app_id, "tenant_id": tenant_id,
        "visitor_id": visitor_id, "visitor_uuid": visitor_uuid,
        "allowed_agent_ids": [], "allowed_team_ids": [],
        "scopes": ["chat:stream"],
    })

    client = TestClient(app)
    r = client.get(
        "/api/v1/external/agents",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    items = r.json()["data"]
    assert env["agent_b"] not in {i["id"] for i in items if i["type"] == "agent"}, (
        "租户 B 的 agent 泄漏进了租户 A 的 widget"
    )
    assert env["team_b"] not in {i["id"] for i in items if i["type"] == "team"}, (
        "租户 B 的 team 泄漏进了租户 A 的 widget"
    )
    # 本租户的照常可见
    assert env["agent_a"] in {i["id"] for i in items if i["type"] == "agent"}
    assert env["team_a"] in {i["id"] for i in items if i["type"] == "team"}
