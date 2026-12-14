from sqlalchemy import Integer, String, Boolean, Text
from sqlalchemy.orm import Mapped, mapped_column
from lumen_core.database import Base

class SystemSettings(Base):
    __tablename__ = "system_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    system_name: Mapped[str | None] = mapped_column(String(100), default="Lumen AI Platform")
    system_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    default_model: Mapped[int | None] = mapped_column(Integer, nullable=True)
    embedding_model: Mapped[int | None] = mapped_column(Integer, nullable=True)
    chat_history_days: Mapped[int | None] = mapped_column(Integer, default=30)
    tenant_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

class SecuritySettings(Base):
    __tablename__ = "security_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    enforce_password_complexity: Mapped[bool | None] = mapped_column(Boolean, default=True)
    min_password_length: Mapped[int | None] = mapped_column(Integer, default=8)
    login_fail_lock_count: Mapped[int | None] = mapped_column(Integer, default=5)
    token_expire_minutes: Mapped[int | None] = mapped_column(Integer, default=30)
    tenant_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
