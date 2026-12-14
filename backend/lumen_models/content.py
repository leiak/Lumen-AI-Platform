"""M1: 内容对象(ContentItem)与产物引用(ContentArtifact).

一条内容 = 一个 ContentItem(选题/文案/状态/审核/排期)
         + N 个 ContentArtifact(图片 / 音频 / 字幕 / 视频 / 公众号草稿的引用).

设计判定: 既有产物表(wx_drafts / generated_images / generated_audios /
subtitles / 视频合成结果)保持独立, ContentItem 只持有引用(ref_id + url),
不做双向同步. 理由见 docs/plans 中 M1 阶段结论: 这些表各自有自己的编辑器和
生命周期, 双向同步会让两个状态机互相污染; 内容对象只回答"这条内容用了哪些
产物、当前到哪一步".
"""
from datetime import datetime
from typing import List

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
)
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.orm import Mapped, mapped_column, relationship

from lumen_models.base import BaseModel

# 状态机见 lumen_services/content_service.py 的 ALLOWED_TRANSITIONS。
CONTENT_STATUSES = (
    "draft",       # 刚创建 / 被打回
    "generating",  # 文案/配图/配音/成片生成中
    "review",      # 提交审核, 等待审批人
    "scheduled",   # 已通过审核并排期(或立即排期)
    "publishing",  # 发布中
    "published",   # 已发布(终态)
    "failed",      # 生成或发布失败
)

CONTENT_TYPES = ("article", "video")

# 产物类型。wx_draft 是"发布产物", 其余是"素材产物"。
ARTIFACT_KINDS = ("image", "audio", "subtitle", "video", "wx_draft")


class ContentItem(BaseModel):
    __tablename__ = "content_items"

    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    title: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    # 选题: 自由文本(标题/角度/关键词), M1 不单独建表。
    topic: Mapped[str | None] = mapped_column(Text, nullable=True)
    content_type: Mapped[str] = mapped_column(String(20), nullable=False, default="article", index=True)
    # manual / template / workflow — 区分手工创建与产线批量产出。
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="manual")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft", index=True)

    # 文案正文。图片/音频/字幕/视频不进本表, 走 content_artifacts。
    body_markdown: Mapped[str | None] = mapped_column(LONGTEXT, nullable=True)

    # 产物绑定: 发布产物用强关联字段(便于查询), 其余走 artifacts。
    wx_account_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("wx_accounts.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    wx_draft_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("wx_drafts.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    wx_publish_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("wx_publish_records.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    # 产线批量生产时回指 run, 便于"这批内容从哪来"溯源。
    workflow_run_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("workflow_runs.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )

    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # 最近一次审核结果(热字段, 详情页直接读); 完整轮次进 review_history。
    reviewer_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True,
    )
    reviewer_name: Mapped[str | None] = mapped_column(String(50), nullable=True)
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 追加式留痕: [{decision, reviewer_id, reviewer_name, comment,
    # scheduled_at, at, from_status, to_status}]
    review_history: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    # 预留扩展位(不参与状态机), 避免为每个小字段加列。
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    artifacts: Mapped[List["ContentArtifact"]] = relationship(
        "ContentArtifact",
        back_populates="content",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    __table_args__ = (
        Index("idx_content_items_tenant_status", "tenant_id", "status"),
        Index("idx_content_items_tenant_updated", "tenant_id", "updated_at"),
        Index("idx_content_items_tenant_scheduled", "tenant_id", "scheduled_at"),
    )


class ContentArtifact(BaseModel):
    __tablename__ = "content_artifacts"

    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    content_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("content_items.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # image / audio / subtitle / video / wx_draft
    kind: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    # 来源表主键(generated_images.id / generated_audios.id / subtitles.id /
    # 视频任务 id / wx_drafts.id); 来源表被删后为 NULL, URL 仍可展示。
    ref_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    content: Mapped["ContentItem"] = relationship("ContentItem", back_populates="artifacts")

    __table_args__ = (
        Index("idx_content_artifacts_tenant_content", "tenant_id", "content_id"),
        Index("idx_content_artifacts_tenant_kind", "tenant_id", "kind"),
    )
