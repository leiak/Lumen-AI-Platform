"""ContentItem 排期发布: 到点触发 / 重启重放 / 防重复触发.

注意: 需要 ``RATE_LIMIT_ENABLED=false`` 跑 —— RateLimitMiddleware 在
Redis(localhost:26380) 不可达时 fail-closed, 会把请求全变成 503。
本文件大部分是 service/scheduler 级测试不经过 HTTP, 但同目录的 API
测试需要该环境变量。
"""
from __future__ import annotations

import asyncio
import itertools
from datetime import datetime, timedelta

import pytest

from lumen_core.database import SessionLocal, create_tables
from lumen_core.security import get_password_hash
from lumen_models.content import ContentItem
from lumen_models.tenant import Tenant
from lumen_models.user import User
from lumen_schemas.content import ContentReviewIn
from lumen_services import content_scheduler as cs
from lumen_services import content_service

create_tables()

_TEST_TENANT_CODE = "t-content-sched-test"
_TEST_USER_NAME = "u-content-sched-test"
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


def _seed(db) -> tuple[Tenant, User]:
    t = Tenant(
        name="content sched test",
        code=f"{_TEST_TENANT_CODE}-{_next_id()}",
        status=True,
        max_users=10,
    )
    db.add(t)
    db.flush()
    n = _next_id()
    u = User(
        username=f"{_TEST_USER_NAME}-{n}",
        email=f"content-sched-{n}@test.local",
        hashed_password=get_password_hash("x"),
        full_name="审核人",
        is_active=True,
        is_superuser=True,
        tenant_id=t.id,
    )
    db.add(u)
    db.commit()
    db.refresh(t)
    db.refresh(u)
    return t, u


def _make_item(
    db,
    *,
    status: str = "scheduled",
    scheduled_at: datetime | None = None,
    tenant: Tenant | None = None,
    user: User | None = None,
    title: str = "排期内容",
) -> ContentItem:
    if tenant is None or user is None:
        tenant, user = _seed(db)
    item = ContentItem(
        tenant_id=tenant.id,
        user_id=user.id,
        title=title,
        content_type="article",
        source="manual",
        status=status,
        scheduled_at=scheduled_at,
        review_history=[],
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def _reload(db, item_id: int) -> ContentItem:
    # 作业在自己的 session 里改了行。MySQL 默认 REPEATABLE READ, 测试
    # session 还停在旧快照上, 必须先结束当前事务才能看到新状态。
    db.rollback()
    db.expire_all()
    return db.query(ContentItem).filter(ContentItem.id == item_id).first()


class _FakeScheduler:
    """只记录 add_job 的最小 scheduler, 用来观察作业注册/重放。"""

    def __init__(self) -> None:
        self.jobs: dict[str, dict] = {}

    def add_job(self, func, trigger=None, args=None, id=None, **kwargs):
        self.jobs[id] = {"func": func, "trigger": trigger, "args": args}

    def get_job(self, job_id):
        return self.jobs.get(job_id)

    def remove_job(self, job_id):
        self.jobs.pop(job_id, None)


# ---------------------------------------------------------------------------
# 到点触发
# ---------------------------------------------------------------------------

def test_due_item_publishes(db, monkeypatch):
    item = _make_item(db, scheduled_at=datetime.now() - timedelta(minutes=1))
    calls: list[int] = []

    async def fake_dispatch(_db, it):
        calls.append(it.id)
        return "published", None

    monkeypatch.setattr(cs, "_dispatch_publish", fake_dispatch)

    asyncio.run(cs.run_content_publish_job(item.id))

    saved = _reload(db, item.id)
    assert calls == [item.id]
    assert saved.status == "published"
    assert saved.published_at is not None
    assert saved.error_message is None


def test_due_item_failure_marks_failed_with_reason(db, monkeypatch):
    item = _make_item(db, scheduled_at=datetime.now() - timedelta(minutes=1))

    async def fake_dispatch(_db, it):
        return "failed", "微信接口超时"

    monkeypatch.setattr(cs, "_dispatch_publish", fake_dispatch)

    asyncio.run(cs.run_content_publish_job(item.id))

    saved = _reload(db, item.id)
    assert saved.status == "failed"
    assert saved.error_message == "微信接口超时"


def test_dispatch_without_wx_binding_fails_with_clear_reason(db):
    """没绑定公众号草稿/账号时走真实 dispatch: 失败并给出可操作原因。"""
    item = _make_item(db, scheduled_at=datetime.now() - timedelta(minutes=1))

    asyncio.run(cs.run_content_publish_job(item.id))

    saved = _reload(db, item.id)
    assert saved.status == "failed"
    assert "未绑定公众号草稿或账号" in (saved.error_message or "")


def test_published_or_cancelled_not_retriggered(db, monkeypatch):
    published = _make_item(
        db, status="published", scheduled_at=datetime.now() - timedelta(minutes=1)
    )
    cancelled = _make_item(
        db, status="draft", scheduled_at=datetime.now() - timedelta(minutes=1)
    )
    calls: list[int] = []

    async def fake_dispatch(_db, it):
        calls.append(it.id)
        return "published", None

    monkeypatch.setattr(cs, "_dispatch_publish", fake_dispatch)

    asyncio.run(cs.run_content_publish_job(published.id))
    asyncio.run(cs.run_content_publish_job(cancelled.id))

    assert calls == []
    assert _reload(db, published.id).status == "published"
    assert _reload(db, cancelled.id).status == "draft"


def test_early_fire_reschedules_without_publishing(db, monkeypatch):
    fake = _FakeScheduler()
    monkeypatch.setattr(cs, "get_scheduler", lambda: fake)
    item = _make_item(db, scheduled_at=datetime.now() + timedelta(hours=2))
    calls: list[int] = []

    async def fake_dispatch(_db, it):
        calls.append(it.id)
        return "published", None

    monkeypatch.setattr(cs, "_dispatch_publish", fake_dispatch)

    asyncio.run(cs.run_content_publish_job(item.id))

    assert calls == []
    assert _reload(db, item.id).status == "scheduled"
    assert cs.job_id(item.id) in fake.jobs


# ---------------------------------------------------------------------------
# 重启重放
# ---------------------------------------------------------------------------

def test_reload_replays_only_scheduled_items(db):
    # MySQL DATETIME 只到秒, 排期时间本身就按秒给, 便于断言重放精度。
    future = (datetime.now() + timedelta(hours=1)).replace(microsecond=0)
    scheduled = _make_item(db, scheduled_at=future)
    published = _make_item(db, status="published", scheduled_at=future)
    cancelled = _make_item(db, status="draft", scheduled_at=future)

    first = _FakeScheduler()
    count = cs.reload_content_publish_jobs(db, scheduler=first)

    assert count >= 1
    assert cs.job_id(scheduled.id) in first.jobs
    assert cs.job_id(published.id) not in first.jobs
    assert cs.job_id(cancelled.id) not in first.jobs
    # 重放到原排期时间, 既不提前也不重新计一次
    job = first.jobs[cs.job_id(scheduled.id)]
    assert job["trigger"].run_date.replace(tzinfo=None) == future
    assert job["args"] == [scheduled.id]

    # 模拟进程重启: 内存 job store 全空, 再重放一次仍然能挂上
    second = _FakeScheduler()
    count2 = cs.reload_content_publish_jobs(db, scheduler=second)
    assert count2 >= 1
    assert cs.job_id(scheduled.id) in second.jobs


def test_reload_replays_expired_schedule_immediately(db):
    """已过期的排期在重启重放时必须立刻补跑, 不能被静默跳过。

    进程停机期间到点的内容, 重启后若不补跑就永远发不出去。
    """
    fake = _FakeScheduler()
    expired = _make_item(db, scheduled_at=datetime.now() - timedelta(hours=2))

    count = cs.reload_content_publish_jobs(db, scheduler=fake)

    assert count >= 1
    job = fake.jobs[cs.job_id(expired.id)]
    run_date = job["trigger"].run_date.replace(tzinfo=None)
    now = datetime.now()
    # 过期排期被挂到"当前 + 容差", 即立刻补跑
    assert now <= run_date <= now + timedelta(seconds=5)


def test_workflow_reload_schedules_also_replays_content_jobs(db, monkeypatch):
    """reload_schedules() 除了工作流计划, 也要重放 ContentItem 排期。"""
    import lumen_services.workflow_scheduler as ws

    fake = _FakeScheduler()
    monkeypatch.setattr(ws, "get_scheduler", lambda: fake)
    item = _make_item(db, scheduled_at=datetime.now() + timedelta(hours=1))

    service = ws.WorkflowSchedulerService()
    assert service.scheduler is fake
    service.reload_schedules(db)

    assert cs.job_id(item.id) in fake.jobs


# ---------------------------------------------------------------------------
# 审批 / 撤回 状态联动
# ---------------------------------------------------------------------------

def test_approve_registers_job_and_withdraw_cancels_it(db, monkeypatch):
    fake = _FakeScheduler()
    monkeypatch.setattr(cs, "get_scheduler", lambda: fake)

    tenant, reviewer = _seed(db)
    item = _make_item(db, status="review", tenant=tenant, user=reviewer)

    content_service.review(
        db,
        item,
        ContentReviewIn(
            decision="approve",
            comment="通过",
            scheduled_at=datetime.now() + timedelta(hours=1),
        ),
        reviewer,
    )
    assert item.status == "scheduled"
    assert cs.job_id(item.id) in fake.jobs

    content_service.transition(db, item, "draft", from_status="scheduled")
    assert cs.job_id(item.id) not in fake.jobs
