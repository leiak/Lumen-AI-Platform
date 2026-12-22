"""``agents.created_by`` 归属标注的回归测试(2026-12-22 隔离审查)。

**背景**:审计发现 ``agents`` 表**没有创建者字段** —— 谁建的 agent 无法追溯。
本项给 ``agents`` 加一个可空的 ``created_by`` 列。

⚠️ **关键契约:这是「归属标注」,不是「访问控制」**。

agent 是**租户内共享**的协作资源 —— 会被 agent_team / workflow / 外部
widget 引用。所以:

- ✅ ``created_by`` 记录「谁建的」,用于归属追溯;
- ❌ **绝不能**按 ``created_by`` 过滤可见性 —— 那会让 team 里的其他成员
  看不到自己正在用的 agent。

这两条都被下面的用例钉死:

- ``test_创建时写入创建者`` —— 写侧落库;
- ``test_同租户其他用户仍能看到该agent`` —— **可见性不受 created_by 影响**;
- ``test_存量agent的created_by为None`` —— 不给存量行编造创建者。
"""
from __future__ import annotations

import os
import sys
import uuid

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))


PASSWORD = "agentowner-pass-123"


@pytest.fixture(autouse=True)
def _dispose_engine_after_test():
    """跟其它集成测试一致 —— 用完 dispose,别把 InnoDB 锁留给下一个。"""
    yield
    from lumen_core.database import engine
    import gc

    gc.collect()
    engine.dispose()


@pytest.fixture
def client():
    from lumen_main import app

    return TestClient(app)


@pytest.fixture
def env():
    """同租户的两个普通用户:alice 建 agent,bob 是同事。"""
    from lumen_core.database import SessionLocal
    from lumen_core.security import get_password_hash
    from lumen_models.tenant import Tenant
    from lumen_models.user import User

    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    created: dict = {}
    try:
        tenant = db.query(Tenant).filter(Tenant.id == 1).first()
        if not tenant:
            tenant = Tenant(id=1, name="Default Tenant", code="default")
            db.add(tenant)
            db.commit()
            db.refresh(tenant)

        def _mk(username: str) -> User:
            u = User(
                username=username,
                email=f"{username}@test.local",
                hashed_password=get_password_hash(PASSWORD),
                tenant_id=tenant.id,
                is_active=True,
                is_superuser=False,
            )
            db.add(u)
            db.commit()
            db.refresh(u)
            return u

        alice = _mk(f"agentowner_alice_{suffix}")
        bob = _mk(f"agentowner_bob_{suffix}")
        created = {"alice": alice, "bob": bob, "tenant_id": tenant.id}
        yield created
    finally:
        try:
            from lumen_models.agent import Agent

            if created:
                db.query(Agent).filter(
                    Agent.name.like(f"agentowner_%_{suffix}")
                ).delete(synchronize_session=False)
                db.query(User).filter(
                    User.id.in_([created["alice"].id, created["bob"].id])
                ).delete(synchronize_session=False)
                db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()


def _auth(user_id: int, username: str) -> dict:
    from lumen_services.auth_service import create_access_token

    token = create_access_token(data={"sub": username, "user_id": user_id})
    return {"Authorization": f"Bearer {token}"}


def _create_agent(client, env, *, name: str, who: str = "alice"):
    headers = _auth(env[who].id, env[who].username)
    r = client.post(
        "/api/v1/agents/",
        json={
            "name": name,
            "prompt_template": "You are a test assistant. {input}",
            "model_name": "gpt-4o",
        },
        headers=headers,
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]


# ---------------------------------------------------------------------------
# 写侧:创建时落库
# ---------------------------------------------------------------------------


def test_创建时写入创建者(client, env):
    """POST /agents/ 之后,``created_by`` 是创建者的 user.id。"""
    suffix = uuid.uuid4().hex[:8]
    name = f"agentowner_created_{suffix}"
    data = _create_agent(client, env, name=name)

    assert data["created_by"] == env["alice"].id, (
        f"响应里的 created_by 应是创建者 id: {data}"
    )

    # DB 里也得真的落库了(不只是响应层拼的)
    from lumen_core.database import SessionLocal
    from lumen_models.agent import Agent

    db = SessionLocal()
    try:
        row = db.query(Agent).filter(Agent.name == name).first()
        assert row is not None, "agent 没落库"
        assert row.created_by == env["alice"].id, (
            f"DB 里的 created_by 应是创建者 id: {row.created_by}"
        )
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 读侧:**可见性不受 created_by 影响**
# ---------------------------------------------------------------------------


def test_同租户其他用户仍能看到该agent(client, env):
    """同租户的 bob 必须能看到 alice 建的 agent。

    这是本项最重要的一条护栏 —— ``created_by`` 是**归属标注**,不是
    访问控制。agent 是租户内共享的协作资源,会被 team / workflow 引用;
    一旦按 created_by 过滤可见性,bob 在 team 里就看不到自己用的 agent。
    """
    suffix = uuid.uuid4().hex[:8]
    name = f"agentowner_shared_{suffix}"
    created = _create_agent(client, env, name=name)

    bob_headers = _auth(env["bob"].id, env["bob"].username)

    # 按 id 点查 —— 「bob 能不能看到这个 agent」正是访问控制的问句
    r = client.get(f"/api/v1/agents/{created['id']}", headers=bob_headers)
    assert r.status_code == 200, (
        f"同租户的其他用户看不到别人建的 agent —— created_by 被误当成"
        f"访问控制过滤了。status={r.status_code} body={r.text[:300]}"
    )
    got = r.json()["data"]
    assert got["id"] == created["id"]
    assert got["created_by"] == env["alice"].id, (
        f"bob 看到的 agent 上应带创建者标注: {got}"
    )


# ---------------------------------------------------------------------------
# 存量行
# ---------------------------------------------------------------------------


def test_存量agent的created_by为None(client, env):
    """直接写库造一行(模拟迁移前的存量 agent)→ created_by 必须是 None。

    迁移**不能**给存量行编造创建者 —— 那等于伪造审计信息。
    """
    from lumen_core.database import SessionLocal
    from lumen_models.agent import Agent

    suffix = uuid.uuid4().hex[:8]
    name = f"agentowner_legacy_{suffix}"

    db = SessionLocal()
    try:
        legacy = Agent(
            name=name,
            prompt_template="legacy",
            model_name="gpt-4o",
            tenant_id=env["tenant_id"],
            is_active=True,
            # created_by 故意不写 → NULL
        )
        db.add(legacy)
        db.commit()
        db.refresh(legacy)
        assert legacy.created_by is None, "存量 agent 的 created_by 应为 NULL"
        legacy_id = legacy.id
    finally:
        db.close()

    headers = _auth(env["alice"].id, env["alice"].username)
    r = client.get(f"/api/v1/agents/{legacy_id}", headers=headers)
    assert r.status_code == 200, r.text
    found = r.json()["data"]
    assert found["created_by"] is None, (
        f"存量 agent 的 created_by 应为 None: {found}"
    )
