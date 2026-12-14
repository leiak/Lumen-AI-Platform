"""ExternalApp + ExternalVisitor models for the embeddable chat widget.

Field-level documentation lives in
``docs/superpowers/specs/2026-06-08-external-chat-widget-design.md`` § 4.
"""
from typing import List

from sqlalchemy import (
    Computed, String, Text, Integer, ForeignKey, DateTime, Boolean, JSON,
    UniqueConstraint, Index,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from datetime import datetime
from lumen_models.base import BaseModel


class ExternalApp(BaseModel):
    """One row = one third-party consumer of the embeddable chat widget.

    The ``app_key`` is the public identifier embedded in the page (safe to
    expose); the ``app_secret_hash`` is bcrypt, never returned to the
    browser. The plain-text secret is returned ONCE at creation time
    (see ``POST /api/v1/external-apps``).
    """
    __tablename__ = "external_apps"

    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    app_key: Mapped[str] = mapped_column(String(64), nullable=False)
    app_secret_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    # 三个 JSON 列存的都是 **数组**,不是 dict —— 旧写法声明成 Mapped[dict]
    # 是错的(列的 Python 侧值是 list[str] / list[int]),会让 API 层
    # `app.allowed_origins` 的类型退化成 dict,下游 match_origin /
    # _resolve_*_summaries 全都拿不到 list。DDL 不变(JSON 列照旧)。
    allowed_origins: Mapped[List[str]] = mapped_column(JSON, nullable=False)  # list[str] — exact or "https://*.example.com"
    allowed_agent_ids: Mapped[List[int]] = mapped_column(JSON, nullable=False, default=list)  # list[int]
    allowed_team_ids: Mapped[List[int]] = mapped_column(JSON, nullable=False, default=list)  # list[int]
    scopes: Mapped[str] = mapped_column(
        String(255), nullable=False, default="chat:stream,chat:upload,conv:read"
    )
    rate_limit_per_min: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Phase 1 Group A 3.4 (2026-09-04):VIRTUAL GENERATED 列,active 行 =
    # 原 app_key,弱删行(``is_active=0``)= NULL;让 ``app_key`` UNIQUE
    # 落在 dedup 列上,实现"弱删后 app_key 可复用"。
    external_apps_dedup_key: Mapped[str | None] = mapped_column(
        String(64),
        Computed(
            "CASE WHEN is_active = 1 THEN app_key ELSE NULL END",
            persisted=False,
        ),
        nullable=True,
        comment="Phase 1 3.4 dedup key for soft-delete UNIQUE",
    )

    visitors: Mapped[List["ExternalVisitor"]] = relationship(
        "ExternalVisitor", back_populates="app", cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("ix_external_apps_tenant_active", "tenant_id", "is_active"),
        Index("ix_external_apps_tenant_created", "tenant_id", "created_at"),
        # Phase 1 Group A 3.4:UNIQUE(app_key) 落在 dedup 列上,索引名沿用
        # 迁移脚本 ``ensure_external_apps_unique_dedup`` 的 ``app_key``。
        Index("app_key", "external_apps_dedup_key", unique=True),
        # 基列查询索引 —— 外部鉴权每次请求都按 app_key 查
        Index("ix_external_apps_app_key_lookup", "app_key"),
    )


class ExternalVisitor(BaseModel):
    """One row = one client-side visitor UUID seen by a given app.

    The ``visitor_id`` is supplied by the widget (client-trusted but
    persistent — it's stored in localStorage on the visitor's browser).
    Uniqueness is scoped per-app so the same UUID can be reused across
    different widgets on different sites.
    """
    __tablename__ = "external_visitors"

    app_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("external_apps.id"), nullable=False, index=True
    )
    visitor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    visitor_metadata: Mapped[dict | None] = mapped_column("visitor_metadata", JSON, nullable=True)  # renamed in DB to avoid SQLAlchemy reserved `metadata`
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )

    app: Mapped["ExternalApp"] = relationship("ExternalApp", back_populates="visitors")

    __table_args__ = (
        UniqueConstraint("app_id", "visitor_id", name="uq_external_visitors_app_visitor"),
        Index("ix_external_visitors_app_lastseen", "app_id", "last_seen_at"),
    )
