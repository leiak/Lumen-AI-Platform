from typing import List

from sqlalchemy import Column, Computed, Index, String, Integer, Boolean, ForeignKey, Table
from sqlalchemy.orm import Mapped, mapped_column, relationship
from lumen_models.base import BaseModel

# Permission table
class Permission(BaseModel):
    __tablename__ = "permissions"

    name: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    resource: Mapped[str | None] = mapped_column(String(50))  # e.g., "knowledge", "workflow", "user"
    action: Mapped[str | None] = mapped_column(String(50))   # e.g., "create", "read", "update", "delete"

    # Many-to-many with roles
    roles: Mapped[List["Role"]] = relationship(
        "Role", secondary="role_permissions", back_populates="permissions"
    )

# Role table
class Role(BaseModel):
    __tablename__ = "roles"

    name: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str | None] = mapped_column(String(200))
    is_active: Mapped[bool | None] = mapped_column(Boolean, default=True)

    # Phase 1 Group A 3.4 (2026-09-04):VIRTUAL GENERATED 列,active 行 =
    # 原 name,弱删行(``is_active=0``)= NULL;让 ``name`` UNIQUE 落在
    # dedup 列上,实现"弱删后 role name 可复用"。
    # 同步去掉 ``unique=True`` —— DB 端 UNIQUE 已迁到 dedup 列,原 name
    # 列本身不需要重复 UNIQUE 约束。
    roles_dedup_key: Mapped[str | None] = mapped_column(
        String(50),
        Computed(
            "CASE WHEN is_active = 1 THEN name ELSE NULL END",
            persisted=False,
        ),
        nullable=True,
        comment="Phase 1 3.4 dedup key for soft-delete UNIQUE",
    )

    # Phase 1 Group A 3.4:UNIQUE(name) 落在 dedup 列上,索引名沿用迁移
    # 脚本 ``ensure_roles_unique_dedup`` 的 ``name``,保证 create_tables()
    # 建出来的库和 ensure_*() 迁移过的库是同一套 schema。
    __table_args__ = (
        Index("name", "roles_dedup_key", unique=True),
        # 基列查询索引(原 UNIQUE(name) 顺带服务按名字查角色)
        Index("ix_roles_name_lookup", "name"),
    )

    # Many-to-many with permissions
    permissions: Mapped[List["Permission"]] = relationship(
        "Permission", secondary="role_permissions", back_populates="roles"
    )

# Role-Permission association table
role_permissions = Table(
    "role_permissions",
    BaseModel.metadata,
    Column("role_id", Integer, ForeignKey("roles.id"), primary_key=True),
    Column("permission_id", Integer, ForeignKey("permissions.id"), primary_key=True),
)
