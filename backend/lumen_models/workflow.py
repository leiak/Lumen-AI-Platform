from datetime import datetime
from typing import TYPE_CHECKING, List

from sqlalchemy import String, Text, Integer, ForeignKey, JSON, DateTime, Index, Boolean
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func
from lumen_models.base import BaseModel

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查器解析前向引用
    from lumen_models.embedding_call_log import EmbeddingCallLog
    from lumen_models.llm_call_log import LLMCallLog
    from lumen_models.tenant import Tenant


class Workflow(BaseModel):
    __tablename__ = "workflows"

    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    definition: Mapped[dict] = mapped_column(JSON, nullable=False)  # DAG definition
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )
    is_active: Mapped[bool | None] = mapped_column(Boolean, default=True)
    # 2.1 B.1 (2026-09-08): current "保存即 version +1" counter.
    # 服务器侧 ground truth,跟 ``WorkflowVersion`` 表的 max(version)
    # 同步;前端只读。Default=0 让 pre-2.1 老 workflow bootstrap 后才
    # 升到 1(走 ``bootstrap_workflow_versions()`` 一次性补 baseline),
    # 避免 PUT 老 workflow 时跳号。新 workflow create_workflow 直接写
    # ``version=1``,然后 bootstrap 看到已有 version row 跳过。
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    tenant: Mapped["Tenant"] = relationship("Tenant", backref="workflows")
    runs: Mapped[List["WorkflowRun"]] = relationship(
        "WorkflowRun", back_populates="workflow", cascade="all, delete-orphan"
    )
    # 版本快照 / 定时调度:补 cascade("all, delete-orphan")。
    #
    # 之前这两个 relationship 是子表侧 ``backref="versions"`` 建的,**没挂
    # cascade** → SQLAlchemy 删除 Workflow 时走默认行为:把子行的
    # ``workflow_id`` 置成 NULL。而 workflow_versions.workflow_id /
    # workflow_schedules.workflow_id 都是 ``nullable=False`` → DELETE 直接
    # 报 MySQL 1048("Column 'workflow_id' cannot be null")。
    #
    # 后果:前端工作流列表的「删除」按钮 100% 500(只要该工作流有版本快照,
    # 而"保存即 version +1"保证每个工作流都有)。这是上线阻断级缺陷。
    #
    # 修法与 ``runs`` 一致:让 ORM 主动 DELETE 子行,而不是置 NULL。
    # DB 层 FK 是 NO ACTION,不能靠 DB cascade(要 DDL,改 schema 风险大)。
    versions: Mapped[List["WorkflowVersion"]] = relationship(
        "WorkflowVersion", back_populates="workflow", cascade="all, delete-orphan"
    )
    schedules: Mapped[List["WorkflowSchedule"]] = relationship(
        "WorkflowSchedule", back_populates="workflow", cascade="all, delete-orphan"
    )


class WorkflowRun(BaseModel):
    __tablename__ = "workflow_runs"

    workflow_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("workflows.id"), nullable=False, index=True
    )
    status: Mapped[str | None] = mapped_column(String(20), default="pending")  # pending, running, completed, failed, cancelled
    # "manual" = POST /workflows/{id}/run or /execute, "scheduled" = cron fire.
    # server_default backfills existing rows created before the column was
    # added (see app.core.database.ensure_workflow_runs_trigger_source).
    trigger_source: Mapped[str] = mapped_column(
        String(20), nullable=False, default="manual", server_default="manual"
    )
    input_data: Mapped[dict | None] = mapped_column(JSON)
    output_data: Mapped[dict | None] = mapped_column(JSON)
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    workflow: Mapped["Workflow"] = relationship("Workflow", back_populates="runs")
    node_runs: Mapped[List["WorkflowNodeRun"]] = relationship(
        "WorkflowNodeRun", back_populates="run", cascade="all, delete-orphan"
    )
    # M30b-d follow-up (2026-06-19): ``LLMCallLog`` / ``EmbeddingCallLog`` 是 M27
    # ship 的 LLM / embedding 调用级日志,每个 row 用 ``workflow_run_id`` 软链回
    # ``WorkflowRun``。DB 层 FK 没 ON DELETE CASCADE,MCP 禁 DDL 无法直接改 schema
    # (CLAUDE.md §1);改走 ORM 层 cascade,在 ``WorkflowService.delete_workflow``
    # 触发 ``db.delete(workflow)`` 时,SQLAlchemy 先 DELETE FROM llm_call_logs
    # WHERE workflow_run_id IN (...) 再删 WorkflowRun,避开 FK 1451。
    # 关键: ``passive_deletes=False``(默认)— 显式声明,让 SQLAlchemy 主动发 SQL
    # 删子记录。之前用 ``passive_deletes=True`` 告诉 SA "DB 已配 cascade,别管",
    # 但实际 DB 没配,结果 SA 啥也不发,FK 1451 立刻撞上。
    llm_call_logs: Mapped[List["LLMCallLog"]] = relationship(
        "LLMCallLog",
        primaryjoin="WorkflowRun.id == foreign(LLMCallLog.workflow_run_id)",
        cascade="all, delete-orphan",
        passive_deletes=False,
    )
    embedding_call_logs: Mapped[List["EmbeddingCallLog"]] = relationship(
        "EmbeddingCallLog",
        primaryjoin="WorkflowRun.id == foreign(EmbeddingCallLog.workflow_run_id)",
        cascade="all, delete-orphan",
        passive_deletes=False,
    )


class WorkflowNodeRun(BaseModel):
    """Tracks execution status of individual nodes within a workflow run"""
    __tablename__ = "workflow_node_runs"

    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("workflow_runs.id"), nullable=False, index=True
    )
    node_id: Mapped[str] = mapped_column(String(100), nullable=False)  # Node ID from DAG definition
    node_type: Mapped[str] = mapped_column(String(50), nullable=False)  # input, agent, condition, parallel, output
    status: Mapped[str | None] = mapped_column(String(20), default="pending")  # pending, running, completed, failed, skipped
    input_data: Mapped[dict | None] = mapped_column(JSON)
    output_data: Mapped[dict | None] = mapped_column(JSON)
    error_message: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    execution_order: Mapped[int | None] = mapped_column(Integer, nullable=True)  # Order in which node was executed

    run: Mapped["WorkflowRun"] = relationship("WorkflowRun", back_populates="node_runs")

    __table_args__ = (
        Index("idx_node_run_run_node", "run_id", "node_id", unique=True),
    )

    def __repr__(self):
        return f"<WorkflowNodeRun(run_id={self.run_id}, node_id={self.node_id}, status={self.status})>"


class WorkflowVersion(BaseModel):
    """M30b 2.0 (2026-09-07): workflow definition version history.

    2.0 only adds the schema + list endpoint; the "保存即 version +1" trigger
    lands in 2.1. Bootstrap seeds one baseline row per workflow so the UI can
    render diff placeholders without 404.
    """
    __tablename__ = "workflow_versions"

    workflow_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("workflows.id"), nullable=False, index=True
    )
    # Monotonic per workflow, starting from 1.
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    # Full JSON snapshot of ``Workflow.definition`` at the time of the
    # version.  Stored as JSON for cross-version diff rendering; the
    # cost is bounded because the executor keeps definitions under a
    # few hundred KB even for large graphs.
    definition_snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    # Optional human-readable change summary, set by the user or the
    # system. ``nullable=True`` to match the bootstrap baseline row.
    change_summary: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_by_user_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True
    )

    workflow: Mapped["Workflow"] = relationship("Workflow", back_populates="versions")

    __table_args__ = (
        # 同一 workflow 内 version 唯一;不同 workflow 可独立计数。
        Index("idx_workflow_version_unique", "workflow_id", "version", unique=True),
    )


class WorkflowSchedule(BaseModel):
    """Stores scheduled execution configurations for workflows"""
    __tablename__ = "workflow_schedules"

    workflow_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("workflows.id"), nullable=False, index=True
    )
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    cron_expression: Mapped[str] = mapped_column(String(100), nullable=False)  # e.g., "0 9 * * *" for daily at 9am
    input_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # Optional fixed input for scheduled runs
    is_active: Mapped[bool | None] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    workflow: Mapped["Workflow"] = relationship("Workflow", back_populates="schedules")

    __table_args__ = (
        Index("idx_schedule_workflow_active", "workflow_id", "is_active"),
    )
