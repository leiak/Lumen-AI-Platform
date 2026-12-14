from typing import TYPE_CHECKING

from sqlalchemy import Computed, Index, String, Boolean, Integer, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column, relationship
from lumen_models.base import BaseModel

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查器解析前向引用
    from lumen_models.tenant import Tenant


class User(BaseModel):
    __tablename__ = "users"

    username: Mapped[str] = mapped_column(String(50), nullable=False)
    email: Mapped[str] = mapped_column(String(100), nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str | None] = mapped_column(String(100))
    is_active: Mapped[bool | None] = mapped_column(Boolean, default=True)
    is_superuser: Mapped[bool | None] = mapped_column(Boolean, default=False)
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )

    # Phase 1 Group A 3.4 (2026-09-04): VIRTUAL GENERATED 列,active 行 = 原值,
    # 软删行 = NULL,UNIQUE(ix_users_email / ix_users_username) on dedup 列 —
    # MySQL UNIQUE 对多 NULL 不视为冲突,实现"软删后 email / username 可复用"。
    # ``persisted=False`` 对应 VIRTUAL(不落盘,read 时 MySQL 现算)。
    users_dedup_email: Mapped[str | None] = mapped_column(
        String(255),
        Computed(
            "CASE WHEN is_active = 1 THEN email ELSE NULL END",
            persisted=False,
        ),
        nullable=True,
    )
    users_dedup_username: Mapped[str | None] = mapped_column(
        String(50),
        Computed(
            "CASE WHEN is_active = 1 THEN username ELSE NULL END",
            persisted=False,
        ),
        nullable=True,
    )

    tenant: Mapped["Tenant"] = relationship("Tenant", backref="users")

    # Phase 1 Group A 3.4:UNIQUE 落在 dedup 列上(而不是基列 email /
    # username),这样软删行(dedup=NULL)不占槽位 —— "软删后 email /
    # username 可复用"。索引名沿用迁移脚本
    # ``ensure_users_unique_dedup`` 用的 ``ix_users_email`` /
    # ``ix_users_username``,保证 create_tables() 建出来的库和
    # ensure_*() 迁移过的库是同一套 schema(否则两条路径会漂移)。
    __table_args__ = (
        Index("ix_users_email", "users_dedup_email", unique=True),
        Index("ix_users_username", "users_dedup_username", unique=True),
        # 基列上的普通查询索引 —— UNIQUE 迁到 dedup 列后,登录用的
        # ``WHERE username = ?`` / ``WHERE email = ?`` 只能靠这两个索引。
        Index("ix_users_email_lookup", "email"),
        Index("ix_users_username_lookup", "username"),
    )
