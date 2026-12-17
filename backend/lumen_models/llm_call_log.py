"""LLM call-level log persistence model.

M26: per-call observability for chat / widget / agent_team / workflow /
image_generation. Stores one row per LLM invocation, including the full
input messages list, the full response, and tool-call round details.

Spec: docs/superpowers/specs/2026-06-14-llm-call-logging-design.md §"数据模型"
"""
from datetime import datetime

from sqlalchemy import (
    Integer, String, Text, JSON, Float, ForeignKey, Index, DateTime,
)
from sqlalchemy.orm import Mapped, mapped_column

from lumen_models.base import BaseModel


class LLMCallLog(BaseModel):
    __tablename__ = "llm_call_logs"

    # === 身份 ===
    call_id: Mapped[str] = mapped_column(
        String(36), unique=True, nullable=False, index=True
    )
    parent_call_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    trace_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    # call_type values:
    #   chat              - 普通 chat / widget chat stream
    #   agent_team        - AgentTeam manager_decision / member reply
    #   workflow.llm      - Workflow LLM 节点
    #   workflow.classifier - Workflow Question Classifier 节点
    #   workflow.extractor - Workflow Parameter Extractor 节点
    #   image_generation  - M22 图像生成 prompt
    #   eval_judge        - M37.2 RAG 评测 judge(extra 里有 eval_run_id / eval_metric)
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
    message_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("messages.id"), nullable=True, index=True
    )
    agent_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agents.id"), nullable=True, index=True
    )
    team_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agent_teams.id"), nullable=True, index=True
    )
    team_member_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    workflow_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("workflows.id"), nullable=True, index=True
    )
    workflow_run_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("workflow_runs.id"), nullable=True, index=True,
    )
    workflow_node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    image_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("generated_images.id"), nullable=True, index=True,
    )

    # === 模型 ===
    model_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model_name: Mapped[str] = mapped_column(String(100), nullable=False)
    model_config_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("model_configs.id"), nullable=True, index=True,
    )
    temperature: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # === 入参(完整存) ===
    system_messages: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    user_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    messages: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    tools: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    extra_params: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    input_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    input_tokens_estimate: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # S0(2026-12-17 上下文账本):本轮上下文的**分段计量**。
    #
    # 形状见 ``lumen_services/context_ledger.py::ContextLedger.to_dict()``:
    # ``{"total_chars", "total_approx_tokens", "budget_tokens",
    # "model_context_window", "over_budget",
    # "sections": [{"key", "chars", "approx_tokens", …}]}``。
    #
    # 可空 —— 账本开关关着 / 这条路径没装配账本时是 NULL,老行不受影响。
    context_ledger: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # === 出参(完整存) ===
    response_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    finish_reason: Mapped[str | None] = mapped_column(String(50), nullable=True)
    tool_calls: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    output_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens_estimate: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # === 用量 / 时延 / 状态 ===
    token_usage: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_token_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str | None] = mapped_column(String(20), default="success", index=True)
    error_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int | None] = mapped_column(Integer, default=0)

    # === 元数据 ===
    request_ip: Mapped[str | None] = mapped_column(String(50), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(500), nullable=True)
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # === M27 retention ===
    # ``archived_at`` set by ``services/retention.py`` when a row hits
    # the soft-delete cutoff (default 90 days). Hard delete (default
    # 180 days) removes the row entirely. List queries filter
    # ``archived_at IS NULL`` by default.
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index("idx_lcl_tenant_time", "tenant_id", "created_at"),
        Index("idx_lcl_module_time", "call_type", "created_at"),
        Index("idx_lcl_model_time", "model_name", "created_at"),
        Index("idx_lcl_conv_time", "conversation_id", "created_at"),
        Index("idx_lcl_workflow", "workflow_id", "workflow_run_id"),
        Index("idx_lcl_trace", "trace_id", "call_index"),
        Index("idx_lcl_status_time", "status", "created_at"),
    )
