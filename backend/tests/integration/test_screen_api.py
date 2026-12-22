"""Integration tests for the /api/v1/screen/* endpoints.

Approach: Option A (mock AggregateService).

The real AggregateService methods use MySQL-specific SQL (func.date_format,
func.json_unquote, func.json_extract, func.timestampdiff), which cannot run
on the in-memory SQLite engine used by these tests. We therefore patch the
service methods to return canned data and exercise only:
  - Pydantic Literal range validation (422 on invalid)
  - the SingleResponse envelope shape
  - the auth gate on all 5 endpoints

⚠️ 2026-12-22:这组端点**不再匿名可访问**。

之前(2026-06-06)为了「运营大屏免登录渲染」把它们做成了无鉴权,结果匿名
请求能拿到**跨租户**的运营聚合(租户总数 / top_tenants / 各租户用户增长 /
全平台 LLM 调用汇总)—— ``AggregateService`` 是平台级视角,不带 tenant
过滤。现在一律 ``require_admin``(``is_superuser``):大屏是平台运维视图,
只该给平台管理员看;普通租户管理员也不该看到别的租户。

配套:``frontend-overview``(11337)加了登录门(``app/login/page.tsx``)。
"""
import os
import sys
from datetime import timedelta
from unittest.mock import patch, MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Allow importing app.* from this nested test directory.
BACKEND_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
if BACKEND_ROOT not in sys.path:
    sys.path.insert(0, BACKEND_ROOT)

from lumen_main import app  # noqa: E402
from lumen_core.database import Base, get_db  # noqa: E402


# Canned data returned by the patched AggregateService methods. Keys mirror
# the real return contracts in app/services/aggregate_service.py.
_OVERVIEW = {
    "total_tenants": 1,
    "active_tenants": 1,
    "total_users": 2,
    "active_users": 1,
    "total_agents": 0,
    "total_kbs": 0,
    "total_workflows": 0,
    "total_documents": 0,
    "total_chunks": 0,
    "total_chat_messages": 0,
    "ai_calls": 0,
    "ai_errors": 0,
    "ai_error_rate": 0.0,
    "top_tenants": [],
    "data_source_note": "AI 调用统计基于 audit_logs 近似聚合",
}

_AI_CALLS = {
    "series": [
        {"ts": "2026-06-04 10:00:00", "calls": 5, "errors": 1, "avg_latency_ms": 120, "p95_latency_ms": None}
    ],
    "by_model": [
        {"model": "ollama", "calls": 5, "errors": 1, "avg_latency_ms": 120}
    ],
}

_KNOWLEDGE = {
    "total_kbs": 0,
    "total_documents": 0,
    "total_chunks": 0,
    "parse_success": 0,
    "parse_failed": 0,
    "embedding_failed": 0,
    "by_status": [],
}

_WORKFLOWS = {
    "total_workflows": 0,
    "total_runs": 0,
    "success": 0,
    "failed": 0,
    "cancelled": 0,
    "avg_duration_ms": 0,
    "by_node_type": [],
}

_TENANTS_USERS = {
    "tenant_growth": [{"ts": "2026-06-03T10:00:00Z", "count": 1}],
    "user_growth": [{"ts": "2026-06-03T10:00:00Z", "count": 2}],
    "top_active_tenants": [],
}

_PATHS = (
    "/api/v1/screen/overview?range=24h",
    "/api/v1/screen/ai-calls?range=24h&granularity=hour",
    "/api/v1/screen/knowledge?range=24h",
    "/api/v1/screen/workflows?range=24h",
    "/api/v1/screen/tenants-users?range=24h",
)


@pytest.fixture
def client_with_db():
    """SQLite in-memory DB with AggregateService mocked + 两个用户。"""
    # StaticPool + check_same_thread=False lets FastAPI's worker thread reuse
    # the same in-memory connection that the fixture created in the main thread.
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    # 只建**用得到**的两张表:tenants / users(鉴权要查 users)。
    #
    # 为什么不 create_all 全部表:
    # 1. ``AggregateService`` 整个被 mock 掉了,其余表根本用不到;
    # 2. 全量 create_all 在 SQLite 上会炸 —— ``roles`` 和 ``skills`` 两张表
    #    都声明了一个**同名**索引 ``Index("name", ...)``(MySQL 的索引名是
    #    表内唯一的所以没事,SQLite 的索引名是**全库唯一**的 → 建第二个
    #    就报 "index name already exists")。这是本仓库一个已知的、
    #    与本测试无关的模型层缺陷,这里不去碰它(改了要动 MySQL 的
    #    DDL),只缩小建表范围绕开。
    from lumen_models.tenant import Tenant
    from lumen_models.user import User
    Base.metadata.create_all(
        bind=engine, tables=[Tenant.__table__, User.__table__]
    )
    SessionLocal = sessionmaker(bind=engine)

    # 造两个用户:平台管理员(superuser)+ 普通租户用户。
    db = SessionLocal()
    try:
        db.add(Tenant(id=1, name="Default Tenant", code="default"))
        db.add(User(
            username="screen_admin",
            email="screen_admin@test.local",
            hashed_password="x",
            tenant_id=1,
            is_active=True,
            is_superuser=True,
        ))
        db.add(User(
            username="screen_plain",
            email="screen_plain@test.local",
            hashed_password="x",
            tenant_id=1,
            is_active=True,
            is_superuser=False,
        ))
        db.commit()
    finally:
        db.close()

    def _override_get_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_get_db

    # Patch the AggregateService symbol that screen.py actually references.
    # The endpoint does `from lumen_services.aggregate_service import AggregateService`
    # at module load, so we must patch the bound name in screen.py's namespace.
    with patch("lumen_api.v1.screen.AggregateService") as MockSvc:
        instance = MagicMock()
        instance.overview.return_value = dict(_OVERVIEW)
        instance.ai_calls_series.return_value = dict(_AI_CALLS)
        instance.knowledge_summary.return_value = dict(_KNOWLEDGE)
        instance.workflow_summary.return_value = dict(_WORKFLOWS)
        instance.tenant_user_growth.return_value = dict(_TENANTS_USERS)
        MockSvc.return_value = instance
        # range_to_window is a static method on the real class. Pydantic's
        # Literal validation rejects invalid values before the endpoint body
        # runs, so the mock just needs to return *some* timedelta.
        MockSvc.range_to_window.return_value = timedelta(hours=24)

        # Use the no-context-manager form so FastAPI's startup_event /
        # shutdown_event are NOT fired. The workflow scheduler started in
        # startup_event has no associated event loop at TestClient teardown
        # and would otherwise raise "Event loop is closed" errors during
        # fixture teardown for every test. The screen endpoints do not
        # depend on the scheduler.
        c = TestClient(app)
        yield c

    app.dependency_overrides.clear()


def _token(username: str) -> str:
    """签一个能通过 ``get_current_user`` 验签的 access token。"""
    from lumen_core.security import create_access_token

    return create_access_token(data={"sub": username})


def _admin_headers() -> dict:
    return {"Authorization": f"Bearer {_token('screen_admin')}"}


def _plain_headers() -> dict:
    return {"Authorization": f"Bearer {_token('screen_plain')}"}


# ---------------------------------------------------------------------------
# 鉴权闸门(2026-12-22 新增)
# ---------------------------------------------------------------------------

def test_screen_endpoints_require_auth(client_with_db):
    """匿名请求 → 401(不能再匿名看跨租户运营数据)。"""
    c = client_with_db
    for path in _PATHS:
        r = c.get(path)
        assert r.status_code == 401, f"{path} -> {r.status_code} {r.text}"


def test_screen_endpoints_reject_non_admin(client_with_db):
    """已登录但不是 superuser → 403。"""
    c = client_with_db
    for path in _PATHS:
        r = c.get(path, headers=_plain_headers())
        assert r.status_code == 403, f"{path} -> {r.status_code} {r.text}"


def test_screen_endpoints_allow_admin(client_with_db):
    """平台管理员(superuser)→ 200 + 正常信封。"""
    c = client_with_db
    for path in _PATHS:
        r = c.get(path, headers=_admin_headers())
        assert r.status_code == 200, f"{path} -> {r.status_code} {r.text}"
        assert r.json()["code"] == 200


# ---------------------------------------------------------------------------
# 原有行为(改为带 admin token)
# ---------------------------------------------------------------------------

def test_overview_returns_data(client_with_db):
    """superuser 拿到正常信封 + 模拟数据。"""
    c = client_with_db
    r = c.get("/api/v1/screen/overview?range=24h", headers=_admin_headers())
    assert r.status_code == 200
    body = r.json()
    assert body["code"] == 200
    data = body["data"]
    assert data["range"] == "24h"
    # values come from the mock, not the real DB
    assert data["total_tenants"] == 1
    assert data["ai_error_rate"] == 0.0
    assert "audit" in data["data_source_note"]


def test_overview_invalid_range_returns_422(client_with_db):
    c = client_with_db
    r = c.get("/api/v1/screen/overview?range=99h", headers=_admin_headers())
    # Pydantic Literal validation failure -> 422
    assert r.status_code in (400, 422)
