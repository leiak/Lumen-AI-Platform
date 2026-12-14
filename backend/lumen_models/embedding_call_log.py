"""Embedding call-level log persistence model.

M27: per-call observability for embeddings (KB retrieval / KB ingest /
dim probe / workflow KB). Stores one row per ``embed_query`` /
``embed_documents`` invocation. Unlike ``llm_call_logs`` we do NOT
store the full embedding vector (3KB/row at 768d) — only the text
preview (200 chars) + the probed embedding dimension + bytes.

Spec: docs/superpowers/specs/2026-06-15-embedding-trace-retention.md §"数据模型"
"""
from datetime import datetime

from sqlalchemy import (
    Integer, String, Text, JSON, Boolean, ForeignKey, Index, DateTime,
)
from sqlalchemy.orm import Mapped, mapped_column

from lumen_models.base import BaseModel


class EmbeddingCallLog(BaseModel):
    __tablename__ = "embedding_call_logs"

    # === 身份 ===
    call_id: Mapped[str] = mapped_column(
        String(36), unique=True, nullable=False, index=True
    )
    parent_call_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    trace_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    # call_type values:
    #   kb_retrieval      - chat / widget / agent_team / workflow embed for KB retrieval
    #   kb_ingest         - reindex / document upload embed_documents path
    #   dim_probe         - factory cold-start probe (text == "dim-probe")
    #   workflow_kb       - workflow knowledge_retrieval node
    #   system.kb_ingest  - background reindex (no current_user)
    #   eval_retrieval    - M37.2 RAG 评测每次 item 的检索(extra 里有 eval_run_id)
    call_type: Mapped[str] = mapped_column(String(64), nullable=False)
    call_index: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # === 租户 / 触发者 ===
    tenant_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=True, index=True
    )
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, index=True
    )
    username: Mapped[str | None] = mapped_column(String(100), nullable=True)
    client_app: Mapped[str | None] = mapped_column(String(50), nullable=True)

    # === 关联实体(可空) ===
    conversation_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("conversations.id"), nullable=True, index=True,
    )
    agent_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agents.id"), nullable=True, index=True
    )
    team_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_teams.id"), nullable=True, index=True
    )
    workflow_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("workflows.id"), nullable=True, index=True
    )
    workflow_run_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("workflow_runs.id"), nullable=True, index=True,
    )
    workflow_node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    knowledge_base_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("knowledge_bases.id"), nullable=True, index=True,
    )

    # === 模型 ===
    model_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model_name: Mapped[str] = mapped_column(String(100), nullable=False)
    model_config_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("model_configs.id"), nullable=True, index=True,
    )

    # === 入参(简化版 — embed 没有 system/tools/temperature) ===
    text_preview: Mapped[str | None] = mapped_column(
        String(200), nullable=True
    )  # first 200 chars
    text_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_batch: Mapped[bool] = mapped_column(
        Boolean, default=False, nullable=False
    )  # True for embed_documents
    batch_size: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )  # number of texts in embed_documents

    # === 出参(embed 没有 token_usage) ===
    embedding_dim: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )  # detected vector dim (768 / 1536 / ...)
    embedding_bytes: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )  # byte count: dim * 4 (float32)

    # === 时延 / 状态 ===
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str | None] = mapped_column(String(20), default="success", index=True)
    error_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int | None] = mapped_column(Integer, default=0)

    # === 元数据 ===
    request_ip: Mapped[str | None] = mapped_column(String(50), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # extra JSON stores {is_dim_probe: bool, top_k: int, filter_expr: str}
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # === M27 retention ===
    # ``archived_at`` set by ``services/retention.py`` at the soft-delete
    # cutoff. Hard delete removes the row entirely.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index("idx_ecl_tenant_time", "tenant_id", "created_at"),
        Index("idx_ecl_model_time", "model_config_id", "created_at"),
        Index("idx_ecl_kb", "knowledge_base_id", "created_at"),
        Index("idx_ecl_trace", "trace_id", "call_index"),
        Index("idx_ecl_status_time", "status", "created_at"),
        Index("idx_ecl_call_type_time", "call_type", "created_at"),
    )
