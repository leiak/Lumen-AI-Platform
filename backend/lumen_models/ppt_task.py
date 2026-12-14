"""PPT generation task persistence model.

Spec: docs-internal/superpowers/specs/m35-ppt-generation.md §11
"""
from sqlalchemy import Integer, String, Text, ForeignKey, Index, Enum as SQLEnum
from sqlalchemy.orm import Mapped, mapped_column

from lumen_models.base import BaseModel


class PptTask(BaseModel):
    __tablename__ = "ppt_tasks"

    task_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    conversation_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("conversations.id"), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(
        SQLEnum("pending", "processing", "completed", "failed", name="ppt_task_status"),
        nullable=False,
        default="pending",
    )
    mode: Mapped[str] = mapped_column(SQLEnum("frontend", "backend", name="ppt_task_mode"), nullable=False, default="backend")
    style: Mapped[str] = mapped_column(String(32), nullable=False, default="simple")
    include_charts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # TINYINT(1)
    file_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    schema_json: Mapped[str | None] = mapped_column(Text, nullable=True)  # 存储生成的 PPT JSON Schema

    __table_args__ = (
        Index("ix_ppt_tasks_tenant_status", "tenant_id", "status"),
        Index("ix_ppt_tasks_user_created", "user_id", "created_at"),
    )
