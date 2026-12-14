// frontend/types/agent_team_run.ts
// P2-5 — AgentRun / HiTL 的前后端共享类型契约。
//
// 对应后端 backend/lumen_schemas/agent_team_run.py。字段名**保持 snake_case**
// —— 后端 Pydantic schema 按自己的字段名序列化,前端改名会静默丢数据。
//
// 这条线的后端主路径是 /agent-teams/{team_id}/runs;旧的 /agent-teams/{id}/chat
// 已在 sunset 日历上(2027-01-31,见 backend/lumen_api/deprecation.py)。

import type { WorkerOutput } from "@/services/agentTeam";

// ---------------------------------------------------------------------------
// 状态 / 动作
// ---------------------------------------------------------------------------

/** run 生命周期状态 —— 与后端 AgentRunStatus 常量一一对应。 */
export type AgentRunStatus =
  | "running"
  | "awaiting_plan"
  | "awaiting_result"
  | "completed"
  | "failed"
  | "cancelled";

/** HiTL 的两个中断点。 */
export type InterruptPhase = "plan" | "result";

/**
 * resume 动作。
 *
 * - approve          —— plan 阶段:按原计划跑 worker
 * - modify           —— plan 阶段:payload.workers 重选 worker、
 *                       payload.aggregator_prompt 换聚合 prompt
 * - approve_aggregate —— result 阶段:确认进入聚合
 * - reject           —— 直接取消 run
 * - retry_worker     —— **后端未实现**,调了会拿到 500(fail closed),
 *                       前端不要暴露这个按钮
 */
export type ResumeAction =
  | "approve"
  | "modify"
  | "reject"
  | "approve_aggregate"
  | "retry_worker";

// ---------------------------------------------------------------------------
// 核心数据结构
// ---------------------------------------------------------------------------

/** HiTL 中断时挂载的 payload —— 前端据此渲染审批控件。 */
export interface InterruptPayload {
  phase: InterruptPhase;
  manager_reasoning?: string | null;
  /** phase=plan:用户可勾选的 worker(member_id)。 */
  proposed_workers: number[];
  /** phase=plan:可改的聚合 prompt。 */
  proposed_aggregator_prompt?: string | null;
  /** phase=result:各 worker 的产出。 */
  worker_outputs: WorkerOutput[];
  /** phase=result:建议的最终答案。 */
  proposed_final_answer?: string | null;
  /** 用户已做出的决策;null = 还没决。 */
  decision?: Record<string, any> | null;
}

/** 一次团队 run 的持久化记录(表 agent_team_runs)。 */
export interface AgentRun {
  id: number;
  team_id: number;
  conversation_id: number;
  user_id: number;
  status: AgentRunStatus;
  /** LangGraph thread id —— 跨进程 resume 的锚点。 */
  thread_id: string;
  checkpoint_ns: string;
  latest_checkpoint_id?: string | null;
  interrupt_payload?: InterruptPayload | null;
  final_answer?: string | null;
  msg_metadata?: Record<string, any> | null;
  token_count: number;
  latency_ms: number;
  error_message?: string | null;
  /** 进入"等待审批"状态的时间 —— 用来算审批停留时长。 */
  awaiting_since_at?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

/** POST /agent-teams/{team_id}/runs 的请求体。 */
export interface AgentRunCreate {
  message: string;
  conversation_id?: number;
  route_policy?: string;
  member_ids?: number[];
  /**
   * HiTL 开关。默认 true(后端 schema 的默认值)。
   *
   * 关掉之后一次 stream 就能拿到最终答案,不会停在 awaiting_plan 等人点批准。
   * 注意 checkpointer 与 HiTL 是两件事:关掉 HiTL 仍然有持久化 checkpoint
   * (时间旅行 / 崩溃恢复照常可用)。
   */
  enable_hil?: boolean;
}

/** POST /agent-teams/{team_id}/runs/{run_id}/resume 的请求体。 */
export interface AgentRunResumePayload {
  action: ResumeAction;
  payload?: Record<string, any>;
}

/** 单个 LangGraph checkpoint 的摘要(时间旅行面板用)。 */
export interface CheckpointSummary {
  checkpoint_id: string;
  parent_checkpoint_id?: string | null;
  step: number;
  source?: string | null;
  /** 下一步要跑的节点 —— 空数组 = 图已跑完。 */
  next_nodes: string[];
  created_at?: string | null;
}

/** GET /agent-teams/{team_id}/runs 的查询参数。 */
export interface AgentRunListParams {
  page?: number;
  page_size?: number;
  status?: AgentRunStatus;
  /** P2-6:默认不返回 retention 已归档的 run(超 30 天保留窗口)。 */
  include_archived?: boolean;
}

export interface AgentRunListResult {
  items: AgentRun[];
  total: number;
  page: number;
  page_size: number;
}

// ---------------------------------------------------------------------------
// SSE 事件(GET /agent-teams/{team_id}/runs/{run_id}/stream)
// ---------------------------------------------------------------------------
//
// 后端发的是 **named event**:`event: <名字>\ndata: <json>\n\n`,
// 事件名在 event: 行上,data 里只有 payload。所以前端必须能读 event 名 ——
// 现有 chat 的 SSE 解析器按 data 里的 type 字段分流,处理不了这种帧。

export interface RunStartedData {
  run_id: number;
  thread_id: string;
  status: AgentRunStatus;
  conversation_id: number;
}

export interface NodeStartData {
  /** 图节点名(load_context / decide_routing / run_worker / aggregate / persist)。 */
  step: string;
  trace_id: string;
}

/**
 * 节点结束的摘要。字段随节点而变(见后端 node_summary()),
 * 所以这里给成"全可选"的结构,前端按 step 分支渲染。
 */
export interface NodeEndData extends NodeStartData {
  conversation_id?: number | null;
  workers_count?: number;
  policy?: string | null;
  chosen_count?: number;
  manager_reasoning?: string | null;
  member_id?: number | null;
  agent_id?: number;
  agent_name?: string | null;
  response_preview?: string;
  final_answer_preview?: string;
  routing_decision?: number[] | null;
  final_answer?: string | null;
  error?: string;
  delta_keys?: string[];
}

export interface InterruptEventData {
  run_id: number;
  phase: InterruptPhase;
  payload: InterruptPayload;
}

export interface RunDoneData {
  run_id: number;
  status: AgentRunStatus;
  final_answer?: string | null;
  conversation_id: number;
  latency_ms: number;
}

export interface ErrorEventData {
  error: string;
  run_id?: number;
}

/** 流里出现的全部事件类型。 */
export type AgentRunStreamEventName =
  | "run_started"
  | "node_start"
  | "node_end"
  | "interrupt"
  | "run_done"
  | "error";

/**
 * 流事件 —— **可辨识联合**(discriminated union)。
 *
 * `event` 是判别式,`switch (ev.event)` 之后 `ev.data` 自动窄化成对应类型;
 * 如果写成 `{ event: Name; data: A | B | C }`,data 就只是六种类型的裸联合,
 * 访问任何字段都得先 `as` 断言 —— 而断言正是把字段名写错也编译不出来的
 * 那种隐患。
 */
export type AgentRunStreamEvent =
  | { event: "run_started"; data: RunStartedData }
  | { event: "node_start"; data: NodeStartData }
  | { event: "node_end"; data: NodeEndData }
  | { event: "interrupt"; data: InterruptEventData }
  | { event: "run_done"; data: RunDoneData }
  | { event: "error"; data: ErrorEventData };
