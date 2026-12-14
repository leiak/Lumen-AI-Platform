// frontend/__tests__/services/agentTeamRun.test.ts
//
// P2-5:services/agentTeamRun.ts 单元测试。
//
// 覆盖两条线:
//   1. 非流式 endpoint 的信封拆包(SingleResponse / PaginatedResponse →
//      业务对象),调用方拿到的不能是 { code, message, data } 这一层。
//   2. SSE 执行流:fetch 头带 Bearer token、named event 逐帧吐出、坏帧
//      不炸整条流(降级成 error 事件)、HTTP 非 2xx 抛错。
import { describe, expect, it, vi, beforeEach, afterEach } from "vitest";

const hoisted = vi.hoisted(() => ({
  getMock: vi.fn(),
  postMock: vi.fn(),
}));

vi.mock("@/services/auth", () => {
  const api = { get: hoisted.getMock, post: hoisted.postMock };
  return { default: api };
});

import {
  createRun,
  getCheckpoint,
  getRun,
  isInterrupt,
  isRunDone,
  isStreamError,
  listCheckpoints,
  listRuns,
  resumeRun,
  streamRun,
} from "@/services/agentTeamRun";

/** 造一个只含 data 段的 PaginatedResponse 信封。 */
const pageRes = (items: any[], total = items.length) => ({
  data: { code: 200, message: "ok", data: items, total, page: 1, page_size: 20 },
});

/** 造一个只含 data 段的 SingleResponse 信封。 */
const singleRes = (payload: any) => ({
  data: { code: 200, message: "ok", data: payload },
});

describe("agentTeamRun service — 非流式 endpoint", () => {
  beforeEach(() => {
    hoisted.getMock.mockReset();
    hoisted.postMock.mockReset();
  });

  it("createRun 解包 data 并 POST 到 /runs", async () => {
    hoisted.postMock.mockResolvedValueOnce(
      singleRes({ id: 7, team_id: 3, status: "running", message: "hi" }),
    );
    const run = await createRun(3, { message: "hi", enable_hil: true });
    expect(run.id).toBe(7);
    expect(run.status).toBe("running");
    expect(hoisted.postMock).toHaveBeenCalledWith("/agent-teams/3/runs", {
      message: "hi",
      enable_hil: true,
    });
  });

  it("listRuns 解包 items / total 并带上分页参数", async () => {
    hoisted.getMock.mockResolvedValueOnce(
      pageRes([{ id: 1 }, { id: 2 }], 2),
    );
    const result = await listRuns(3, { page: 2, page_size: 10 });
    expect(result.items).toHaveLength(2);
    expect(result.total).toBe(2);
    expect(hoisted.getMock).toHaveBeenCalledWith("/agent-teams/3/runs", {
      params: { page: 2, page_size: 10 },
    });
  });

  it("listRuns 在后端没回 total 时兜底为 0", async () => {
    hoisted.getMock.mockResolvedValueOnce({ data: { code: 200, data: [] } });
    const result = await listRuns(3);
    expect(result.items).toEqual([]);
    expect(result.total).toBe(0);
  });

  it("getRun 解包详情", async () => {
    hoisted.getMock.mockResolvedValueOnce(
      singleRes({ id: 9, interrupt_payload: { phase: "plan" } }),
    );
    const run = await getRun(3, 9);
    expect(run.id).toBe(9);
    expect(run.interrupt_payload?.phase).toBe("plan");
    expect(hoisted.getMock).toHaveBeenCalledWith("/agent-teams/3/runs/9");
  });

  it("resumeRun 把 action + payload 一起 POST", async () => {
    hoisted.postMock.mockResolvedValueOnce(singleRes({ id: 9, status: "running" }));
    await resumeRun(3, 9, "approve", { workers: [1, 2] });
    expect(hoisted.postMock).toHaveBeenCalledWith(
      "/agent-teams/3/runs/9/resume",
      { action: "approve", payload: { workers: [1, 2] } },
    );
  });

  it("listCheckpoints 解包成数组", async () => {
    hoisted.getMock.mockResolvedValueOnce(
      singleRes([{ checkpoint_id: "cp1", step: "aggregate" }]),
    );
    const cps = await listCheckpoints(3, 9);
    expect(cps).toHaveLength(1);
    expect(cps[0].checkpoint_id).toBe("cp1");
  });

  it("getCheckpoint 对 checkpoint_id 做 URL 编码", async () => {
    hoisted.getMock.mockResolvedValueOnce(singleRes({ a: 1 }));
    const snap = await getCheckpoint(3, 9, "cp/1 2");
    expect(snap).toEqual({ a: 1 });
    expect(hoisted.getMock).toHaveBeenCalledWith(
      "/agent-teams/3/runs/9/checkpoints/cp%2F1%202",
    );
  });
});

describe("agentTeamRun service — SSE 执行流", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    localStorage.setItem("access_token", "test-token");
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  const sseResponse = (chunks: string[], init: ResponseInit = {}) =>
    new Response(
      new ReadableStream({
        start(controller) {
          const encoder = new TextEncoder();
          for (const c of chunks) controller.enqueue(encoder.encode(c));
          controller.close();
        },
      }),
      init,
    );

  it("带上 Bearer token 请求 /stream,并逐帧产出 named event", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      sseResponse([
        "event: run_started\ndata: {\"run_id\":9}\n\n",
        "event: node_start\ndata: {\"step\":\"load_context\"}\n\n",
        "event: run_done\ndata: {\"final_answer\":\"答案\"}\n\n",
      ]),
    );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const got = [];
    for await (const ev of streamRun(3, 9)) got.push(ev);

    expect(got.map((e) => e.event)).toEqual([
      "run_started",
      "node_start",
      "run_done",
    ]);
    // 可辨识联合 + isRunDone 窄化之后不用再断言
    expect(isRunDone(got[2]) && got[2].data.final_answer).toBe("答案");

    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toContain("/agent-teams/3/runs/9/stream");
    expect((init.headers as Record<string, string>).Authorization).toBe(
      "Bearer test-token",
    );
  });

  it("HTTP 非 2xx 时抛错(带状态码与响应体)", async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(
      new Response("boom", { status: 500, statusText: "Internal Server Error" }),
    ) as unknown as typeof fetch;

    await expect(async () => {
      for await (const _ of streamRun(3, 9)) {
        // 不该进来
      }
    }).rejects.toThrow(/500/);
  });

  it("坏 JSON 帧降级成 error 事件,不炸整条流", async () => {
    globalThis.fetch = vi.fn().mockResolvedValue(
      sseResponse([
        "event: node_start\ndata: {不是 json}\n\n",
        "event: run_done\ndata: {\"final_answer\":\"ok\"}\n\n",
      ]),
    ) as unknown as typeof fetch;

    const got = [];
    for await (const ev of streamRun(3, 9)) got.push(ev);

    expect(got).toHaveLength(2);
    expect(got[0].event).toBe("error");
    expect(isStreamError(got[0]) && got[0].data.error).toContain("无法解析");
    expect(got[1].event).toBe("run_done");
  });

  it("isInterrupt 能窄化 interrupt 事件", () => {
    const interruptEvent = {
      event: "interrupt" as const,
      data: {
        run_id: 9,
        phase: "plan" as const,
        payload: {
          phase: "plan" as const,
          proposed_workers: [1, 2],
          worker_outputs: [],
        },
      },
    };
    expect(isInterrupt(interruptEvent)).toBe(true);
    expect(
      isInterrupt({
        event: "run_done" as const,
        data: {
          run_id: 9,
          status: "completed" as const,
          conversation_id: 1,
          latency_ms: 10,
        },
      }),
    ).toBe(false);
  });
});
