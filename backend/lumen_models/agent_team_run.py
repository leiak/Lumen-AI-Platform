"""AgentRun ORM — one full lifecycle of a team-chat invocation.

每条 AgentRun 串起 checkpoint、messages、HiTL 决策,是 M39 多 agent 协作
升级后的主线实体;Conversation 退化为"用户视角的同一对话",T1.6 会给
Conversation 加 `last_run_id` FK 反指回这里。

设计见 docs-internal/superpowers/specs/2026-09-29-multi-agent-team-upgrade-design.md §3.1。
"""
from datetime import datetime

from sqlalchemy import (
    String,
    Text,
    Integer,
    ForeignKey,
    JSON,
    DateTime,
    Index,
)
from sqlalchemy.orm import Mapped, mapped_column

from lumen_models.base import BaseModel


class AgentRunStatus:
    """AgentRun 生命周期状态枚举(字符串值,与 DB 列对齐)。

    状态机转换:
      running → awaiting_plan / awaiting_result / completed / failed / cancelled
      awaiting_plan → running(用户提交 plan)/ cancelled
      awaiting_result → running(用户确认 result)/ cancelled
      completed / failed / cancelled 为终态
    """

    RUNNING = "running"
    AWAITING_PLAN = "awaiting_plan"
    AWAITING_RESULT = "awaiting_result"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    ALL = (RUNNING, AWAITING_PLAN, AWAITING_RESULT, COMPLETED, FAILED, CANCELLED)


class AgentRun(BaseModel):
    __tablename__ = "agent_team_runs"

    team_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("agent_teams.id"), nullable=False
    )
    conversation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("conversations.id"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False
    )
    # LangGraph thread_id:同一用户同一对话复用同一 thread,run 之间共享 checkpoint namespace
    thread_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # LangGraph checkpoint namespace,空串表示默认 namespace
    checkpoint_ns: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default=AgentRunStatus.RUNNING
    )
    # HiTL 中断时挂载的 payload(plan 草稿 / result 候选),resume 时读回
    interrupt_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    final_answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 自由 metadata(run 级别 token 用量之外的元信息,如 plan_version / model_used)
    msg_metadata: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 最近一次 checkpoint id,用于 resume 时快速定位
    latest_checkpoint_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # HiTL 中断起始时刻,UI 展示"等待用户审批已 X 秒"
    awaiting_since_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 累计 token 用量(run 级,覆盖所有 node)
    token_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # run 总耗时(毫秒),completed 时填写
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # P2-6 retention 软删标记 —— 与单 agent 的 ``agent_runs.archived_at``
    # 同款:超过保留期(30 天)先归档,90 天后硬删。retention cron 的扫描是
    # ``WHERE created_at < :cutoff AND archived_at IS NULL``。
    archived_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # 客户端幂等键(``POST /runs`` 的 ``Idempotency-Key`` 头)。
    #
    # 客户端超时重试是最常见的触发场景:第一个请求其实已经在服务端建好了
    # run,只是响应没回来,客户端重发 → 第二个 run + 第二条 Conversation,
    # 而只有被 stream 的那个会有消息 → 另一条永远空转但污染会话列表。
    #
    # 同一租户内同一个 key 只允许有一条 run(唯一索引
    # ``uq_run_tenant_client_run_id``);没有 key 的请求存 NULL —— MySQL
    # 唯一索引里多个 NULL 互不冲突。
    client_run_id: Mapped[str | None] = mapped_column(String(128), nullable=True)

    # 跨进程执行租约的持有者 token(评审 新发现①)。
    #
    # 进程内的 ``threading.Lock``(runner._RUN_LOCKS)只挡得住**同一个
    # uvicorn worker 进程内**的并发;多 worker / 多副本部署时,两个进程
    # 可以同时执行同一个 run —— 同一个 ``thread_id`` → LangGraph
    # checkpoint 互相覆盖 + 重复写 message + 重复落终态。
    #
    # 这里把"谁在执行这条 run"记在 MySQL 里,用一行 UPDATE 做 CAS
    # (见 ``lumen_services/agents/exec_gate.py``)。NULL = 没人执行。
    #
    # run 到达终态(含 HiTL 中断的 ``awaiting_*``)时清空。
    exec_owner: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        # 按 (tenant_id, thread_id) 高频查同一线程的所有 run(resume 场景)
        Index("idx_run_thread", "tenant_id", "thread_id"),
        # 按团队 + 状态 + 时间查 run 列表(dashboard / 监控)
        Index("idx_run_team_status", "team_id", "status", "created_at"),
        # P2-6 retention 软删扫描:WHERE created_at < ? AND archived_at IS NULL。
        # 列序"等值列在前、范围列在后" —— archived_at 是等值条件。
        Index("idx_atr_archived", "archived_at", "created_at"),
        # run 列表页的主查询形状:WHERE team_id = ? AND tenant_id = ?
        # AND archived_at IS NULL ORDER BY created_at DESC。
        # 三个等值列在前、排序列在后 → 索引可以同时吃掉 WHERE 和 ORDER BY,
        # 避免 filesort + limit 的全量排序。旧索引
        # ``idx_run_team_status(team_id, status, created_at)`` 的 status
        # 夹在中间且不在 WHERE 里,``idx_atr_archived`` 又不含
        # team/tenant → 多租户下退化成全表扫。
        Index(
            "idx_run_team_tenant_arch_created",
            "team_id",
            "tenant_id",
            "archived_at",
            "created_at",
        ),
        # 幂等键唯一约束:同一租户内同一个 client_run_id 只允许一条 run。
        # NULL(没带 Idempotency-Key 的请求)在 MySQL 唯一索引里互不冲突。
        Index(
            "uq_run_tenant_client_run_id",
            "tenant_id",
            "client_run_id",
            unique=True,
        ),
    )

    def __repr__(self) -> str:
        return f"<AgentRun(id={self.id}, thread_id={self.thread_id!r}, status={self.status!r})>"
