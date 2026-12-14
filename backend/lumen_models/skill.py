from sqlalchemy import Computed, Index, String, Text, Integer, Boolean, DateTime, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column
from datetime import datetime
from lumen_models.base import BaseModel


class Skill(BaseModel):
    __tablename__ = "skills"

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(50))  # e.g., "web", "data", "code", "chat"
    content: Mapped[str | None] = mapped_column(Text)  # The actual skill prompt or code
    # prompt = LLM 调用（渲染 template 后送 LLM）
    # script = Python 脚本（SkillScriptExecutor 执行）
    type: Mapped[str | None] = mapped_column(String(20), default="prompt")  # "prompt" | "script"
    is_builtin: Mapped[bool | None] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool | None] = mapped_column(Boolean, default=True)
    version: Mapped[str | None] = mapped_column(String(20), default="1.0.0")
    # tenant_id = NULL  → 内置技能，平台可见，各租户只能读不能写
    # tenant_id = N     → 租户 N 的自定义技能，只有 N 能读写
    tenant_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=True, index=True
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=datetime.utcnow
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    # Phase 1 Group A 3.4 (2026-09-04):VIRTUAL GENERATED 列,active 行 =
    # 原 name,弱删行(``is_active=0``)= NULL;让 ``name`` UNIQUE 落在
    # dedup 列上,实现"弱删后 skill name 可复用"。
    # 同步去掉 ``unique=True`` —— DB 端 UNIQUE 已迁到 dedup 列。
    skills_dedup_key: Mapped[str | None] = mapped_column(
        String(100),
        Computed(
            "CASE WHEN is_active = 1 THEN name ELSE NULL END",
            persisted=False,
        ),
        nullable=True,
        comment="Phase 1 3.4 dedup key for soft-delete UNIQUE",
    )

    # Phase 1 Group A 3.4:UNIQUE(name) 落在 dedup 列上,索引名沿用迁移
    # 脚本 ``ensure_skills_unique_dedup`` 的 ``name``,保证 create_tables()
    # 建出来的库和 ensure_*() 迁移过的库是同一套 schema。
    __table_args__ = (
        Index("name", "skills_dedup_key", unique=True),
        # 基列查询索引(原 UNIQUE(name) 顺带服务按名字查技能)
        Index("ix_skills_name_lookup", "name"),
    )
