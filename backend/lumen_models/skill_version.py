"""P2-4: 技能版本快照 ORM —— ``skill_versions``。

课程依据(phase 14 **lesson 10 —— Voyager / 技能库**):

- **版本化** —— Voyager 的 ``SkillLibrary.register()`` 遇到同名技能不是
  覆盖,而是 ``version += 1`` 并把旧正文推进 ``history``。课程在
  "Where this pattern goes wrong" 里点名了 **composed-skill drift**:
  *"Parent skill depends on a child that was refined. Version skills;
  a parent pinned to v1 doesn't magically pick up v3."*

  本项目现在的情况正是不_versioned_ 的:``skills.version`` 是个没人管的
  字符串字段,``PUT /skills/{id}`` 改内容不写历史、版本号不变,
  从技能市场重装会**静默覆盖**租户那份内容 —— 父技能察觉不到子技能
  变了。

表结构:

- ``skill_versions`` —— 一行一个版本的**内容快照**(append-only)。
  每次内容变更写一行,并把 ``skills.version`` 推进到新版本号。
  行留着可审计 —— 回滚是"再写一版 v(N+1),正文取自 vX",不是删历史。

刻意不做的事:

- 不改 ``skills.version`` 的类型(现在是 ``String(20)`` 语义化版本串)——
  改成整数会跟前端已有的 "v1.0.0" 展示对不上,收益不抵迁移成本。
- 不存 diff —— 全量快照比 diff 好查、好回滚,技能正文本来就小。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from lumen_models.base import BaseModel


class SkillVersion(BaseModel):
    """技能的一个版本快照(append-only 历史表)。

    Attributes:
        skill_id: 所属技能(``skills.id``)。
        tenant_id: 归属租户(跟 ``skills.tenant_id`` 一致,冗余一份方便
            按租户查历史;``skills.tenant_id IS NULL`` = 平台内置技能)。
        version: 版本号(语义化版本,如 ``1.2.0``)。
        name / description / category / content / type: 该版本的正文快照
            —— 回滚就是把这些字段拷回去。
        change_note: 这次改了什么(可空)。自动写路径会填,比如
            "从技能市场同步 v2.0.0"。
        created_by: 操作人(可空)。
    """

    __tablename__ = "skill_versions"

    skill_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("skills.id"), nullable=False, index=True,
    )
    tenant_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    version: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(50))
    content: Mapped[str | None] = mapped_column(Text)
    type: Mapped[str | None] = mapped_column(String(20), default="prompt")
    change_note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now()
    )

    __table_args__ = (
        # 同一个技能的同一个版本只能有一条 —— 版本号唯一即幂等。
        Index("uq_skill_versions_skill_version", "skill_id", "version", unique=True),
        Index("ix_skill_versions_lookup", "skill_id", "created_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<SkillVersion(skill_id={self.skill_id}, version={self.version})>"
        )


__all__ = ["SkillVersion"]
