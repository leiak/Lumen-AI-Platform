"""M36.2.1: Stock footage / image library ORM.

Built-in stock assets are global (tenant_id=NULL) and visible to every tenant.
User-uploaded stock (M36.2.1.x) will reuse this model with tenant_id=current
user.tenant_id.

Spec: docs-internal/superpowers/specs/m36-2-video-ecosystem.md §2.1
"""
from sqlalchemy import Integer, String, JSON, Text, Index
from sqlalchemy.orm import Mapped, mapped_column

from lumen_models.base import BaseModel


class StockAsset(BaseModel):
    __tablename__ = "stock_assets"

    name: Mapped[str] = mapped_column(String(120), nullable=False, comment="Human-readable label, e.g. '金色日落山景'")
    category: Mapped[str] = mapped_column(String(40), nullable=False, index=True, comment="风景 / 抽象 / 商务 / 人物 / 产品")
    tags: Mapped[list | None] = mapped_column(JSON, nullable=True, comment="Free-form tag list, e.g. ['sunset', 'mountain']")
    file_path: Mapped[str] = mapped_column(String(500), nullable=False, comment="Relative to settings.STORAGE_DIR, e.g. 'stock/landscape/sunset-01.png'")
    mime_type: Mapped[str] = mapped_column(String(50), nullable=False, default="image/png")
    file_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="builtin", comment="builtin | pexels | uploaded")
    # pexels_id = external id when source='pexels' (NULL for builtin / uploaded)
    pexels_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # tenant_id NULL = global / builtin (visible to all tenants)
    tenant_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True, comment="NULL = global builtin")
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("ix_stock_assets_category_created", "category", "created_at"),
    )
