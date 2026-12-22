from typing import TYPE_CHECKING, List

from sqlalchemy import String, Text, Integer, ForeignKey, JSON, Boolean
from sqlalchemy.orm import Mapped, mapped_column, relationship
from lumen_models.base import BaseModel

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查器解析前向引用
    from lumen_models.knowledge import KnowledgeBase
    from lumen_models.tenant import Tenant


class Agent(BaseModel):
    __tablename__ = "agents"

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    prompt_template: Mapped[str] = mapped_column(Text, nullable=False)
    model_name: Mapped[str | None] = mapped_column(String(50), default="gpt-4o")
    temperature: Mapped[int | None] = mapped_column(Integer, default=0)
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )
    # 创建者归属标注(2026-12-22 隔离审查)。
    #
    # ⚠️ **这只是"归属标注",不是访问控制** —— agent 是**租户内共享**的
    # 协作资源,会被 agent_team / workflow / 外部 widget 引用,可见性必须
    # 按 tenant 判定,绝不能按 created_by 过滤(那会让 team 里的其他成员
    # 看不到自己用的 agent)。
    #
    # 可空:存量行全是 NULL —— **不给存量行编造创建者**,那等于伪造审计信息。
    # ON DELETE SET NULL:删用户时把归属置空,而不是让 FK 1451 把删用户
    # 请求打成 500。
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    is_active: Mapped[bool | None] = mapped_column(Boolean, default=True)
    config: Mapped[dict | None] = mapped_column(JSON)  # Additional config like max_tokens, system prompt
    # M21: KB 检索配置 (JSON, 启动迁移默认 {"top_k": 3, "rrf_k": 30})
    kb_retrieval_config: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # --- Memory policy (Task 8) ---
    # Which truncation / summarization strategy the runner applies to the
    # chat history before sending it to the LLM. Valid values:
    #   "none" | "sliding_window" | "token_limit" | "semantic_compression"
    memory_policy: Mapped[str] = mapped_column(
        String(32), nullable=False, default="sliding_window"
    )
    # For sliding_window: keep the last N turns.
    memory_window_size: Mapped[int] = mapped_column(Integer, nullable=False, default=20)
    # For token_limit: drop the oldest messages until the total token count
    # (approx, using len(content)//4) is <= this value.
    memory_max_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=4000)
    # If true and policy is semantic_compression, the runner will try to
    # summarize older messages into a single condensed "memory" message
    # before the window. (Falls back to sliding window if no chat model
    # is reachable.)
    memory_compression: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # --- S5 上下文预算强制降级(2026-12-18)---
    #
    # 三态:NULL = 继承全局开关 ``AGENT_CONTEXT_BUDGET_ENFORCED``;
    # True = 该 agent 强制开启降级;False = 该 agent 强制关闭。
    #
    # 可空是刻意的 —— 存量行全是 NULL,行为与 S5 之前**逐字节相同**
    # (H1:默认行为不变)。用 ``AgentUpdate.model_fields_set`` 区分
    # 「没传」和「显式传 null(= 回到继承)」—— 见
    # ``lumen_services/agent_service.py::update_agent``。
    context_budget_enforced: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, default=None
    )

    # --- Tool choice (Task 8) ---
    # Which subset of the agent's configured tools is exposed to the LLM
    # on a given turn. Valid values:
    #   "auto" | "required" | "none" | "specific"
    tool_choice: Mapped[str] = mapped_column(String(32), nullable=False, default="auto")
    # When tool_choice == "required", force the LLM to invoke a tool on
    # every turn. (Implemented as a hint in the system prompt for now,
    # since not all chat models support native tool_choice='required'.)
    tool_choice_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    # When tool_choice == "specific", restrict to this list of tool names.
    # Stored as a JSON array of strings.
    allowed_tools: Mapped[dict | None] = mapped_column(JSON)

    tenant: Mapped["Tenant"] = relationship("Tenant", backref="agents")
    tools: Mapped[List["AgentTool"]] = relationship(
        "AgentTool", back_populates="agent", cascade="all, delete-orphan"
    )
    knowledge_bases: Mapped[List["AgentKnowledgeBase"]] = relationship(
        "AgentKnowledgeBase", back_populates="agent", cascade="all, delete-orphan"
    )


class AgentTool(BaseModel):
    __tablename__ = "agent_tools"

    agent_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("agents.id"), nullable=False, index=True
    )
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False)
    tool_config: Mapped[dict | None] = mapped_column(JSON)

    agent: Mapped["Agent"] = relationship("Agent", back_populates="tools")


class AgentKnowledgeBase(BaseModel):
    __tablename__ = "agent_knowledge_bases"

    agent_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("agents.id"), nullable=False, index=True
    )
    knowledge_base_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("knowledge_bases.id"), nullable=False, index=True
    )

    agent: Mapped["Agent"] = relationship("Agent", back_populates="knowledge_bases")
    knowledge_base: Mapped["KnowledgeBase"] = relationship("KnowledgeBase")
