"""P2-4: 技能依赖边 ORM —— ``skill_dependencies``。

课程依据(phase 14 **lesson 10 —— Voyager / 技能库**):

- **依赖拓扑序** —— Voyager 的 ``Skill.topo_order()`` 用 DFS 后序排出
  "依赖先行"的执行顺序。课程 exercise 1 还要求做**依赖环检测**。
- **按技能钉版本** —— 课程 exercise 2:"a parent pinned to v1 doesn't
  magically pick up v3."

本项目之前**完全没有**依赖概念:全库 grep ``depends_on / topo /
requires_skill`` 在技能域零命中,``CompositeTypeConfig.steps``
(M18 预留)连执行器都没有。所以这张表是从零建的。

表结构:

- ``skill_dependencies`` —— 技能之间的依赖边 + **版本钉住**。
  ``skill_id`` 是依赖方(父),"我要先有它才能干活";
  ``depends_on_skill_id`` 是前置(子);
  ``pinned_version`` 记下父技能解析时钉住的子技能版本 —— 子技能升级
  不会**静默**改变父技能,只会让这枚钉子变陈旧(可查询、可显式重钉)。

刻意不做的事:

- 不给 ``skills`` 表加依赖 JSON 列 —— 依赖要能被查询(哪些父技能钉住了
  这个子技能)、要能建索引,放 JSON 里等于放弃这些。
- 不自动重钉 —— 课程精神是"父技能不会神奇地升到 v3",所以重钉必须是
  **显式**动作。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from lumen_models.base import BaseModel


class SkillDependency(BaseModel):
    """技能依赖边 + 版本钉住。

    Attributes:
        skill_id: 依赖方(父技能)—— "我要先有它才能干活"。
        depends_on_skill_id: 前置技能(子技能)。
        pinned_version: 父技能声明依赖时钉住的子技能版本。子技能后来
            升了版,这枚钉子就**陈旧**了(能查出来,但不会自动生效 ——
            课程 hard reject:父技能不会神奇地升到 v3)。
    """

    __tablename__ = "skill_dependencies"

    skill_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("skills.id"), nullable=False, index=True,
    )
    depends_on_skill_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("skills.id"), nullable=False, index=True,
    )
    pinned_version: Mapped[str | None] = mapped_column(String(20), nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now()
    )

    __table_args__ = (
        # 同一对 (父, 子) 只留一条边 —— 重复声明等于改钉子,不等于加边。
        Index(
            "uq_skill_dependency_edge",
            "skill_id",
            "depends_on_skill_id",
            unique=True,
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<SkillDependency(skill_id={self.skill_id}, "
            f"depends_on={self.depends_on_skill_id}, "
            f"pinned={self.pinned_version})>"
        )


__all__ = ["SkillDependency"]
