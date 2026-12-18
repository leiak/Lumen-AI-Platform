"""LangGraph 1.0 StateGraph for AgentTeam multi-agent orchestration.

Replaces TeamService.run()'s 225-line hand-rolled if/else pipeline with
the official LangGraph 1.0 multi-agent pattern:

  START → load_context → decide_routing → [Send fan-out run_worker] →
           conditional (1 worker → skip, >1 → aggregate) → persist → END

State is a TypedDict (JSON-serializable; ORM objects are model_dump()'d
before entry). DB session is injected via config["configurable"]["db"]
to keep the state pure (LangGraph state must be JSON-serializable for
checkpointer compatibility).

P2-5: ``build_team_graph(checkpointer=...)`` 接上 LangGraph checkpointer
(PostgresSaver),HiTL 中断**只在挂了 checkpointer 时**才开启 —— 没有
持久化就没有 resume,静态中断只会让图静默停在半路(返回半截 state)。
See docs/superpowers/specs/2026-06-14-agent-team-state-graph-refactor-design.md
for full design rationale.
"""
from __future__ import annotations

import json
import logging
import operator
import uuid
from datetime import datetime
from typing import Annotated, Any, Dict, List, Optional

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from sqlalchemy.orm import Session
from typing_extensions import TypedDict

from lumen_core.database import SessionLocal
from lumen_core.llm_call_context import LLMCallContext, set_call_context, reset_call_context
from lumen_models.agent import Agent
from lumen_models.chat import Conversation, Message
from lumen_services.agent_service import AgentService
from lumen_services.agent_security import SOURCE_RETRIEVED_FILE, tag_content
from lumen_services.agents.manager import ManagerDecider, select_workers_by_policy
from lumen_services.agents.team import (
    DEFAULT_AGGREGATOR_PROMPT,
    resolve_team_conversation,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# State schema
# ---------------------------------------------------------------------------

class TeamRunState(TypedDict, total=False):
    # --- input (TeamService.run injects) ---
    team_id: int
    tenant_id: int
    user_id: int
    user_message: str
    request_conversation_id: Optional[int]
    request_member_ids: Optional[List[int]]
    request_route_policy: Optional[str]
    # P2-5: 本次 run 的 AgentRun.id。给了 → load_context / persist 写的
    # message 挂上 run_id(``messages.run_id`` FK),前端能把一条 run 的
    # 消息串起来;没给(legacy /chat 路径)→ 不挂。
    run_id: Optional[int]

    # --- loaded (load_context) ---
    team: Dict[str, Any]
    manager: Dict[str, Any]
    # member_id -> {"member_id": int, "agent_dict": {...}, "role": str|None}
    workers_by_id: Dict[int, Dict[str, Any]]
    history: List[Dict[str, str]]
    manager_kb_history_entry: List[Dict[str, str]]
    conversation: Dict[str, Any]
    user_message_db_id: int

    # --- decided (decide_routing) ---
    policy: str
    chosen_member_ids: List[int]
    manager_reasoning: Optional[str]
    aggregator_prompt_override: Optional[str]

    # --- executed (run_worker fan-out, reducer-merged) ---
    worker_outputs: Annotated[List[Dict[str, Any]], operator.add]
    # ``route_to_workers`` 用 Send API 给**每个** worker 注入自己那份 state,
    # 里面带上被选中的 member_id —— ``run_worker`` 靠它挑 agent。
    chosen_member_id: int

    # --- aggregated (aggregate) ---
    final_answer: Optional[str]

    # --- output (TeamService.run reads) ---
    routing_decision: List[int]
    conversation_id: int


# ---------------------------------------------------------------------------
# Serialization helpers (ORM → JSON-safe dict)
# ---------------------------------------------------------------------------

def _agent_to_dict(agent: Agent) -> Dict[str, Any]:
    """ORM Agent → JSON-serializable dict.

    We deliberately do NOT round-trip every column — only the ones the
    nodes actually need. Anything missing can be re-fetched via the
    injected DB session when a node needs the live ORM (e.g. when
    ``AgentService.chat`` rebuilds the agent from DB).
    """
    return {
        "id": agent.id,
        "tenant_id": agent.tenant_id,
        "name": agent.name,
        "description": agent.description,
        "prompt_template": agent.prompt_template,
        "model_name": agent.model_name,
        "temperature": agent.temperature,
        "is_active": bool(agent.is_active),
        "memory_policy": agent.memory_policy,
        "tool_choice": agent.tool_choice,
        "allowed_tools": list(agent.allowed_tools or []),
    }


def _team_to_dict(team) -> Dict[str, Any]:
    return {
        "id": team.id,
        "tenant_id": team.tenant_id,
        "name": team.name,
        "description": team.description,
        "is_active": bool(team.is_active),
        "route_policy": team.route_policy,
        "aggregator_prompt": team.aggregator_prompt,
    }


def _conv_to_dict(conv: Conversation) -> Dict[str, Any]:
    return {
        "id": conv.id,
        "title": conv.title,
        "user_id": conv.user_id,
        "tenant_id": conv.tenant_id,
        "team_id": conv.team_id,
    }


def node_summary(node_name: str, state_delta: Optional[dict]) -> Dict[str, Any]:
    """Project a graph node's state delta to a small SSE-friendly summary.

    纯函数(无 DB / 无 LLM),legacy ``/chat/stream`` 与 P2-5 的
    ``/runs/{rid}/stream`` 共用同一份投影 —— 两边的"执行过程"折叠区
    展示同样的字段,前端能复用一套渲染逻辑。

    注意 ``state_delta`` 可能是 ``None``:LangGraph 对"空更新"的节点
    (比如 ``plan_review`` 返回 ``{}``)会把 update 发成 ``None`` 而不是
    ``{}``,直接 ``.keys()`` 会炸 AttributeError。
    """
    delta = state_delta or {}
    if node_name == "load_context":
        return {
            "conversation_id": (delta.get("conversation") or {}).get("id"),
            "workers_count": len(delta.get("workers_by_id") or {}),
        }
    if node_name == "decide_routing":
        return {
            "policy": delta.get("policy"),
            "chosen_count": len(delta.get("chosen_member_ids") or []),
            "manager_reasoning": delta.get("manager_reasoning"),
        }
    if node_name == "run_worker":
        outputs = delta.get("worker_outputs") or []
        if outputs:
            wo = outputs[0]
            return {
                "member_id": wo.get("member_id"),
                "agent_id": wo.get("agent_id"),
                "agent_name": wo.get("agent_name"),
                "response_preview": (wo.get("response") or "")[:200],
            }
        return {"error": "run_worker emitted no outputs"}
    if node_name == "aggregate":
        return {
            "final_answer_preview": (delta.get("final_answer") or "")[:200],
        }
    if node_name == "persist":
        return {
            "conversation_id": delta.get("conversation_id"),
            "routing_decision": delta.get("routing_decision"),
            "final_answer": delta.get("final_answer"),
        }
    return {"delta_keys": list(delta.keys())}


# ---------------------------------------------------------------------------
# Node functions
# ---------------------------------------------------------------------------

def _get_db(config: RunnableConfig):
    """Read the DB session injected via config['configurable']['db']."""
    return config["configurable"]["db"]


def load_context(state: TeamRunState, config: RunnableConfig) -> dict:
    """Step 1-7: load team / manager / workers / conv / user_msg / history / KB context.

    Side effect: persists the user message to DB (mirrors the original
    ``TeamService.run`` L282-313). Throws ValueError on bad team / conv
    / no active workers so the endpoint layer can map to 400.
    """
    db = _get_db(config)
    from lumen_models.agent_team import AgentTeam  # local import to avoid cycle at module load
    from lumen_services.agent_rag import build_agent_kb_context

    team = db.query(AgentTeam).filter(
        AgentTeam.id == state["team_id"],
        AgentTeam.tenant_id == state["tenant_id"],
    ).first()
    if not team or not team.is_active:
        raise ValueError("Team not found or inactive")

    # --- resolve / create team conversation ---
    # P2-5: 解析逻辑收敛到 ``resolve_team_conversation`` —— ``TeamRunner``
    # 也调它(run 记录要 NOT NULL 的 conversation_id),两份 ownership 过滤
    # 条件必须完全一致,否则会出现"run 挂 A 对话、message 写 B 对话"。
    conv = resolve_team_conversation(
        db,
        team_id=state["team_id"],
        tenant_id=state["tenant_id"],
        user_id=state["user_id"],
        conversation_id=state.get("request_conversation_id"),
        title_seed=(state["user_message"] or "")[:50],
    )

    # --- persist user message ---
    #
    # **这里必须立刻 commit**(评审 中-8):整张图可能跑好几分钟,把所有
    # 写入留在一个事务里会把行锁按住几分钟 —— reaper 的兜底 UPDATE
    # 会被卡住,run 也就永远收敛不掉。用户消息是"请求",先落库没问题:
    # 失败时它会被 ``drop_orphan_user_message`` 补偿清掉(用户输入本身
    # 还在 run 的 ``msg_metadata["request"]`` 里)。
    #
    # 真正要求原子的是 **assistant message + run 终态** —— 那一对由
    # ``persist`` 节点只 flush 不 commit + ``TeamRunner._finalize_run``
    # 一起提交来保证。
    user_msg = Message(
        conversation_id=conv.id, role="user", content=state["user_message"],
        run_id=state.get("run_id"),
    )
    db.add(user_msg)
    db.commit()
    db.refresh(user_msg)

    # --- load history (exclude the just-persisted user msg) ---
    all_msgs = (
        db.query(Message)
        .filter(Message.conversation_id == conv.id)
        .order_by(Message.created_at.asc())
        .all()
    )
    history_payload: List[Dict[str, str]] = [
        {"role": m.role, "content": m.content}
        for m in all_msgs
        if m.id != user_msg.id
    ]

    # --- load manager ---
    manager = db.query(Agent).filter(
        Agent.id == team.manager_agent_id,
        Agent.tenant_id == state["tenant_id"],
    ).first()
    if not manager:
        raise ValueError("Manager agent not found")

    # --- M21: manager KB context (manager's KBs = team's shared facts) ---
    manager_kb_context = build_agent_kb_context(
        manager.id, state["user_message"], db,
    )
    # P1-4:知识库片段打来源标签 —— 数据,不是指令。
    manager_kb_history_entry: List[Dict[str, str]] = (
        [{
            "role": "system",
            "content": tag_content(manager_kb_context, SOURCE_RETRIEVED_FILE),
        }]
        if manager_kb_context else []
    )

    # --- load workers (active members only) ---
    members = [m for m in (team.members or []) if m.is_active]
    requested_member_ids = state.get("request_member_ids")
    if requested_member_ids:
        wanted = set(requested_member_ids)
        members = [m for m in members if m.id in wanted]
    if not members:
        raise ValueError("Team has no active worker members")

    workers_by_id: Dict[int, Dict[str, Any]] = {}
    for m in members:
        agent = db.query(Agent).filter(
            Agent.id == m.agent_id,
            Agent.tenant_id == state["tenant_id"],
        ).first()
        if agent and agent.is_active:
            workers_by_id[m.id] = {
                "member_id": m.id,
                "agent_dict": _agent_to_dict(agent),
                "role": m.role,
            }
    if not workers_by_id:
        raise ValueError("None of the configured worker agents are available")

    return {
        "team": _team_to_dict(team),
        "manager": _agent_to_dict(manager),
        "workers_by_id": workers_by_id,
        "history": history_payload,
        "manager_kb_history_entry": manager_kb_history_entry,
        "conversation": _conv_to_dict(conv),
        "user_message_db_id": user_msg.id,
    }


def plan_review(state: TeamRunState, config: RunnableConfig) -> dict:
    """Virtual node — HiTL 的"计划审批"落点。

    **中断**由 ``interrupt_before=["plan_review"]``(在 ``build_team_graph``
    .compile 里)驱动 —— 静态中断,只在挂了 checkpointer 时才启用(见
    ``build_team_graph``)。没有持久化就没有 resume,中断只会让图静默停在
    半路。

    **消费决策**是这个节点的活:静态中断(``interrupt_before``)不会把
    ``Command(resume=...)`` 的值交给节点 —— LangGraph 只是把被中断的节点
    **重新执行一遍**,resume 值无处可读。所以用户决策只能走 DB:
    ``POST /runs/{rid}/resume`` 把 decision 写进
    ``AgentRun.interrupt_payload['decision']``,本节点在这里读回来。

    决策形态:
      - ``approve``  → 不改 state,继续跑 worker;
      - ``modify``   → 改 ``chosen_member_ids``(重选 worker)+
        ``aggregator_prompt_override``(换聚合 prompt);
      - ``reject``   → resume 端点直接把 run 置 cancelled,图不再续跑,
        本节点不会被执行。

    注意 ``chosen_member_ids`` 必须改在这里而不是在 resume 端点 —— 扇出
    的条件边 ``route_to_workers`` 是在**本节点之后**才求值的,只有节点
    返回的 state 改动能影响它。
    """
    run_id = state.get("run_id")
    if not run_id:
        return {}
    db = _get_db(config)
    from lumen_models.agent_team_run import AgentRun

    run = db.query(AgentRun).filter(
        AgentRun.id == run_id,
        # 租户过滤:只按主键查等于"全库搜一条 id 相同的 run"——
        # 别的租户只要撞上同一个 id(比如测试库里 id 复用),就能读到
        # 它的 interrupt_payload['decision']。state 里带 tenant_id
        # (load_context 查 team / agent 时就在用),这里一并带上。
        AgentRun.tenant_id == state["tenant_id"],
    ).first()
    if run is None:
        # 查不到 = run 不存在,或者不属于这个租户 —— 两种情况都
        # 不该带着决策往下走(没有 modify 就没有 state 改动,图按
        # 原计划继续跑)。跟"读不到就当没有决策"是同一个语义。
        return {}
    payload = run.interrupt_payload or {}
    decision = payload.get("decision") or {}
    if decision.get("action") != "modify":
        return {}

    updates: Dict[str, Any] = {}
    workers = decision.get("workers")
    if workers:
        # 只接受 team 里真实存在的 member —— 前端可以传任意 id,不能让脏
        # id 进扇出(会在 run_worker 里 KeyError)。
        valid = set(state.get("workers_by_id", {}).keys())
        picked = [int(w) for w in workers if int(w) in valid]
        if picked:
            updates["chosen_member_ids"] = picked
    agg_prompt = decision.get("aggregator_prompt")
    if agg_prompt:
        updates["aggregator_prompt_override"] = agg_prompt
    return updates


def decide_routing(state: TeamRunState, config: RunnableConfig) -> dict:
    """Step 8-9: ManagerDecider OR policy, defensive fallback to all members."""
    db = _get_db(config)
    policy = (
        state.get("request_route_policy")
        or state["team"].get("route_policy")
        or "manager_decides"
    )

    workers_seq: List[Agent] = [
        Agent(**w["agent_dict"]) for w in state["workers_by_id"].values()
    ]

    # M26: route the manager call (whether ManagerDecider.ask or the
    # deterministic policy path) through an LLMCallContext so the
    # LoggingChatModel wrapper in model_loader writes an LLMCallLog row.
    # The root trace_id is read from config["configurable"]["trace_id"],
    # set by the graph entry-point (TeamService.run or api/v1/agent_team.py).
    trace_id = config["configurable"].get("trace_id") or str(uuid.uuid4())
    parent_call_id = config["configurable"].get("root_call_id") or trace_id
    manager_agent_id = state["manager"].get("id") if state.get("manager") else None
    ctx_token = set_call_context(LLMCallContext(
        call_id=str(uuid.uuid4()),
        trace_id=trace_id,
        parent_call_id=parent_call_id,
        call_type="team.manager_decision",
        call_index=0,
        tenant_id=state["tenant_id"],
        user_id=state.get("user_id"),
        team_id=state["team_id"],
        agent_id=manager_agent_id,
        conversation_id=state.get("request_conversation_id"),
    ))
    try:
        if policy == "manager_decides":
            manager = Agent(**state["manager"])
            manager_history = (
                state["manager_kb_history_entry"] + (state["history"] or [])
            )
            decision = ManagerDecider(manager).ask(
                db=db,
                tenant_id=state["tenant_id"],
                user_message=state["user_message"],
                workers=workers_seq,
                history=manager_history or None,
            )
            chosen_set = set(decision.chosen_agent_ids)
            chosen_member_ids = [
                mid for mid, w in state["workers_by_id"].items()
                if w["agent_dict"]["id"] in chosen_set
            ]
            manager_reasoning = decision.reasoning
            aggregator_prompt_override = decision.aggregator_prompt
        else:
            # Deterministic policy (first_match / round_robin / unknown).
            chosen_agent_ids = select_workers_by_policy(
                policy, workers_seq,
                user_message=state["user_message"],
                routes=[],
            )
            chosen_member_ids = [
                mid for mid, w in state["workers_by_id"].items()
                if w["agent_dict"]["id"] in set(chosen_agent_ids)
            ]
            manager_reasoning = f"policy={policy}"
            aggregator_prompt_override = None
    finally:
        reset_call_context(ctx_token)

    # Defensive: never produce an empty routing decision
    if not chosen_member_ids:
        chosen_member_ids = list(state["workers_by_id"].keys())

    return {
        "policy": policy,
        "chosen_member_ids": chosen_member_ids,
        "manager_reasoning": manager_reasoning,
        "aggregator_prompt_override": aggregator_prompt_override,
    }


def run_worker(state: TeamRunState, config: RunnableConfig) -> dict:
    """Step 10: Run ONE worker. Called once per chosen_member_id via Send API.

    `state["chosen_member_id"]` is injected by `route_to_workers` conditional
    edge (one Send per chosen worker). Returns a list with ONE WorkerOutput
    dict; the reducer (operator.add) will concat all parallel results.

    Errors are caught and returned as a sentinel response so the graph
    does not abort on a single worker failure (mirrors current behavior).
    """
    # P2-5: the ``Send`` fan-out branches run **concurrently** (LangGraph
    # dispatches sync nodes to a thread pool). The request-scoped session in
    # ``config['configurable']['db']`` is NOT thread-safe: two workers
    # issuing queries on the same MySQL connection interleave their packets
    # and the server aborts the connection ("Packet sequence number wrong"
    # / InterfaceError), which then poisons the request session for every
    # later node (``persist`` → PendingRollbackError → HTTP 500).
    # Give each worker its own session so the fan-out is parallel-safe.
    db = SessionLocal()
    member_id = state["chosen_member_id"]
    worker = state["workers_by_id"][member_id]
    agent = Agent(**worker["agent_dict"])

    # M26: per-worker LLMCallContext. All workers share the same trace_id
    # (under the root call) but each gets its own call_id so the UI can
    # distinguish them. call_index encodes the worker's position in the
    # fan-out order (member_id order in state["chosen_member_ids"]).
    trace_id = config["configurable"].get("trace_id") or str(uuid.uuid4())
    parent_call_id = config["configurable"].get("root_call_id") or trace_id
    chosen_ids = state.get("chosen_member_ids") or []
    call_index = (
        chosen_ids.index(member_id) + 1 if member_id in chosen_ids else 0
    )

    ctx_token = set_call_context(LLMCallContext(
        call_id=str(uuid.uuid4()),
        trace_id=trace_id,
        parent_call_id=parent_call_id,
        call_type="team.worker",
        call_index=call_index,
        tenant_id=state["tenant_id"],
        user_id=state.get("user_id"),
        team_id=state["team_id"],
        team_member_id=member_id,
        agent_id=agent.id,
        conversation_id=state.get("request_conversation_id"),
    ))
    try:
        try:
            response_text = AgentService().chat(
                db=db,
                agent_id=agent.id,
                tenant_id=state["tenant_id"],
                message=state["user_message"],
                history=state["history"],
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Worker %s failed: %s", agent.id, exc)
            # 回滚 worker 自己的事务,别把错误状态带给后续节点
            # (SQLAlchemy: 一次失败的查询会让 session 进入
            #  "pending rollback" 状态,后续任何查询都直接抛错)。
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            response_text = f"[worker error: {type(exc).__name__}: {exc}]"
    finally:
        reset_call_context(ctx_token)
        db.close()

    return {
        "worker_outputs": [{
            "member_id": member_id,
            "agent_id": agent.id,
            "agent_name": agent.name,
            "role": worker.get("role"),
            "response": response_text,
        }],
    }


def aggregate(state: TeamRunState, config: RunnableConfig) -> dict:
    """Step 11: 1 worker → as-is; >1 worker → manager LLM synthesize."""
    if len(state["worker_outputs"]) == 1:
        return {"final_answer": state["worker_outputs"][0]["response"]}

    db = _get_db(config)
    manager = Agent(**state["manager"])
    workers_block = "\n".join(
        f"- {wo['agent_name'] or wo['agent_id']} (role={wo['role'] or 'worker'})"
        for wo in state["worker_outputs"]
    )
    answers_block = "\n\n".join(
        f"### {wo['agent_name'] or wo['agent_id']}\n{wo['response']}"
        for wo in state["worker_outputs"]
    )

    prompt_template = (
        state.get("aggregator_prompt_override")
        or state["team"].get("aggregator_prompt")
        or DEFAULT_AGGREGATOR_PROMPT
    )
    synth_message = prompt_template.format(
        workers=workers_block,
        user_message=state["user_message"],
        answers=answers_block,
    )

    agg_history: Optional[List[Dict[str, str]]] = (
        list(state["manager_kb_history_entry"])
        if state["manager_kb_history_entry"]
        else None
    )

    # M26: aggregator call gets its own row under the same trace.
    trace_id = config["configurable"].get("trace_id") or str(uuid.uuid4())
    parent_call_id = config["configurable"].get("root_call_id") or trace_id
    n_workers = len(state.get("chosen_member_ids") or [])
    ctx_token = set_call_context(LLMCallContext(
        call_id=str(uuid.uuid4()),
        trace_id=trace_id,
        parent_call_id=parent_call_id,
        call_type="team.aggregate",
        call_index=n_workers + 1,  # index after all workers
        tenant_id=state["tenant_id"],
        user_id=state.get("user_id"),
        team_id=state["team_id"],
        agent_id=manager.id,
        conversation_id=state.get("request_conversation_id"),
    ))
    try:
        try:
            final_answer = AgentService().chat(
                db=db,
                agent_id=manager.id,
                tenant_id=state["tenant_id"],
                message=synth_message,
                history=agg_history,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Aggregation failed: %s", exc)
            # 同 run_worker:失败后必须回滚,否则请求级 session 卡在
            # "pending rollback",persist 节点会跟着抛 PendingRollbackError。
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            # Fall back to naive concat so the user still gets an answer.
            final_answer = "\n\n".join(
                f"[{wo['agent_name'] or wo['agent_id']}] {wo['response']}"
                for wo in state["worker_outputs"]
            )
    finally:
        reset_call_context(ctx_token)
    return {"final_answer": final_answer}


def write_assistant_message(
    db: Session,
    *,
    conversation_id: int,
    final_answer: str,
    worker_outputs: List[Dict[str, Any]],
    policy: Optional[str] = None,
    manager_reasoning: Optional[str] = None,
    run_id: Optional[int] = None,
    commit: bool = True,
) -> int:
    """写 assistant message + 回写 conversation(``updated_at`` / ``last_run_id``)。

    **为什么抽出来**:消息写入有两个调用方 —— 图的 ``persist`` 节点,以及
    runner 的崩溃恢复路径(补写缺失的 assistant message)。两处必须写
    出**一模一样**的内容(前端按 ``msg_metadata`` 的形状读),所以只留
    一份实现。

    **``commit=False`` 是中-8 根因修复的关键**:只 flush 不提交,事务留给
    调用方 —— 这样「消息写入」能跟「run 状态更新」落在**同一个事务**里
    (要么都成,要么都回滚)。托管 run 的路径由 ``TeamRunner`` 打开这个
    开关(``config["configurable"]["defer_commit"]``),它在自己的
    ``_finalize_run`` 里跟 run 终态一起 commit。

    返回写出的 message id。
    """
    routing_decision = [wo.get("agent_id") for wo in worker_outputs]
    assistant_meta = {
        "routing_decision": routing_decision,
        "worker_outputs": list(worker_outputs),
        "policy_used": policy,
        "manager_reasoning": manager_reasoning,
    }
    assistant_msg = Message(
        conversation_id=conversation_id,
        role="assistant",
        content=final_answer,
        msg_metadata=json.dumps(assistant_meta, ensure_ascii=False),
        # P2-5: 挂上 run_id,前端能把"一次 run 产生的 user + assistant
        # 消息"串起来(``messages.run_id`` FK → ``agent_team_runs.id``)。
        run_id=run_id,
    )
    db.add(assistant_msg)
    # Force updated_at bump so list ordering reflects the latest turn
    # even if no other Conversation field changed.
    # P2-5: 同时回写 ``last_run_id`` —— 对话列表能显示"最近一次 run 的
    # 状态"(running / awaiting_plan / completed)。
    db.query(Conversation).filter(
        Conversation.id == conversation_id
    ).update({
        Conversation.updated_at: datetime.utcnow(),
        Conversation.last_run_id: run_id,
    })
    if commit:
        db.commit()
    else:
        # 只 flush:INSERT 已经发给 MySQL,但**不提交** —— 调用方跟 run
        # 终态一起提交,中间任何一步挂掉都整体回滚。
        db.flush()
    return int(assistant_msg.id)


def persist(state: TeamRunState, config: RunnableConfig) -> dict:
    """Step 12: Write assistant_message + msg_metadata JSON, bump conv.updated_at.

    msg_metadata JSON schema is intentionally unchanged from the original
    ``TeamService.run`` L465-470 so the frontend can keep reading the
    same shape (routing_decision / worker_outputs / policy_used /
    manager_reasoning).

    **提交边界(评审 中-8)**:托管 run(``TeamRunner`` 跑的)不在这里
    commit —— assistant message 跟 run 的终态必须落在**同一个事务**里。
    以前这里是独立 commit,run 终态在另一个事务里写,两次提交之间进程
    一挂就留下「对话里有回答、run 却还是 running」的半截状态(兜底
    reaper 只能把 run 标成 failed,回答还在,状态对不上)。

    legacy ``/chat`` 路径没有 run 记录,也就没有"run 终态"要跟它对齐,
    照旧自己 commit(``defer_commit`` 不存在 → 默认 False)。
    """
    db = _get_db(config)
    configurable = config.get("configurable") or {}
    defer_commit = bool(configurable.get("defer_commit"))
    routing_decision = [wo.get("agent_id") for wo in state["worker_outputs"]]
    # `final_answer` is only set by the `aggregate` node. When the graph
    # takes the `should_aggregate == "skip"` path (single worker) we
    # synthesise it from the lone worker output here. This keeps the
    # skip-aggregate optimization without the persist node reading
    # `state["final_answer"]` out of the blue.
    final_answer = state.get("final_answer")
    if final_answer is None:
        final_answer = state["worker_outputs"][0]["response"]
    write_assistant_message(
        db,
        conversation_id=state["conversation"]["id"],
        final_answer=final_answer,
        worker_outputs=list(state["worker_outputs"]),
        policy=state["policy"],
        manager_reasoning=state["manager_reasoning"],
        run_id=state.get("run_id"),
        commit=not defer_commit,
    )

    return {
        "routing_decision": routing_decision,
        "conversation_id": state["conversation"]["id"],
        "final_answer": final_answer,
    }


# ---------------------------------------------------------------------------
# Conditional edges + graph builder
# ---------------------------------------------------------------------------

def route_to_workers(state: TeamRunState) -> List[Send]:
    """Fan-out: one Send per chosen_member_id, injecting chosen_member_id
    into the per-invocation state.

    LangGraph's scheduler invokes the target node (``run_worker``) once
    per Send in the returned list. The reducer on ``worker_outputs``
    then concatenates the per-invocation results back into the shared
    state.
    """
    return [
        Send("run_worker", {**state, "chosen_member_id": mid})
        for mid in state["chosen_member_ids"]
    ]


def should_aggregate(state: TeamRunState) -> str:
    """1 worker → skip aggregate (the single response IS the final answer);
    >1 worker → run aggregate to synthesize.

    Reads ``chosen_member_ids`` (set by ``decide_routing``) rather than
    ``len(worker_outputs)`` because LangGraph 1.0 evaluates conditional
    edges *between* Send invocations, so the reducer-merged
    ``worker_outputs`` is not yet stable when this is called. The
    routing decision is set in ``decide_routing`` and does not change
    across fan-out, making it a stable signal for "how many workers
    are we processing?".
    """
    if len(state.get("chosen_member_ids", [])) <= 1:
        return "skip"
    return "aggregate"


def build_team_graph(
    *,
    checkpointer: Optional[Any] = None,
    enable_hil: Optional[bool] = None,
):
    """Construct and compile the multi-agent StateGraph.

    Returns a CompiledStateGraph ready for ``.invoke()`` or ``.stream()``.

    **HiTL(计划审批 + 结果审批)只在挂了 checkpointer 时才开启**。

    原因:LangGraph 的静态中断(``interrupt_before``)必须配合持久化才能
    resume。没有 checkpointer 时,图会在中断点**静默停下**并返回**半截
    state** —— 下游节点根本没跑,调用方拿到的是缺字段的 dict。

    这不是理论问题:T1.9 给图加了 ``interrupt_before`` 但配套的
    checkpointer(``/runs`` 那条线)还没落地,于是 legacy ``/chat`` 路径
    直接 500(``KeyError: 'final_answer'``)—— 中断后的 state 里压根没有
    ``aggregate`` / ``persist`` 写的字段。

    所以默认语义是 ``enable_hil = (checkpointer is not None)``:

    - **不传 checkpointer**(legacy ``/chat`` 路径)→ 无中断,图一路跑到
      END,``final_answer`` / ``worker_outputs`` 齐全;
    - **传了 checkpointer**(``/runs`` 路径)→ 开启中断,前端拿到
      ``__interrupt__`` 后用 ``Command(resume=...)`` 续跑。

    Args:
        checkpointer: LangGraph checkpointer(P2-5 用 PostgresSaver)。
            给了才会开启中断。
        enable_hil: 显式覆盖。**必须同时给 checkpointer** —— 显式要求
            中断却不给持久化,等于主动复现"静默半截 state"的坑,这里
            直接抛错,让调用方在开发期就发现。

    Returns:
        CompiledStateGraph。

    Raises:
        ValueError: ``enable_hil=True`` 但没给 checkpointer。
    """
    if enable_hil is None:
        enable_hil = checkpointer is not None
    if enable_hil and checkpointer is None:
        raise ValueError(
            "enable_hil=True 需要同时提供 checkpointer —— "
            "没有持久化就没有 resume,静态中断会让图静默停在半路 "
            "(返回半截 state,下游节点不执行)。"
        )

    g = StateGraph(TeamRunState)
    g.add_node("load_context", load_context)
    g.add_node("decide_routing", decide_routing)
    g.add_node("plan_review", plan_review)  # T1.9: HiTL pause point
    g.add_node("run_worker", run_worker)
    g.add_node("aggregate", aggregate)
    g.add_node("persist", persist)

    g.add_edge(START, "load_context")
    g.add_edge("load_context", "decide_routing")
    g.add_edge("decide_routing", "plan_review")  # T1.9: 经 plan_review 再 fan-out
    g.add_conditional_edges("plan_review", route_to_workers, ["run_worker"])  # T1.9: 从这里 fan-out
    g.add_conditional_edges(
        "run_worker", should_aggregate,
        {"skip": "persist", "aggregate": "aggregate"},
    )
    g.add_edge("aggregate", "persist")
    g.add_edge("persist", END)

    # T1.9: 中断点同时支持 plan_review(计划审批)+ aggregate(结果审批)
    # P2-5: 中断**只在有 checkpointer 时**启用 —— 没有持久化就没有 resume。
    interrupt_before = ["plan_review", "aggregate"] if enable_hil else []
    return g.compile(
        interrupt_before=interrupt_before,
        checkpointer=checkpointer,
    )
