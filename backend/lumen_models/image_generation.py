"""Generated image persistence model.

Spec: docs/superpowers/specs/2026-06-11-image-generation-design.md §3.2
"""
from sqlalchemy import Integer, String, Text, JSON, LargeBinary, ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column

from lumen_models.base import BaseModel


class GeneratedImage(BaseModel):
    __tablename__ = "generated_images"

    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    model_config_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("model_configs.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    negative_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    size: Mapped[str] = mapped_column(String(20), nullable=False)
    n: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    quality: Mapped[str | None] = mapped_column(String(20), nullable=True)
    style: Mapped[str | None] = mapped_column(String(20), nullable=True)
    params: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(50), nullable=False)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # MEDIUMBLOB 上限 16MB, 256x256 JPEG ~10-30KB 远低于
    thumbnail: Mapped[bytes | None] = mapped_column(LargeBinary(length=16777215), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")  # pending/generating/completed/failed
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        Index("ix_gen_images_tenant_status_created", "tenant_id", "status", "created_at"),
    )
