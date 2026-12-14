"""P2-3: 情节记忆(反思缓冲区)ORM —— ``agent_reflections`` + 试次计数器。

课程依据(phase 14 lesson 03 —— Reflexion):

- **Actor / Evaluator / Self-Reflector + Episodic memory** —— 反思是
  "上一次同类任务失败后总结出的一条教训",存在情节记忆里,下一轮同类
  任务开始前拼进 prompt。
- **TTL 按试次计数,不按墙钟** —— 课程 hard reject:按时间过期无法离线
  重放。每条教训记住自己是在第几次试次(``trial_seq``)写下的,以及
  还能活多少次试次(``ttl_trials``);当前试次序号由
  ``agent_reflection_counters`` 表维护。
- **scope 隔离** —— 三个作用域:task_class(默认,同类任务共享)/
  user(只放用户特有偏好)/ agent(跨所有用户)。课程 hard reject:
  **不得自动升级到 agent 作用域**。所以 ``scope`` 的取值里虽然保留
  ``agent``,但自动写入路径永远不产生它 —— 见
  ``lumen_services.reflection_buffer`` 里的硬拒绝。
- **外部故障不反思** —— 网络抖动 / 上游 500 之类的失败不可复现,
  反思它只会污染缓冲区。

刻意不做的事:

- 不把教训塞进 ``agent_memory_blocks`` —— 那边是"事实"记忆(core /
  recall / archival),教训是"策略",生命周期规则完全不同(试次 TTL、
  近似去重、压缩),混在一起两边的清理逻辑都会变脏。
- 不自动升级作用域 —— 只有显式指定且通过确定性检查才升到 user。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from sqlalchemy.orm import Mapped, mapped_column

from lumen_models.base import BaseModel


class ReflectionScope:
    """教训的作用域(lesson 03 scope 政策)。

    ``scope_key`` 的含义随 scope 变化:

    - ``TASK_CLASS`` → 任务类名(默认;同类任务共享教训)
    - ``USER``      → user_id 的字符串形式(只放用户特有偏好)
    - ``AGENT``     → agent_id 的字符串形式(**自动路径永不写入**)
    """

    TASK_CLASS = "task_class"
    USER = "user"
    AGENT = "agent"

    ALL = (TASK_CLASS, USER, AGENT)
    #: 自动写入路径允许的作用域 —— agent 被排除(课程 hard reject)。
    WRITABLE = (TASK_CLASS, USER)


class FailureKind:
    """触发反思的失败类型。"""

    #: 工具执行报错(异常 / 工具不存在 / 被安全网关拦下)。
    TOOL_ERROR = "tool_error"
    #: 工具结果没通过接地校验(P1-3 CRITIC 判 fail)。
    VERIFICATION_FAILED = "verification_failed"
    #: 工具轮次预算耗尽,没给出答案就停了。
    BUDGET_EXHAUSTED = "budget_exhausted"
    #: 连续多轮没有新进展(工具在空转)。
    NO_PROGRESS = "no_progress"
    #: 模型调用本身失败。
    LLM_ERROR = "llm_error"

    ALL = (
        TOOL_ERROR,
        VERIFICATION_FAILED,
        BUDGET_EXHAUSTED,
        NO_PROGRESS,
        LLM_ERROR,
    )


class AgentReflection(BaseModel):
    """情节记忆里的一条教训。

    一行 = 一次失败总结出来的一条"我上次栽在这儿,下次该怎么做"。
    """

    __tablename__ = "agent_reflections"

    # === 归属 ===
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )

    # === 作用域(lesson 03 scope 政策)===
    scope: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False)
    #: 任务类名 —— 即使 scope 是 user,也要记住这条教训属于哪类任务。
    task_class: Mapped[str] = mapped_column(String(128), nullable=False, index=True)

    agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)

    # === 试次(lesson 03:TTL 按试次计数,不按墙钟)===
    #: 来源试次标识 —— ``agent_runs.run_id``(trace_id 同源)。
    trial_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    #: 写下这条教训时的作用域内试次序号。
    trial_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: 还能活多少次试次(默认 10;课程建议值)。
    ttl_trials: Mapped[int] = mapped_column(Integer, nullable=False, default=10)

    # === 内容 ===
    content: Mapped[str] = mapped_column(Text, nullable=False)
    #: 触发这次反思的失败类型,见 ``FailureKind``。
    failure_kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    #: 评估器给的分数(如果有)—— 低于阈值才允许反思。
    evaluator_score: Mapped[float | None] = mapped_column(Float, nullable=True)

    # === 失效(去重淘汰 / 压缩合并时用;行留着可审计)===
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    invalidated_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    __table_args__ = (
        # 主读取路径:按作用域取最近若干条,再按试次序号判 TTL。
        Index(
            "idx_ar_scope_seq",
            "tenant_id",
            "scope",
            "scope_key",
            "trial_seq",
        ),
        Index("idx_ar_task_class", "tenant_id", "task_class", "created_at"),
    )

    def __repr__(self) -> str:
        return (
            f"<AgentReflection(id={self.id}, scope={self.scope!r}, "
            f"scope_key={self.scope_key!r}, seq={self.trial_seq}, "
            f"kind={self.failure_kind!r})>"
        )


class AgentReflectionCounter(BaseModel):
    """作用域内的试次计数器。

    课程 lesson 03:"Reflections expire after N trials" —— **试次**才是
    TTL 的单位。计数器的语义是"这个作用域已经试过多少次",每跑完一次
    任务就 +1;教训的存活期用 ``当前试次 - 写下时的试次`` 算。
    """

    __tablename__ = "agent_reflection_counters"

    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False
    )
    scope: Mapped[str] = mapped_column(String(20), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False)
    trial_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "scope",
            "scope_key",
            name="uq_arc_scope",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<AgentReflectionCounter(scope={self.scope!r}, "
            f"scope_key={self.scope_key!r}, trial_seq={self.trial_seq})>"
        )


__all__ = [
    "AgentReflection",
    "AgentReflectionCounter",
    "FailureKind",
    "ReflectionScope",
]
