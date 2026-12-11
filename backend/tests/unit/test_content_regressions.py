"""M1 ContentItem 回归测试: 修复 5 个阻断缺陷 + 补齐关键行为锁定。

对应修复:
  1. transition 不能直接到 scheduled(必须走 /review 审批通道)
  2. 已排期内容不允许清空排期(否则永久卡死, 任何路径都发不出去)
  3. create 时区归一(带时区的 scheduled_at 不再被静默丢掉 tzinfo)
  4. 权限同时看源状态(普通编辑不能撤销审批 / 打断发布)
  5. PATCH title=null 不再 500(归一成空字符串)

外加: 多轮审批留痕必须累积(防止有人改成原地 mutate 丢数据)。
"""
from __future__ import annotations

import itertools
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from lumen_core.database import SessionLocal, create_tables
from lumen_core.security import create_access_token, get_password_hash
from lumen_main import app
from lumen_models.content import ContentArtifact, ContentItem
from lumen_models.tenant import Tenant
from lumen_models.user import User

create_tables()

_TEST_TENANT_CODE = "t-content-reg-test"
_TEST_USER_NAME = "u-content-reg-test"
_counter = itertools.count(1)
BASE = "/api/v1/content-items/"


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
            name="content reg test",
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
        email=f"content-reg-{n}@test.local",
        hashed_password=get_password_hash("x"),
        full_name="管理员" if is_superuser else "普通编辑",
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
    token = create_access_token(
        data={"sub": user.username, "user_id": user.id, "tenant_id": user.tenant_id},
        expires_delta=timedelta(hours=1),
    )
    return {"Authorization": f"Bearer {token}"}


def _create(client, headers, title="待审批内容") -> int:
    resp = client.post(
        BASE,
        headers=headers,
        json={"title": title, "content_type": "article", "source": "manual"},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]["id"]


def _to_review(client, headers, item_id: int) -> None:
    resp = client.post(
        f"{BASE}{item_id}/transition", headers=headers, json={"to_status": "review"}
    )
    assert resp.status_code == 200, resp.text


def _approve(client, headers, item_id: int, scheduled_at: str | None = None) -> None:
    payload: dict = {"decision": "approve", "comment": "通过"}
    if scheduled_at is not None:
        payload["scheduled_at"] = scheduled_at
    resp = client.post(f"{BASE}{item_id}/review", headers=headers, json=payload)
    assert resp.status_code == 200, resp.text


def _reload_item(db, item_id: int) -> ContentItem | None:
    # 写入发生在 TestClient 的另一个 session 里。MySQL 默认 REPEATABLE READ,
    # 本 session 还停在旧快照上, 必须先结束当前事务才能看到新状态。
    db.rollback()
    db.expire_all()
    return db.query(ContentItem).filter(ContentItem.id == item_id).first()


# ---------------------------------------------------------------------------
# 1. transition 不能绕过审批直接到 scheduled
# ---------------------------------------------------------------------------

def test_transition_cannot_reach_scheduled_directly(db):
    """普通 transition 走到 scheduled 会被 409 拒绝(审批是唯一入口)。"""
    t, admin = _seed(db)
    headers = _bearer(admin)
    client = TestClient(app)

    item_id = _create(client, headers)
    _to_review(client, headers, item_id)

    resp = client.post(
        f"{BASE}{item_id}/transition",
        headers=headers,
        json={"to_status": "scheduled"},
    )
    assert resp.status_code == 409, resp.text

    # 状态没被改, 审批痕迹也没被写脏
    detail = client.get(f"{BASE}{item_id}", headers=headers).json()["data"]
    assert detail["status"] == "review"
    assert detail["review_history"] == []


def test_review_approve_still_reaches_scheduled(db):
    """审批通道不受上一条限制影响(防"修过头"回归)。"""
    t, admin = _seed(db)
    headers = _bearer(admin)
    client = TestClient(app)

    item_id = _create(client, headers)
    _to_review(client, headers, item_id)
    _approve(client, headers, item_id)

    detail = client.get(f"{BASE}{item_id}", headers=headers).json()["data"]
    assert detail["status"] == "scheduled"
    assert len(detail["review_history"]) == 1
    assert detail["review_history"][0]["decision"] == "approve"


# ---------------------------------------------------------------------------
# 2. 已排期内容不允许清空排期
# ---------------------------------------------------------------------------

def test_scheduled_item_cannot_clear_scheduled_at(db):
    """清空排期会让内容既没作业也捞不回来, 永久卡死 —— 必须拒绝。"""
    t, admin = _seed(db)
    headers = _bearer(admin)
    client = TestClient(app)

    item_id = _create(client, headers)
    _to_review(client, headers, item_id)
    _approve(client, headers, item_id)

    resp = client.patch(
        f"{BASE}{item_id}", headers=headers, json={"scheduled_at": None}
    )
    assert resp.status_code == 400, resp.text

    detail = client.get(f"{BASE}{item_id}", headers=headers).json()["data"]
    assert detail["status"] == "scheduled"
    assert detail["scheduled_at"] is not None


# ---------------------------------------------------------------------------
# 3. create 的时区归一
# ---------------------------------------------------------------------------

def test_create_normalizes_tz_aware_scheduled_at(db):
    """带时区的 scheduled_at 必须换算成本地 naive, 不能直接丢 tzinfo。"""
    t, admin = _seed(db)
    headers = _bearer(admin)
    client = TestClient(app)

    sent = "2026-12-20T10:00:00+00:00"
    resp = client.post(
        BASE,
        headers=headers,
        json={
            "title": "带时区的排期",
            "content_type": "article",
            "source": "manual",
            "scheduled_at": sent,
        },
    )
    assert resp.status_code == 201, resp.text

    expected = datetime.fromisoformat(sent).astimezone().replace(tzinfo=None)
    saved = _reload_item(db, resp.json()["data"]["id"])
    assert saved is not None
    assert saved.scheduled_at == expected
    # 没归一时会退化成 UTC 墙钟 10:00, 本地时区偏移非 0 时两者不相等
    assert saved.scheduled_at != datetime(2026, 12, 20, 10, 0)


def test_update_normalizes_tz_aware_scheduled_at(db):
    """PATCH 路径同样归一(回归: 两条路径行为必须一致)。"""
    t, admin = _seed(db)
    headers = _bearer(admin)
    client = TestClient(app)

    item_id = _create(client, headers)
    sent = "2026-12-20T10:00:00+00:00"
    resp = client.patch(
        f"{BASE}{item_id}", headers=headers, json={"scheduled_at": sent}
    )
    assert resp.status_code == 200, resp.text

    expected = datetime.fromisoformat(sent).astimezone().replace(tzinfo=None)
    saved = _reload_item(db, item_id)
    assert saved is not None
    assert saved.scheduled_at == expected


# ---------------------------------------------------------------------------
# 4. 权限同时看源状态
# ---------------------------------------------------------------------------

def test_non_admin_cannot_undo_approved_schedule(db):
    """普通编辑不能撤销管理员审批过的排期, 也不能打断发布。"""
    tenant, admin = _seed(db)
    _tenant2, editor = _seed(db, tenant=tenant, is_superuser=False)
    admin_headers = _bearer(admin)
    editor_headers = _bearer(editor)
    client = TestClient(app)

    item_id = _create(client, admin_headers)
    _to_review(client, admin_headers, item_id)
    _approve(client, admin_headers, item_id)

    # 源状态 scheduled → 目标 draft: 撤销审批, 普通编辑应被拒
    resp = client.post(
        f"{BASE}{item_id}/transition",
        headers=editor_headers,
        json={"to_status": "draft"},
    )
    assert resp.status_code == 403, resp.text

    # 源状态 publishing → 目标 failed: 掐断发布, 普通编辑应被拒
    client.post(
        f"{BASE}{item_id}/transition",
        headers=admin_headers,
        json={"to_status": "publishing"},
    )
    resp = client.post(
        f"{BASE}{item_id}/transition",
        headers=editor_headers,
        json={"to_status": "failed", "error_message": "手动打断"},
    )
    assert resp.status_code == 403, resp.text


def test_non_admin_can_still_submit_for_review(db):
    """权限收紧不能误伤: 普通编辑提交审核仍然放行。"""
    tenant, admin = _seed(db)
    _tenant2, editor = _seed(db, tenant=tenant, is_superuser=False)
    editor_headers = _bearer(editor)
    client = TestClient(app)

    item_id = _create(client, editor_headers)
    _to_review(client, editor_headers, item_id)

    detail = client.get(f"{BASE}{item_id}", headers=editor_headers).json()["data"]
    assert detail["status"] == "review"


# ---------------------------------------------------------------------------
# 5. PATCH title=null 不再 500
# ---------------------------------------------------------------------------

def test_patch_title_null_is_normalized_not_500(db):
    """title 在库里 NOT NULL, 显式 null 以前会炸 IntegrityError(500)。"""
    t, admin = _seed(db)
    headers = _bearer(admin)
    client = TestClient(app)

    item_id = _create(client, headers, title="原标题")
    resp = client.patch(f"{BASE}{item_id}", headers=headers, json={"title": None})
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["title"] == ""


# ---------------------------------------------------------------------------
# 6. 多轮审批留痕必须累积
# ---------------------------------------------------------------------------

def test_review_history_accumulates_across_rounds(db):
    """reject → review → approve 两轮, review_history 长度应为 2。

    review_history 是 JSON 列, 整体赋值 + flag_modified 才写回; 改成
    ``item.review_history.append(...)`` 原地 mutate 会静默丢数据。
    """
    t, admin = _seed(db)
    headers = _bearer(admin)
    client = TestClient(app)

    item_id = _create(client, headers)
    _to_review(client, headers, item_id)

    resp = client.post(
        f"{BASE}{item_id}/review",
        headers=headers,
        json={"decision": "reject", "comment": "重写"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["status"] == "draft"

    _to_review(client, headers, item_id)
    _approve(client, headers, item_id)

    detail = client.get(f"{BASE}{item_id}", headers=headers).json()["data"]
    history = detail["review_history"]
    assert len(history) == 2, history
    assert history[0]["decision"] == "reject"
    assert history[0]["to_status"] == "draft"
    assert history[1]["decision"] == "approve"
    assert history[1]["to_status"] == "scheduled"


# ---------------------------------------------------------------------------
# 7. LIKE 通配符转义
# ---------------------------------------------------------------------------

def test_search_treats_percent_as_literal(db):
    """搜 "100%" 不应该匹配全部行。"""
    t, admin = _seed(db)
    headers = _bearer(admin)
    client = TestClient(app)

    _create(client, headers, title="折扣 100%")
    _create(client, headers, title="无关内容")

    resp = client.get(BASE, headers=headers, params={"q": "100%"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 1, body
    assert body["data"][0]["title"] == "折扣 100%"
