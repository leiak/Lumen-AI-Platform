"""ContentItem HTTP 接口(最小可用集).

  POST   /api/v1/content-items/                 创建
  GET    /api/v1/content-items/                 列表(状态/类型/关键词过滤)
  GET    /api/v1/content-items/{id}             详情(含产物)
  PATCH  /api/v1/content-items/{id}             更新标题/选题/正文/排期
  POST   /api/v1/content-items/{id}/transition  状态迁移(校验状态机)
  POST   /api/v1/content-items/{id}/review      审批(通过/打回, 留痕)
  POST   /api/v1/content-items/{id}/artifacts   追加产物引用

所有查询按 ``tenant_id`` 过滤; 跨租户一律 404(不泄露资源是否存在)。
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from lumen_api.v1.auth import get_current_user, require_admin
from lumen_core.database import get_db
from lumen_models.user import User
from lumen_schemas.common import PaginatedResponse, SingleResponse
from lumen_schemas.content import (
    ContentArtifactIn,
    ContentArtifactOut,
    ContentItemCreate,
    ContentItemListItem,
    ContentItemOut,
    ContentItemUpdate,
    ContentReviewIn,
    ContentStatus,
    ContentTransitionIn,
)
from lumen_services import content_service

router = APIRouter(prefix="/content-items", tags=["content-items"])

# 审批结论与发布推进不允许普通编辑直接改: 前者必须走 /review 留痕,
# 后者只应由调度 worker 推进。transition 路由对这两类目标额外校验权限,
# 否则任何同租户用户都能 POST {"to_status": "scheduled"} 绕过审批。
_PRIVILEGED_TRANSITIONS = {"scheduled", "publishing", "published"}

# 权限不能只看"目标状态", 还得看"源状态": 已经审批排期(scheduled)和
# 正在发布(publishing)的内容, 普通编辑原本可以撤回审批 / 掐断发布 ——
# 目标状态虽然被挡住, 但"撤销已审批的排期"同样是改审批结论。
_ADMIN_ONLY_SOURCE_STATUSES = {"scheduled", "publishing"}


def _item_or_404(db: Session, item_id: int, tenant_id: int):
    item = content_service.get_item(db, item_id, tenant_id)
    if item is None:
        raise HTTPException(404, "Content item not found")
    return item


def _raise(exc: content_service.ContentError) -> None:
    raise HTTPException(exc.status_code, str(exc))


def _detail(item) -> ContentItemOut:
    return ContentItemOut.model_validate(item)


@router.post("/", response_model=SingleResponse[ContentItemOut], status_code=201)
def create_content_item(
    payload: ContentItemCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = content_service.create_item(
        db, current_user.tenant_id, current_user.id, payload
    )
    return SingleResponse(data=_detail(item))


@router.get("/", response_model=PaginatedResponse[ContentItemListItem])
def list_content_items(
    status: Optional[ContentStatus] = None,
    content_type: Optional[str] = None,
    q: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if page < 1 or page_size < 1 or page_size > 100:
        raise HTTPException(400, "page 必须 >= 1, page_size 必须在 1..100")
    rows, total = content_service.list_items(
        db,
        current_user.tenant_id,
        status=status,
        content_type=content_type,
        q=q,
        page=page,
        page_size=page_size,
    )
    return PaginatedResponse(
        data=[ContentItemListItem.model_validate(r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{item_id}", response_model=SingleResponse[ContentItemOut])
def get_content_item(
    item_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return SingleResponse(
        data=_detail(_item_or_404(db, item_id, current_user.tenant_id))
    )


@router.patch("/{item_id}", response_model=SingleResponse[ContentItemOut])
def update_content_item(
    item_id: int,
    payload: ContentItemUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = _item_or_404(db, item_id, current_user.tenant_id)
    try:
        item = content_service.update_item(db, item, payload)
    except content_service.ContentError as exc:
        _raise(exc)
    return SingleResponse(data=_detail(item))


@router.post("/{item_id}/transition", response_model=SingleResponse[ContentItemOut])
def transition_content_item(
    item_id: int,
    payload: ContentTransitionIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = _item_or_404(db, item_id, current_user.tenant_id)
    if (
        payload.to_status in _PRIVILEGED_TRANSITIONS
        or item.status in _ADMIN_ONLY_SOURCE_STATUSES
        or item.status == "review"
    ):
        require_admin(current_user)
    try:
        item = content_service.transition(
            db, item, payload.to_status, error_message=payload.error_message
        )
    except content_service.ContentError as exc:
        _raise(exc)
    return SingleResponse(data=_detail(item))


@router.post("/{item_id}/review", response_model=SingleResponse[ContentItemOut])
def review_content_item(
    item_id: int,
    payload: ContentReviewIn,
    reviewer: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """审批(通过/打回)。

    权限: 过渡方案 —— 仅 ``is_superuser`` 可审批(复用 auth.require_admin)。
    ContentItem 目前没有 workspace 归属, 无法直接套用 workspace RBAC;
    等内容对象接入 workspace_id 后应改为 ``content:review`` 权限位。
    留痕不因权限收口而缩减: 审批人 id/名字、意见、时间、决策全部落
    ``review_history`` + 热字段。
    """
    item = _item_or_404(db, item_id, reviewer.tenant_id)
    try:
        item = content_service.review(db, item, payload, reviewer)
    except content_service.ContentError as exc:
        _raise(exc)
    return SingleResponse(data=_detail(item))


@router.post(
    "/{item_id}/artifacts",
    response_model=SingleResponse[ContentArtifactOut],
    status_code=201,
)
def add_content_artifact(
    item_id: int,
    payload: ContentArtifactIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = _item_or_404(db, item_id, current_user.tenant_id)
    artifact = content_service.add_artifact(db, item, payload)
    return SingleResponse(data=ContentArtifactOut.model_validate(artifact))
