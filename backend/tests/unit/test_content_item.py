"""M1: ContentItem 模型 / 状态机 / 最小 API 的回归测试.

覆盖:
  - 创建 / 列表 / 详情(含产物)
  - 正常审批链路 draft → review → scheduled → publishing → published
  - 打回必须有意见, 且回到 draft 并留痕
  - 非法迁移(409) / 失败必须带 error_message(400)
  - 跨租户 404(IDOR)
"""
from __future__ import annotations

import itertools

import pytest
from fastapi.testclient import TestClient

from lumen_core.database import SessionLocal, create_tables
from lumen_core.security import create_access_token, get_password_hash
from lumen_main import app
from lumen_models.content import ContentArtifact, ContentItem
from lumen_models.tenant import Tenant
from lumen_models.user import User

create_tables()

_TEST_TENANT_CODE = "t-content-api-test"
_TEST_USER_NAME = "u-content-api-test"
_counter = itertools.count(1)


def _next_id() -> int:
    return next(_counter)


@pytest.fixture
def db():
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    s = SessionLocal()
    try:
        tenant_ids_q = s.query(Tenant.id).filter(
            Tenant.code.like(f"{_TEST_TENANT_CODE}%")
        )
        s.query(ContentArtifact).filter(
            ContentArtifact.tenant_id.in_(tenant_ids_q.subquery())
        ).delete(synchronize_session=False)
        s.query(ContentItem).filter(
            ContentItem.tenant_id.in_(tenant_ids_q.subquery())
        ).delete(synchronize_session=False)
        s.query(User).filter(User.username.like(f"{_TEST_USER_NAME}%")).delete(
            synchronize_session=False
        )
        s.query(Tenant).filter(Tenant.code.like(f"{_TEST_TENANT_CODE}%")).delete(
            synchronize_session=False
        )
        s.commit()
    except Exception:
        s.rollback()
    finally:
        s.close()


def _seed(
    db, *, tenant: Tenant | None = None, is_superuser: bool = True
) -> tuple[Tenant, User]:
    if tenant is None:
        t = Tenant(
            name="content api test",
            code=f"{_TEST_TENANT_CODE}-{_next_id()}",
            status=True,
            max_users=10,
        )
        db.add(t)
        db.flush()
    else:
        t = tenant
    n = _next_id()
    u = User(
        username=f"{_TEST_USER_NAME}-{n}",
        email=f"content-api-{n}@test.local",
        hashed_password=get_password_hash("x"),
        full_name="内容编辑" if is_superuser else "普通编辑",
        is_active=True,
        is_superuser=is_superuser,
        tenant_id=t.id,
    )
    db.add(u)
    db.commit()
    db.refresh(t)
    db.refresh(u)
    return t, u


def _bearer(user: User) -> dict:
    from datetime import timedelta

    token = create_access_token(
        data={"sub": user.username, "user_id": user.id, "tenant_id": user.tenant_id},
        expires_delta=timedelta(hours=1),
    )
    return {"Authorization": f"Bearer {token}"}


BASE = "/api/v1/content-items/"


def test_create_list_and_detail(db):
    t, u = _seed(db)
    headers = _bearer(u)
    client = TestClient(app)

    resp = client.post(
        BASE,
        headers=headers,
        json={
            "title": "双十一选题",
            "topic": "家居好物",
            "content_type": "article",
            "body_markdown": "# 初稿",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["code"] == 200
    item = body["data"]
    assert item["status"] == "draft"
    assert item["topic"] == "家居好物"
    item_id = item["id"]

    listing = client.get(BASE, headers=headers, params={"status": "draft"})
    assert listing.status_code == 200
    page = listing.json()
    assert page["total"] == 1
    assert page["data"][0]["id"] == item_id

    detail = client.get(f"{BASE}{item_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["data"]["body_markdown"] == "# 初稿"
    assert detail.json()["data"]["artifacts"] == []


def test_approve_path_to_published(db):
    _, u = _seed(db)
    headers = _bearer(u)
    client = TestClient(app)

    item_id = client.post(BASE, headers=headers, json={"title": "待审内容"}).json()[
        "data"
    ]["id"]

    assert client.post(
        f"{BASE}{item_id}/transition", headers=headers, json={"to_status": "review"}
    ).status_code == 200

    reviewed = client.post(
        f"{BASE}{item_id}/review", headers=headers, json={"decision": "approve"}
    )
    assert reviewed.status_code == 200
    data = reviewed.json()["data"]
    assert data["status"] == "scheduled"
    assert data["scheduled_at"] is not None
    assert data["reviewer_id"] == u.id
    assert data["reviewer_name"] == "内容编辑"
    assert len(data["review_history"]) == 1
    assert data["review_history"][0]["decision"] == "approve"
    assert data["review_history"][0]["to_status"] == "scheduled"

    for target, expect in (("publishing", "publishing"), ("published", "published")):
        resp = client.post(
            f"{BASE}{item_id}/transition",
            headers=headers,
            json={"to_status": target},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["status"] == expect

    # 终态: 再迁移一律 409
    blocked = client.post(
        f"{BASE}{item_id}/transition", headers=headers, json={"to_status": "draft"}
    )
    assert blocked.status_code == 409


def test_reject_requires_comment_and_returns_to_draft(db):
    _, u = _seed(db)
    headers = _bearer(u)
    client = TestClient(app)

    item_id = client.post(BASE, headers=headers, json={"title": "要打回"}).json()[
        "data"
    ]["id"]
    client.post(
        f"{BASE}{item_id}/transition", headers=headers, json={"to_status": "review"}
    )

    missing = client.post(
        f"{BASE}{item_id}/review", headers=headers, json={"decision": "reject"}
    )
    assert missing.status_code == 400
    assert "意见" in missing.json()["detail"]

    rejected = client.post(
        f"{BASE}{item_id}/review",
        headers=headers,
        json={"decision": "reject", "comment": "标题太夸张"},
    )
    assert rejected.status_code == 200
    data = rejected.json()["data"]
    assert data["status"] == "draft"
    assert data["scheduled_at"] is None
    assert data["review_comment"] == "标题太夸张"
    assert data["review_history"][0]["decision"] == "reject"


def test_invalid_transition_and_failed_requires_reason(db):
    _, u = _seed(db)
    headers = _bearer(u)
    client = TestClient(app)

    item_id = client.post(BASE, headers=headers, json={"title": "状态机"}).json()[
        "data"
    ]["id"]

    # draft → published 不允许
    resp = client.post(
        f"{BASE}{item_id}/transition", headers=headers, json={"to_status": "published"}
    )
    assert resp.status_code == 409

    client.post(
        f"{BASE}{item_id}/transition", headers=headers, json={"to_status": "generating"}
    )
    no_reason = client.post(
        f"{BASE}{item_id}/transition", headers=headers, json={"to_status": "failed"}
    )
    assert no_reason.status_code == 400

    failed = client.post(
        f"{BASE}{item_id}/transition",
        headers=headers,
        json={"to_status": "failed", "error_message": "配图生成超时"},
    )
    assert failed.status_code == 200
    assert failed.json()["data"]["status"] == "failed"
    assert failed.json()["data"]["error_message"] == "配图生成超时"


def test_review_requires_admin(db):
    """普通同租户用户不能审批, 也不能用 transition 绕过审批。"""
    t, admin = _seed(db)
    _, editor = _seed(db, tenant=t, is_superuser=False)
    client = TestClient(app)

    item_id = client.post(
        BASE, headers=_bearer(editor), json={"title": "待审内容"}
    ).json()["data"]["id"]
    assert (
        client.post(
            f"{BASE}{item_id}/transition",
            headers=_bearer(editor),
            json={"to_status": "review"},
        ).status_code
        == 200
    )

    denied = client.post(
        f"{BASE}{item_id}/review",
        headers=_bearer(editor),
        json={"decision": "approve"},
    )
    assert denied.status_code == 403

    # 绕过审批直接排期 / 自己推进发布 同样被拒
    for target in ("scheduled", "publishing", "published"):
        bypass = client.post(
            f"{BASE}{item_id}/transition",
            headers=_bearer(editor),
            json={"to_status": target},
        )
        assert bypass.status_code == 403, target

    # 有权限: 审批通过 + 留痕完整
    approved = client.post(
        f"{BASE}{item_id}/review",
        headers=_bearer(admin),
        json={"decision": "approve", "comment": "可以发"},
    )
    assert approved.status_code == 200
    data = approved.json()["data"]
    assert data["status"] == "scheduled"
    assert data["reviewer_id"] == admin.id
    assert data["reviewer_name"] == "内容编辑"
    assert data["review_comment"] == "可以发"
    assert data["reviewed_at"] is not None
    assert data["review_history"][0]["reviewer_id"] == admin.id
    assert data["review_history"][0]["comment"] == "可以发"
    assert data["review_history"][0]["at"]


def test_cross_tenant_review_is_404(db):
    """跨租户审批一律 404(即便对方是超级用户, 也不泄露存在性)。"""
    _, owner = _seed(db)
    _, other = _seed(db)
    client = TestClient(app)

    item_id = client.post(
        BASE, headers=_bearer(owner), json={"title": "别家内容"}
    ).json()["data"]["id"]
    client.post(
        f"{BASE}{item_id}/transition",
        headers=_bearer(owner),
        json={"to_status": "review"},
    )

    resp = client.post(
        f"{BASE}{item_id}/review",
        headers=_bearer(other),
        json={"decision": "approve"},
    )
    assert resp.status_code == 404


def test_cross_tenant_is_404(db):
    _, owner = _seed(db)
    _, other = _seed(db)
    client = TestClient(app)

    item_id = client.post(
        BASE, headers=_bearer(owner), json={"title": "私有内容"}
    ).json()["data"]["id"]

    assert client.get(f"{BASE}{item_id}", headers=_bearer(other)).status_code == 404
    assert (
        client.patch(
            f"{BASE}{item_id}", headers=_bearer(other), json={"title": "越权"}
        ).status_code
        == 404
    )


def test_artifact_is_returned_in_detail(db):
    _, u = _seed(db)
    headers = _bearer(u)
    client = TestClient(app)

    item_id = client.post(BASE, headers=headers, json={"title": "带配图"}).json()[
        "data"
    ]["id"]

    resp = client.post(
        f"{BASE}{item_id}/artifacts",
        headers=headers,
        json={"kind": "image", "ref_id": 42, "url": "/static/img/42.png"},
    )
    assert resp.status_code == 201
    assert resp.json()["data"]["kind"] == "image"

    detail = client.get(f"{BASE}{item_id}", headers=headers)
    artifacts = detail.json()["data"]["artifacts"]
    assert len(artifacts) == 1
    assert artifacts[0]["ref_id"] == 42
    assert artifacts[0]["url"] == "/static/img/42.png"
