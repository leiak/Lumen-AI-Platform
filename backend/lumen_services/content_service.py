"""ContentItem 服务层: 状态机 + 最小 CRUD.

状态机(单一事实来源, 路由与测试都调这里):

    draft ──► generating ──► review ──► scheduled ──► publishing ──► published
      ▲          │  ▲          │           │            │
      └──────────┘  └──────────┘           └────────────► failed
                      (打回)                (发布失败)

- 每个迁移都记录 from/to; 审批另记 review_history(追加式)。
- ``published`` 是终态; 想复刻内容请新建一条, 不原地回到 draft(避免已发布
  内容与线上文章失联)。
- ``failed`` 可回到 draft(重新编辑) / generating(直接重试) / review(重审)。
"""
from datetime import datetime
import logging
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from lumen_models.content import ContentItem, ContentArtifact
from lumen_models.user import User
from lumen_schemas.content import (
    ContentArtifactIn,
    ContentItemCreate,
    ContentItemUpdate,
    ContentReviewIn,
)

logger = logging.getLogger(__name__)

ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "draft": {"generating", "review"},
    "generating": {"draft", "review", "failed"},
    # review → scheduled 只能走 review()(审批通过), 不允许普通 transition 绕过审批。
    "review": {"draft", "scheduled", "failed"},
    # scheduled → review 表示"撤回重审"; → draft 表示"撤销排期重新编辑"。
    "scheduled": {"draft", "review", "publishing", "failed"},
    "publishing": {"published", "failed"},
    "published": set(),
    "failed": {"draft", "generating", "review"},
}

# 正文可编辑的状态; publishing/published/scheduled 只允许改排期(见 update_item)。
EDITABLE_BODY_STATUSES = {"draft", "generating", "review", "failed"}
EDITABLE_SCHEDULE_STATUSES = {"draft", "review", "scheduled"}


class ContentError(Exception):
    """业务错误, 路由层转 400。"""

    status_code = 400


class InvalidTransition(ContentError):
    """状态迁移非法, 路由层转 409。"""

    status_code = 409


def _now() -> datetime:
    # 与现有表一致: MySQL DATETIME 存 naive 时间。
    return datetime.now()


def _naive(dt: Optional[datetime]) -> Optional[datetime]:
    """把前端可能带时区的 datetime 统一成 naive 本地时间。

    API 层收到 ``2026-11-14T10:00:00Z`` 时 pydantic 给的是 tz-aware,
    直接和 ``datetime.now()`` 比较会 TypeError, 入库也会带上无意义的
    offset。列本身是 naive DATETIME, 统一在这里剥掉时区。
    """
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


def _schedule_publish(item: ContentItem) -> None:
    """审批通过后排期发布作业。失败不回滚审批(已提交), 由启动重放兜底。"""
    try:
        from lumen_services.content_scheduler import schedule_publish

        schedule_publish(item)
    except Exception:  # noqa: BLE001
        logger.exception("schedule publish job failed for content %s", item.id)


def _cancel_publish(content_id: int) -> None:
    try:
        from lumen_services.content_scheduler import cancel_publish

        cancel_publish(content_id)
    except Exception:  # noqa: BLE001
        logger.exception("cancel publish job failed for content %s", content_id)


def can_transition(current: str, target: str) -> bool:
    return target in ALLOWED_TRANSITIONS.get(current, set())


def get_item(db: Session, item_id: int, tenant_id: int) -> Optional[ContentItem]:
    return (
        db.query(ContentItem)
        .filter(ContentItem.id == item_id, ContentItem.tenant_id == tenant_id)
        .first()
    )


def create_item(
    db: Session,
    tenant_id: int,
    user_id: int,
    payload: ContentItemCreate,
) -> ContentItem:
    item = ContentItem(
        tenant_id=tenant_id,
        user_id=user_id,
        title=payload.title or "",
        topic=payload.topic,
        content_type=payload.content_type,
        body_markdown=payload.body_markdown,
        source=payload.source,
        wx_account_id=payload.wx_account_id,
        wx_draft_id=payload.wx_draft_id,
        workflow_run_id=payload.workflow_run_id,
        scheduled_at=payload.scheduled_at,
        status="draft",
        review_history=[],
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def list_items(
    db: Session,
    tenant_id: int,
    *,
    status: Optional[str] = None,
    content_type: Optional[str] = None,
    q: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[ContentItem], int]:
    query = db.query(ContentItem).filter(ContentItem.tenant_id == tenant_id)
    if status:
        query = query.filter(ContentItem.status == status)
    if content_type:
        query = query.filter(ContentItem.content_type == content_type)
    if q:
        like = f"%{q}%"
        query = query.filter(ContentItem.title.like(like) | ContentItem.topic.like(like))
    total = query.count()
    rows = (
        query.order_by(ContentItem.updated_at.desc(), ContentItem.id.desc())
        .offset(max(0, (page - 1) * page_size))
        .limit(page_size)
        .all()
    )
    return rows, total


def update_item(
    db: Session,
    item: ContentItem,
    payload: ContentItemUpdate,
) -> ContentItem:
    fields = payload.model_dump(exclude_unset=True)

    if "scheduled_at" in fields:
        if item.status not in EDITABLE_SCHEDULE_STATUSES:
            raise ContentError(
                f"状态 {item.status} 不允许修改排期, 请先撤回审核/排期"
            )
        fields["scheduled_at"] = _naive(fields["scheduled_at"])
        if (
            item.status == "scheduled"
            and fields["scheduled_at"] is not None
            and fields["scheduled_at"] <= _now()
        ):
            raise ContentError("排期时间必须晚于当前时间")

    body_keys = {"title", "topic", "body_markdown"} & fields.keys()
    if body_keys and item.status not in EDITABLE_BODY_STATUSES:
        raise ContentError(f"状态 {item.status} 不允许修改内容正文")

    for key, value in fields.items():
        setattr(item, key, value)
    db.commit()
    db.refresh(item)

    if "scheduled_at" in fields and item.status == "scheduled":
        # 改排期后必须重挂作业, 否则仍按旧时间触发。
        _schedule_publish(item)
    return item


def transition(
    db: Session,
    item: ContentItem,
    to_status: str,
    *,
    error_message: Optional[str] = None,
    from_status: Optional[str] = None,
) -> ContentItem:
    """状态迁移。``from_status`` 供内部调用(审批)传入迁移前的状态。"""
    current = from_status or item.status
    if not can_transition(current, to_status):
        raise InvalidTransition(f"不允许从 {current} 迁移到 {to_status}")

    if to_status == "failed" and not (error_message or "").strip():
        raise ContentError("迁移到 failed 必须提供 error_message")

    item.status = to_status
    if to_status == "failed":
        item.error_message = (error_message or "").strip()
    else:
        item.error_message = None

    if to_status == "scheduled" and item.scheduled_at is None:
        item.scheduled_at = _now()
    if to_status == "published":
        item.published_at = _now()
        item.scheduled_at = item.scheduled_at or _now()

    db.commit()
    db.refresh(item)

    if current == "scheduled" and to_status != "scheduled":
        # 撤回 / 打回 / 进入发布: 排期作业都不该再留着。
        _cancel_publish(item.id)
    return item


def review(
    db: Session,
    item: ContentItem,
    payload: ContentReviewIn,
    reviewer: User,
) -> ContentItem:
    """审批: 只有 review 状态可调; 通过与打回都写 review_history。"""
    if item.status != "review":
        raise InvalidTransition(f"只有 review 状态可以审批, 当前 {item.status}")

    reviewer_name = getattr(reviewer, "full_name", None) or getattr(
        reviewer, "username", None
    )
    now = _now()
    scheduled_at = _naive(payload.scheduled_at or item.scheduled_at)

    if payload.decision == "reject":
        comment = (payload.comment or "").strip()
        if not comment:
            raise ContentError("打回必须填写意见")
        target = "draft"
        item.scheduled_at = None
    else:
        if scheduled_at is not None and scheduled_at < now:
            raise ContentError("排期时间必须晚于当前时间")
        target = "scheduled"
        item.scheduled_at = scheduled_at or now
        comment = (payload.comment or "").strip()

    history = list(item.review_history or [])
    history.append(
        {
            "decision": payload.decision,
            "reviewer_id": reviewer.id,
            "reviewer_name": reviewer_name,
            "comment": comment,
            "scheduled_at": item.scheduled_at.isoformat() if item.scheduled_at else None,
            "from_status": "review",
            "to_status": target,
            "at": now.isoformat(),
        }
    )
    item.review_history = history
    flag_modified(item, "review_history")

    item.reviewer_id = reviewer.id
    item.reviewer_name = reviewer_name
    item.review_comment = comment or None
    item.reviewed_at = now

    item = transition(
        db,
        item,
        target,
        from_status="review",
    )
    if target == "scheduled":
        # 审批通过即排期: 到点由 content_scheduler 推进 publishing。
        _schedule_publish(item)
    return item


def add_artifact(
    db: Session,
    item: ContentItem,
    payload: ContentArtifactIn,
) -> ContentArtifact:
    artifact = ContentArtifact(
        tenant_id=item.tenant_id,
        content_id=item.id,
        kind=payload.kind,
        ref_id=payload.ref_id,
        url=payload.url,
        extra=payload.extra,
    )
    db.add(artifact)
    db.commit()
    db.refresh(artifact)
    return artifact
