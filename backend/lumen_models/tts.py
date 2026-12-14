"""M35: Generated audio (TTS) persistence model.

Mirrors lumen_models.image_generation (M22) — background task writes the row
with status=pending, then a separate background dispatch updates it to
running → completed/failed and writes the audio bytes to disk.

Spec: docs-internal/superpowers/specs/M35-overview.md
"""
from datetime import datetime

from sqlalchemy import (
    Integer, String, Text, JSON, ForeignKey, Index, DateTime,
)
from sqlalchemy.orm import Mapped, mapped_column

from lumen_models.base import BaseModel


class GeneratedAudio(BaseModel):
    __tablename__ = "generated_audios"

    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    # Optional link back to a chat conversation that triggered the request
    conversation_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("conversations.id"), nullable=True, index=True)
    # The TTS-capable ModelConfig that produced (or is producing) the audio
    model_config_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("model_configs.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    # Optional playbook that enriched the input (style direction, voice tone)
    playbook_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("playbooks.id"), nullable=True, index=True)

    text: Mapped[str] = mapped_column(Text, nullable=False)
    voice: Mapped[str] = mapped_column(String(100), nullable=False, default="default")
    speed: Mapped[str] = mapped_column(String(10), nullable=False, default="1.0")
    format: Mapped[str] = mapped_column(String(10), nullable=False, default="mp3")
    params: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    file_path: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    file_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mime_type: Mapped[str] = mapped_column(String(50), nullable=False, default="audio/mpeg")
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    char_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cost_usd: Mapped[str | None] = mapped_column(String(20), nullable=True)

    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    # pending / running / completed / failed / cancelled
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index(
            "ix_gen_audios_tenant_status_created",
            "tenant_id", "status", "created_at",
        ),
    )
