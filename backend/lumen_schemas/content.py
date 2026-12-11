from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

# 与 lumen_models.content.CONTENT_STATUSES / CONTENT_TYPES / ARTIFACT_KINDS 同步。
ContentStatus = Literal[
    "draft", "generating", "review", "scheduled", "publishing", "published", "failed",
]
ContentType = Literal["article", "video"]
ArtifactKind = Literal["image", "audio", "subtitle", "video", "wx_draft"]
ContentSource = Literal["manual", "template", "workflow"]


class ContentArtifactIn(BaseModel):
    kind: ArtifactKind
    ref_id: Optional[int] = None
    url: Optional[str] = None
    extra: Optional[dict] = None


class ContentArtifactOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: str
    ref_id: Optional[int] = None
    url: Optional[str] = None
    extra: Optional[dict] = None


class ContentItemCreate(BaseModel):
    title: str = Field(default="", max_length=200)
    topic: Optional[str] = None
    content_type: ContentType = "article"
    body_markdown: Optional[str] = None
    source: ContentSource = "manual"
    wx_account_id: Optional[int] = None
    wx_draft_id: Optional[int] = None
    workflow_run_id: Optional[int] = None
    scheduled_at: Optional[datetime] = None


class ContentItemUpdate(BaseModel):
    title: Optional[str] = Field(default=None, max_length=200)
    topic: Optional[str] = None
    body_markdown: Optional[str] = None
    scheduled_at: Optional[datetime] = None


class ContentTransitionIn(BaseModel):
    to_status: ContentStatus
    error_message: Optional[str] = None


class ContentReviewIn(BaseModel):
    decision: Literal["approve", "reject"]
    comment: Optional[str] = None
    # 通过时可指定排期; 不传则立即排期(status=scheduled, scheduled_at=now)。
    scheduled_at: Optional[datetime] = None


class ContentItemListItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    topic: Optional[str] = None
    content_type: str
    source: str
    status: str
    scheduled_at: Optional[datetime] = None
    published_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class ContentItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    title: str
    topic: Optional[str] = None
    content_type: str
    source: str
    status: str
    body_markdown: Optional[str] = None
    wx_account_id: Optional[int] = None
    wx_draft_id: Optional[int] = None
    wx_publish_id: Optional[int] = None
    workflow_run_id: Optional[int] = None
    scheduled_at: Optional[datetime] = None
    published_at: Optional[datetime] = None
    error_message: Optional[str] = None
    reviewer_id: Optional[int] = None
    reviewer_name: Optional[str] = None
    review_comment: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    review_history: list[dict] = Field(default_factory=list)
    extra: Optional[dict] = None
    artifacts: list[ContentArtifactOut] = Field(default_factory=list)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
