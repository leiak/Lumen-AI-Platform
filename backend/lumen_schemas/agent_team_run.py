"""Schemas for the AgentRun API surface (M39 T1.10 + P2-5).

``AgentRun`` 是一次团队对话 run 的持久化记录(表 ``agent_team_runs``)。
它串起三件事:LangGraph checkpoint(跨进程 resume 的载体)、messages
(``messages.run_id``)、HiTL 决策(``interrupt_payload``)。

设计见 docs-internal/superpowers/specs/2026-09-29-multi-agent-team-upgrade-design.md §4.3-4.4。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from lumen_schemas.agent_team import WorkerOutput


# HiTL 两个中断点:
# - "plan"   —— decide_routing 之后、worker 扇出之前(用户审计划)
# - "result" —— worker 跑完、aggregate 之前(用户确认进入聚合)
InterruptPhase = Literal["plan", "result"]

# resume action:
# - approve          —— 计划通过,继续跑 worker
# - modify           —— 计划改(重选 worker / 换聚合 prompt)
# - reject           —— 用户否决,run 直接取消
# - approve_aggregate —— 确认进入聚合
ResumeAction = Literal[
    "approve", "modify", "reject", "approve_aggregate", "retry_worker",
]


class AgentRunStatus:
    """AgentRun 生命周期状态(与 ``lumen_models.agent_team_run`` 对齐的字符串常量)。

    这里再抄一份常量是给 schema / 前端用的;ORM 侧是权威定义。
    """

    RUNNING = "running"
    AWAITING_PLAN = "awaiting_plan"
    AWAITING_RESULT = "awaiting_result"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    ALL = (
        RUNNING, AWAITING_PLAN, AWAITING_RESULT,
        COMPLETED, FAILED, CANCELLED,
    )


class InterruptPayload(BaseModel):
    """HiTL 中断时挂载的 payload —— 前端据此渲染审批控件。"""

    phase: InterruptPhase
    manager_reasoning: Optional[str] = None
    # phase=plan:用户可勾选的 worker(member_id)+ 可改的聚合 prompt
    proposed_workers: List[int] = Field(default_factory=list)
    proposed_aggregator_prompt: Optional[str] = None
    # phase=result:各 worker 的产出(用户改选后可能与实际不同)
    worker_outputs: List[WorkerOutput] = Field(default_factory=list)
    proposed_final_answer: Optional[str] = None
    # 用户已经做出的决策(approve / modify / reject …),None = 还没决
    decision: Optional[Dict[str, Any]] = None


class AgentRunCreate(BaseModel):
    """``POST /agent-teams/{team_id}/runs`` 的请求体。"""

    message: str
    conversation_id: Optional[int] = None
    route_policy: Optional[str] = None
    member_ids: Optional[List[int]] = None
    # HiTL(人在环中)开关:True = 跑 worker 前要用户审批计划、聚合前要用户
    # 确认结果;False = 一路跑到底(仍然有 checkpoint,只是不中断)。
    #
    # 默认 True —— M39 的设计就是 HiTL 优先。但**前端还没接**这条线之前,
    # 客户端可以显式关掉,一次 stream 就拿到最终答案(不然 run 会停在
    # awaiting_plan 等人点批准)。checkpointer 与 HiTL 是两件事:关掉
    # HiTL 仍然有持久化 checkpoint(可做时间旅行 / 崩溃恢复)。
    enable_hil: bool = True


class AgentRunResumeRequest(BaseModel):
    """``POST /agent-teams/{team_id}/runs/{run_id}/resume`` 的请求体。"""

    action: ResumeAction
    payload: Optional[Dict[str, Any]] = None


class AgentRunResponse(BaseModel):
    """``AgentRun`` 对外的 wire 形状。"""

    id: int
    team_id: int
    conversation_id: int
    user_id: int
    status: str
    thread_id: str
    checkpoint_ns: str
    latest_checkpoint_id: Optional[str] = None
    interrupt_payload: Optional[InterruptPayload] = None
    final_answer: Optional[str] = None
    msg_metadata: Optional[Dict[str, Any]] = None
    token_count: int = 0
    latency_ms: int = 0
    error_message: Optional[str] = None
    awaiting_since_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class CheckpointSummary(BaseModel):
    """单个 LangGraph checkpoint 的摘要(时间旅行面板用)。"""

    checkpoint_id: str
    parent_checkpoint_id: Optional[str] = None
    step: int
    source: Optional[str] = None
    next_nodes: List[str] = Field(default_factory=list)
    created_at: Optional[datetime] = None
