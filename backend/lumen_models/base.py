"""Shared abstract base for every ORM model.

All columns use the **annotated declarative** style:
``x: Mapped[T | None] = mapped_column(...)``.

Why: the SQLAlchemy mypy plugin cannot infer nullability from the legacy
``Column()`` style — it types *every* classic column as ``T | None``, which
floods the API layer with false ``arg-type`` errors (the classic style has
no way to say "this column is NOT NULL"). The annotated style expresses
nullability exactly, and ``mapped_column()`` accepts the same kwargs as
``Column()`` so the emitted DDL is unchanged.

Nullability rule used throughout ``lumen_models``:
  - ``nullable=False`` (or primary key) → ``Mapped[T]``
  - ``nullable=True`` / unspecified     → ``Mapped[T | None]``
"""
from datetime import datetime

from sqlalchemy import DateTime, Integer, func
from sqlalchemy.orm import Mapped, mapped_column

from lumen_core.database import Base


class BaseModel(Base):
    __abstract__ = True

    id: Mapped[int] = mapped_column(
        Integer, primary_key=True, index=True, autoincrement=True
    )
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
