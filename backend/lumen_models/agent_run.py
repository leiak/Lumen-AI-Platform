"""AgentRunRecord / AgentStepRecord ORM — 单智能体一次回合的运行记录与步骤明细。

P0-2(2026-12-12)新增。解决的问题:智能体升级之前,一次 agent 回合
"发生了什么"只有 ``llm_call_logs`` 里的模型调用行 —— 工具调用、
检索、步骤顺序、最终是否完成都没有一等公民的记录,事后无法复盘,
也无法做 agent 级评测(P1-1)。

**与 ``agent_team_runs`` 的区别**(两张表容易混):

- ``agent_team_runs``(``lumen_models/agent_team_run.py``)—— **多 agent
  团队编排**的一次运行。必填 ``team_id`` / ``thread_id``,带 HiTL
  中断态(``awaiting_plan`` / ``awaiting_result``)和 LangGraph
  checkpoint 指针。它的状态枚举叫 ``AgentRunStatus``。
- ``agent_runs``(本文件)—— **单智能体**的一次回合(``/chat/stream``
  主路径)。没有团队、没有 checkpoint,关注的是"这次 agent 干了哪几步、
  用了哪些工具、结果对不对"。它的状态枚举叫 ``AgentRunState`` ——
  刻意跟团队路径的 ``AgentRunStatus`` 区分开,避免 import 时撞名
  (两个枚举的取值集合也不同:团队路径有 ``awaiting_plan``)。

**run_id 就是 trace_id**:``run_id`` 取当前请求的 ``LLMCallContext.trace_id``
(uuid4 str),所以 ``agent_runs`` ↔ ``llm_call_logs`` 可以直接按
``trace_id`` join,不用额外维护映射表。

**步骤不复制大 payload**:LLM 步只存摘要 + ``llm_call_id``
(指向 ``llm_call_logs.call_id``),完整的 messages / response 仍在
``llm_call_logs`` 里 —— 两张表各存一份 JSON 会让写入放大一倍。
"""
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
)

from sqlalchemy.orm import Mapped, mapped_column

from lumen_models.base import BaseModel


class AgentRunState:
    """AgentRun 生命周期状态(字符串值,与 DB 列对齐)。

    单智能体路径的状态机很浅:``running`` → ``success`` / ``error`` /
    ``cancelled``。不存在团队路径那种 HiTL 中间态。

    命名刻意区别于 ``lumen_models.agent_team_run.AgentRunStatus`` ——
    后者描述的是团队编排(含 ``awaiting_plan`` 等中断态)。
    """

    RUNNING = "running"
    SUCCESS = "success"
    ERROR = "error"
    CANCELLED = "cancelled"
    ALL = (RUNNING, SUCCESS, ERROR, CANCELLED)


class AgentStepKind:
    """步骤类型。

    - ``llm``   —— 一次模型调用
    - ``tool``  —— 一次工具执行
    - ``rag``   —— 一次知识库检索
    - ``verify``—— 一次结果校验(P1-3 的 CRITIC 验证器会写这个 kind)
    """

    LLM = "llm"
    TOOL = "tool"
    RAG = "rag"
    VERIFY = "verify"
    ALL = (LLM, TOOL, RAG, VERIFY)


class AgentStepStatus:
    """步骤执行结果。"""

    SUCCESS = "success"
    ERROR = "error"
    SKIPPED = "skipped"
    ALL = (SUCCESS, ERROR, SKIPPED)


class AgentRunRecord(BaseModel):
    """一次单智能体回合的主记录。"""

    __tablename__ = "agent_runs"

    # === 身份 ===
    # == LLMCallContext.trace_id(uuid4 str),与 llm_call_logs.trace_id 同源
    run_id: Mapped[str] = mapped_column(
        String(36), nullable=False, unique=True, index=True
    )

    # === 租户 / 触发者 ===
    tenant_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=True, index=True
    )
    user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, index=True
    )
    conversation_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("conversations.id"), nullable=True, index=True,
    )
    message_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("messages.id"), nullable=True
    )
    agent_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("agents.id"), nullable=True, index=True
    )

    # 触发来源:chat / widget / api / team …
    trigger: Mapped[str] = mapped_column(
        String(32), nullable=False, default="chat", index=True
    )

    # === 状态 ===
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AgentRunState.RUNNING, index=True,
    )
    error_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # === 模型 ===
    model_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    model_type: Mapped[str | None] = mapped_column(String(50), nullable=True)

    # === 计数 ===
    # 本回合挂了多少个工具(能力面)
    tool_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 实际执行了多少步(llm + tool + rag + verify)
    step_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 工具被调了多少次
    tool_call_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # === 用量 / 时延 ===
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # === 时间 ===
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # === 元数据 ===
    extra: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # M27 retention 同款软删标记 —— 超过保留期先归档再硬删
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index("idx_agent_runs_tenant_time", "tenant_id", "created_at"),
        Index("idx_agent_runs_conv_time", "conversation_id", "created_at"),
        Index("idx_agent_runs_status_time", "status", "created_at"),
        Index("idx_agent_runs_agent_time", "agent_id", "created_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<AgentRunRecord(id={self.id}, run_id={self.run_id!r}, "
            f"status={self.status!r}, steps={self.step_count})>"
        )


class AgentStepRecord(BaseModel):
    """一次单智能体回合里的一个步骤。"""

    __tablename__ = "agent_steps"

    # === 归属 ===
    # ON DELETE CASCADE:回合被硬删时步骤跟着删,不留孤儿行
    run_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("agent_runs.run_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # 回合内序号,从 0 开始。LLM 步在前,工具步挂在其后。
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    # 父步骤的 seq(工具步挂在发起它的那次 LLM 调用下面)。NULL = 顶层。
    parent_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # === 步骤描述 ===
    kind: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=AgentStepStatus.SUCCESS, index=True,
    )

    # === 关联 ===
    # 模型的 tool_call.id —— 用来把"模型请求的工具"和"实际执行的工具"对上
    tool_call_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # 对应的 llm_call_logs.call_id(LLM 步才有)
    llm_call_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)

    # === 输入 / 输出(摘要,不是完整 payload) ===
    input_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    output_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # === 时延 / 错误 ===
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # retention 软删标记 —— 和 agent_runs 同步归档
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        # 同一 run 内 seq 唯一 —— 重放同一次 run 不会写重
        Index("ux_agent_steps_run_seq", "run_id", "seq", unique=True),
        Index("idx_agent_steps_run_kind", "run_id", "kind"),
    )

    def __repr__(self) -> str:
        return (
            f"<AgentStepRecord(id={self.id}, run_id={self.run_id!r}, "
            f"seq={self.seq}, kind={self.kind!r}, name={self.name!r})>"
        )
