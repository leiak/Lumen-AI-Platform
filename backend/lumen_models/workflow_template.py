from typing import TYPE_CHECKING

from sqlalchemy import String, Text, Integer, ForeignKey, JSON, Index
from sqlalchemy.orm import Mapped, mapped_column, relationship
from lumen_models.base import BaseModel

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查器解析前向引用
    from lumen_models.user import User


class WorkflowTemplate(BaseModel):
    """
    A published, reusable workflow template.

    Workflow templates are public to all tenants — any authenticated user
    can browse them and one-click import to create their own copy as
    a regular Workflow owned by their tenant.
    """
    __tablename__ = "workflow_templates"

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    category: Mapped[str] = mapped_column(
        String(50), nullable=False, index=True, default="general"
    )
    tags: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # list[str]
    workflow_json: Mapped[dict] = mapped_column(JSON, nullable=False)  # the WorkflowDefinition
    author_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, index=True
    )
    author_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    tenant_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=True, index=True
    )  # optional
    downloads: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    author: Mapped["User"] = relationship("User", foreign_keys=[author_id])

    __table_args__ = (
        Index("idx_wftemplate_category", "category"),
    )

    def __repr__(self):
        return f"<WorkflowTemplate(id={self.id}, name={self.name}, category={self.category})>"
