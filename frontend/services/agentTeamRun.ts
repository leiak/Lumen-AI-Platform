// frontend/services/agentTeamRun.ts
// P2-5 — AgentTeam run / HiTL 的 HTTP + SSE service。
//
// Style B(独立函数 + import api from "./auth"),跟 services/eval_run.ts 一致:
// service 层把后端响应信封拆掉,调用方拿到的就是业务对象。
//
// 后端契约(backend/lumen_api/v1/agent_team_runs.py):
//   POST /agent-teams/{tid}/runs                        建 run 记录(不执行图)
//   GET  /agent-teams/{tid}/runs                        run 列表(PaginatedResponse)
//   GET  /agent-teams/{tid}/runs/{rid}                  run 详情
//   GET  /agent-teams/{tid}/runs/{rid}/stream           SSE 执行流(主入口)
//   POST /agent-teams/{tid}/runs/{rid}/resume           HiTL 决策
//   GET  /agent-teams/{tid}/runs/{rid}/checkpoints      checkpoint 列表
//   GET  /agent-teams/{tid}/runs/{rid}/checkpoints/{cid} 单 checkpoint
//
// 为什么 POST /runs 与 GET /runs/{rid}/stream 分开:HiTL 中断之后前端要能
// **重新订阅**流(提交决策 → 再连一次 stream)。一个 SSE 连接只干一件事。

import api from "./auth";
import { iterateSSE } from "@/lib/sse";
import type {
  AgentRun,
  AgentRunCreate,
  AgentRunListParams,
  AgentRunListResult,
  AgentRunStreamEvent,
  AgentRunStreamEventName,
  CheckpointSummary,
  InterruptEventData,
  NodeEndData,
  NodeStartData,
  ResumeAction,
  RunDoneData,
  RunStartedData,
  ErrorEventData,
} from "@/types/agent_team_run";

const BASE = "/agent-teams";

// ---------------------------------------------------------------------------
// 非流式 endpoint
// ---------------------------------------------------------------------------

/**
 * POST /agent-teams/{teamId}/runs —— 建一次 run 的记录。
 *
 * **这一步不执行图** —— 执行在 streamRun()。这样 HiTL 之后前端能重新
 * 订阅流(一个 SSE 连接只干一件事)。
 */
export async function createRun(
  teamId: number,
  payload: AgentRunCreate,
): Promise<AgentRun> {
  const res = await api.post(`${BASE}/${teamId}/runs`, payload);
  return res.data.data as AgentRun;
}

/** GET /agent-teams/{teamId}/runs —— run 列表(倒序)。 */
export async function listRuns(
  teamId: number,
  params: AgentRunListParams = {},
): Promise<AgentRunListResult> {
  const res = await api.get(`${BASE}/${teamId}/runs`, { params });
  return {
    items: (res.data.data ?? []) as AgentRun[],
    total: res.data.total ?? 0,
    page: res.data.page ?? params.page ?? 1,
    page_size: res.data.page_size ?? params.page_size ?? 20,
  };
}

/** GET /agent-teams/{teamId}/runs/{runId} —— run 详情(含 HiTL payload)。 */
export async function getRun(
  teamId: number,
  runId: number,
): Promise<AgentRun> {
  const res = await api.get(`${BASE}/${teamId}/runs/${runId}`);
  return res.data.data as AgentRun;
}

/**
 * POST /agent-teams/{teamId}/runs/{runId}/resume —— 提交 HiTL 决策。
 *
 * 决策落到 AgentRun.interrupt_payload['decision'](LangGraph 的静态中断不会
 * 把 resume 值交给节点,只能走 DB)。返回后前端要**重新订阅 streamRun()**
 * 续跑 —— resume 本身不执行图。
 *
 * 注意 action="retry_worker" 后端尚未实现,会直接报错,不要暴露这个入口。
 */
export async function resumeRun(
  teamId: number,
  runId: number,
  action: ResumeAction,
  payload?: Record<string, any>,
): Promise<AgentRun> {
  const res = await api.post(`${BASE}/${teamId}/runs/${runId}/resume`, {
    action,
    payload,
  });
  return res.data.data as AgentRun;
}

/** GET /agent-teams/{teamId}/runs/{runId}/checkpoints —— checkpoint 列表(新 → 旧)。 */
export async function listCheckpoints(
  teamId: number,
  runId: number,
): Promise<CheckpointSummary[]> {
  const res = await api.get(`${BASE}/${teamId}/runs/${runId}/checkpoints`);
  return (res.data.data ?? []) as CheckpointSummary[];
}

/** GET /agent-teams/{teamId}/runs/{runId}/checkpoints/{checkpointId} —— 单个快照。 */
export async function getCheckpoint(
  teamId: number,
  runId: number,
  checkpointId: string,
): Promise<Record<string, any>> {
  const res = await api.get(
    `${BASE}/${teamId}/runs/${runId}/checkpoints/${encodeURIComponent(checkpointId)}`,
  );
  return (res.data.data ?? {}) as Record<string, any>;
}

// ---------------------------------------------------------------------------
// SSE 执行流
// ---------------------------------------------------------------------------

const API_BASE =
  process.env.NEXT_PUBLIC_API_URL || "http://localhost:11335/api/v1";

/** 从 localStorage 取鉴权 token —— SSE 不能走 axios,必须手工加 header。 */
export function getAuthToken(): string {
  if (typeof window === "undefined") return "";
  return localStorage.getItem("access_token") || "";
}

export interface StreamRunOptions {
  token?: string;
  signal?: AbortSignal;
}

/**
 * GET /agent-teams/{teamId}/runs/{runId}/stream —— 订阅执行流。
 *
 * 事件序列(后端 lumen_services/agents/runner.py):
 *   run_started → node_start* → node_end* → [interrupt] → run_done
 *
 * 中断(HiTL)时流**正常关闭**(不是异常)—— 拿到 interrupt 事件后渲染审批
 * 控件,提交决策后重新订阅本函数续跑。
 *
 * @param options.token 不传就从 localStorage 取
 * @param options.signal 用来中断订阅(用户切页 / 组件卸载)
 */
export async function* streamRun(
  teamId: number,
  runId: number,
  options: StreamRunOptions = {},
): AsyncGenerator<AgentRunStreamEvent> {
  const token = options.token ?? getAuthToken();
  const response = await fetch(
    `${API_BASE}${BASE}/${teamId}/runs/${runId}/stream`,
    {
      method: "GET",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      signal: options.signal,
    },
  );

  if (!response.ok) {
    const body = await response.text().catch(() => "");
    throw new Error(
      `SSE ${response.status} ${response.statusText}${body ? `: ${body}` : ""}`,
    );
  }

  for await (const ev of iterateSSE(response)) {
    const event = (ev.event || "message") as AgentRunStreamEventName;
    let data: AgentRunStreamEvent["data"];
    try {
      data = ev.data ? JSON.parse(ev.data) : ({} as AgentRunStreamEvent["data"]);
    } catch {
      // 单帧 JSON 坏了不该炸掉整条流 —— 记一条 error 事件往下走
      yield {
        event: "error",
        data: { error: `无法解析 SSE 帧:${ev.data.slice(0, 200)}` },
      };
      continue;
    }
    yield { event, data } as AgentRunStreamEvent;
  }
}

// ---------------------------------------------------------------------------
// 事件的窄化 helper
// ---------------------------------------------------------------------------

export function isRunStarted(
  e: AgentRunStreamEvent,
): e is { event: "run_started"; data: RunStartedData } {
  return e.event === "run_started";
}

export function isNodeStart(
  e: AgentRunStreamEvent,
): e is { event: "node_start"; data: NodeStartData } {
  return e.event === "node_start";
}

export function isNodeEnd(
  e: AgentRunStreamEvent,
): e is { event: "node_end"; data: NodeEndData } {
  return e.event === "node_end";
}

export function isInterrupt(
  e: AgentRunStreamEvent,
): e is { event: "interrupt"; data: InterruptEventData } {
  return e.event === "interrupt";
}

export function isRunDone(
  e: AgentRunStreamEvent,
): e is { event: "run_done"; data: RunDoneData } {
  return e.event === "run_done";
}

export function isStreamError(
  e: AgentRunStreamEvent,
): e is { event: "error"; data: ErrorEventData } {
  return e.event === "error";
}
