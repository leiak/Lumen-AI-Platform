"""LLM 调用日志的**用户级**隔离回归测试(2026-12-22 隔离审查)。

**漏洞**:``lumen_api/v1/logs.py`` 的 ``/logs/llm-calls*`` 系列端点原来
只按 ``tenant_id`` 过滤。而 ``llm_call_logs`` 里存的是**完整的输入消息 +
完整的模型响应** —— 同租户里 A 用户的 prompt / 响应内容,B 用户能
在日志页全看到。

修法:普通用户只查 ``user_id == 自己`` 的行(``user_id`` 为空的系统级
调用对同租户所有人可见);超管保留租户级视图。
"""
from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))


PASSWORD = "logscope-pass-123"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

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


def _make_user(db, *, username: str, is_superuser: bool = False):
    from lumen_core.security import get_password_hash
    from lumen_models.tenant import Tenant
    from lumen_models.user import User

    tenant = db.query(Tenant).filter(Tenant.id == 1).first()
    if not tenant:
        tenant = Tenant(id=1, name="Default Tenant", code="default")
        db.add(tenant)
        db.commit()
        db.refresh(tenant)

    u = User(
        username=username,
        email=f"{username}@test.local",
        hashed_password=get_password_hash(PASSWORD),
        tenant_id=1,
        is_active=True,
        is_superuser=is_superuser,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


@pytest.fixture
def users(client):
    """同租户的两个普通用户 + 一个超管。"""
    from lumen_core.database import SessionLocal

    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    created = []
    try:
        alice = _make_user(db, username=f"logscope_alice_{suffix}")
        bob = _make_user(db, username=f"logscope_bob_{suffix}")
        admin = _make_user(db, username=f"logscope_admin_{suffix}", is_superuser=True)
        created = [alice, bob, admin]
        yield {"alice": alice, "bob": bob, "admin": admin}
    finally:
        try:
            from lumen_models.llm_call_log import LLMCallLog

            if created:
                ids = [u.id for u in created]
                db.query(LLMCallLog).filter(LLMCallLog.user_id.in_(ids)).delete(
                    synchronize_session=False
                )
                db.commit()
            for u in created:
                db.delete(u)
            db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()


@pytest.fixture
def call_logs(users):
    """三条日志:alice 的、bob 的、以及一条系统级(user_id 为空)。"""
    from lumen_core.database import SessionLocal
    from lumen_models.llm_call_log import LLMCallLog

    db = SessionLocal()
    trace_id = uuid.uuid4().hex
    # started_at 是 NOT NULL 且无 server default —— 必须显式给。
    # 用 utcnow():MySQL server 时区是 UTC,统计端点也拿 utcnow() 比。
    now = datetime.utcnow()
    try:
        rows = {
            "alice": LLMCallLog(
                call_id=uuid.uuid4().hex,
                trace_id=trace_id,
                call_type="chat",
                call_index=0,
                model_name="fake-model",
                tenant_id=1,
                user_id=users["alice"].id,
                username=users["alice"].username,
                started_at=now,
                user_message="alice 的私密 prompt",
                response_content="alice 的私密响应",
            ),
            "bob": LLMCallLog(
                call_id=uuid.uuid4().hex,
                trace_id=trace_id,
                call_type="chat",
                call_index=1,
                model_name="fake-model",
                tenant_id=1,
                user_id=users["bob"].id,
                username=users["bob"].username,
                started_at=now,
                user_message="bob 的私密 prompt",
                response_content="bob 的私密响应",
            ),
            "system": LLMCallLog(
                call_id=uuid.uuid4().hex,
                trace_id=trace_id,
                call_type="workflow.llm",
                call_index=2,
                model_name="fake-model",
                tenant_id=1,
                user_id=None,
                username=None,
                started_at=now,
                user_message="系统级调用",
                response_content="系统级响应",
            ),
        }
        db.add_all(list(rows.values()))
        db.commit()
        yield {k: {"id": v.id, "call_id": v.call_id} for k, v in rows.items()}
    finally:
        try:
            db.query(LLMCallLog).filter(
                LLMCallLog.trace_id == trace_id,
            ).delete(synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()


def _login(client, username: str) -> str:
    res = client.post(
        "/api/v1/auth/login",
        data={"username": username, "password": PASSWORD},
    )
    assert res.status_code == 200, f"login failed: {res.text}"
    token = res.json().get("data", {}).get("access_token")
    assert token, f"no access_token in login response: {res.text}"
    return token


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# 测试
# ---------------------------------------------------------------------------

def test_list_only_returns_own_calls_and_system_calls(client, users, call_logs):
    """列表里只能看到自己的 + 系统级的,看不到同租户其他用户的。"""
    token = _login(client, users["alice"].username)
    res = client.get("/api/v1/logs/llm-calls?page_size=100", headers=_auth(token))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["code"] == 200
    ids = {item["call_id"] for item in body["data"]}
    assert call_logs["alice"]["call_id"] in ids, "自己的日志应该看得到"
    assert call_logs["system"]["call_id"] in ids, "系统级日志(user_id 为空)应该看得到"
    assert call_logs["bob"]["call_id"] not in ids, (
        "同租户其他用户的 LLM 调用日志泄漏了"
    )


def test_detail_of_other_users_call_is_404(client, users, call_logs):
    """按 call_id 直接取别人的日志 → 404。"""
    token = _login(client, users["alice"].username)
    res = client.get(
        f"/api/v1/logs/llm-calls/{call_logs['bob']['call_id']}",
        headers=_auth(token),
    )
    assert res.status_code == 404, (
        f"应该 404,实际 {res.status_code}: {res.text[:400]}"
    )


def test_trace_excludes_other_users_calls(client, users, call_logs):
    """trace 时间线里也不能出现别人的调用。"""
    from lumen_core.database import SessionLocal
    from lumen_models.llm_call_log import LLMCallLog

    db = SessionLocal()
    try:
        trace_id = db.query(LLMCallLog).filter(
            LLMCallLog.call_id == call_logs["alice"]["call_id"],
        ).first().trace_id
    finally:
        db.close()

    token = _login(client, users["alice"].username)
    res = client.get(
        f"/api/v1/logs/llm-calls/trace/{trace_id}", headers=_auth(token)
    )
    assert res.status_code == 200, res.text
    body = res.json()
    call_ids = {item["call_id"] for item in body["data"]}
    assert call_logs["bob"]["call_id"] not in call_ids, (
        "trace 接口泄漏了同租户其他用户的调用"
    )
    assert call_logs["alice"]["call_id"] in call_ids


def test_stats_are_scoped_to_caller(client, users, call_logs):
    """24h 统计也只算自己的(不含同租户其他用户)。

    期望值直接查库算 —— dev DB 里可能还有别的历史日志,写死数字会飘。
    """
    from datetime import timedelta

    from lumen_core.database import SessionLocal
    from lumen_models.llm_call_log import LLMCallLog

    db = SessionLocal()
    try:
        yesterday = datetime.utcnow() - timedelta(days=1)
        expected = db.query(LLMCallLog).filter(
            LLMCallLog.tenant_id == 1,
            LLMCallLog.started_at >= yesterday,
            (LLMCallLog.user_id == users["alice"].id) | (LLMCallLog.user_id.is_(None)),
        ).count()
    finally:
        db.close()

    token = _login(client, users["alice"].username)
    res = client.get("/api/v1/logs/llm-calls/stats", headers=_auth(token))
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["code"] == 200
    assert body["data"]["calls_24h"] == expected, (
        f"统计没有按调用者收窄: 期望 {expected},实际 {body['data']['calls_24h']}"
    )


def test_superuser_keeps_tenant_wide_view(client, users, call_logs):
    """超管仍然看到整个租户的调用日志(排障 / 审计需要)。"""
    token = _login(client, users["admin"].username)
    res = client.get("/api/v1/logs/llm-calls?page_size=100", headers=_auth(token))
    assert res.status_code == 200, res.text
    ids = {item["call_id"] for item in res.json()["data"]}
    assert call_logs["alice"]["call_id"] in ids
    assert call_logs["bob"]["call_id"] in ids
    assert call_logs["system"]["call_id"] in ids
