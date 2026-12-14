from datetime import datetime

from sqlalchemy import Integer, String, Text, DateTime, ForeignKey, JSON, Index, text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func
from lumen_models.base import BaseModel


class SkillMarketplace(BaseModel):
    """Skill marketplace catalog - available skills that can be installed"""
    __tablename__ = "skill_marketplace"

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    category: Mapped[str] = mapped_column(String(50), nullable=False, index=True)  # code, writing, data, testing, design
    type: Mapped[str] = mapped_column(String(20), nullable=False, default="prompt", server_default=text("'prompt'"), index=True)  # M16: prompt | script | http
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)  # The actual skill prompt or code
    type_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # M16: type-specific config (script code, http endpoint, etc.)
    version: Mapped[str | None] = mapped_column(String(20), default="1.0.0")
    provider: Mapped[str | None] = mapped_column(String(100), nullable=True)  # Who published this skill
    downloads: Mapped[int | None] = mapped_column(Integer, default=0)  # Download/install count
    rating: Mapped[str | None] = mapped_column(String(10), nullable=True)  # e.g., "4.8"
    meta_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # Additional metadata like tags
    is_verified: Mapped[int | None] = mapped_column(Integer, default=0)  # 1=verified, 0=unverified
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now()
    )

    __table_args__ = (
        Index("idx_marketplace_category", "category"),
    )

    def __repr__(self):
        return f"<SkillMarketplace(id={self.id}, name={self.name}, category={self.category})>"


class InstalledSkill(BaseModel):
    """Skills installed by tenants from marketplace"""
    __tablename__ = "installed_skills"

    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )
    marketplace_skill_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("skill_marketplace.id"), nullable=False
    )
    skill_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("skills.id"), nullable=True)  # Link to actual skill if created
    status: Mapped[str | None] = mapped_column(String(20), default="active")  # active, inactive, error
    installed_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("idx_installed_tenant_marketplace", "tenant_id", "marketplace_skill_id", unique=True),
    )

    def __repr__(self):
        return f"<InstalledSkill(tenant_id={self.tenant_id}, marketplace_skill_id={self.marketplace_skill_id})>"
