// frontend/__tests__/lib/sse.test.ts
//
// P2-5:frontend/lib/sse.ts 单元测试。
//
// 这个解析器存在的理由是 agent-team 的 /runs/stream 发的是 **named event**
// (`event: node_start\ndata: {...}\n\n`),而老的 chat 流解析把 event: 行丢掉、
// 又不跨 chunk 缓冲。这里把三个最容易出错的点钉死:
//
//   1. 帧被 TCP 切成两半时不能丢帧(跨 chunk 缓冲)
//   2. named event 的 event 名要认出来(不能只认 data:)
//   3. 注释帧 / 心跳要忽略,多行 data 要按规范用 \n 连接
import { describe, expect, it } from "vitest";

import { iterateSSE, parseSSEBuffer } from "@/lib/sse";

describe("parseSSEBuffer", () => {
  it("解析 named event 的 event 名与 data", () => {
    const { events, rest } = parseSSEBuffer(
      "event: node_start\ndata: {\"step\":\"load_context\"}\n\n",
    );
    expect(events).toHaveLength(1);
    expect(events[0].event).toBe("node_start");
    expect(events[0].data).toBe('{"step":"load_context"}');
    expect(rest).toBe("");
  });

  it("帧被切成两半时前半截留在 rest,后半截到了才成帧", () => {
    // 第一段:只有半个帧
    const first = parseSSEBuffer("event: node_start\ndata: {\"ste");
    expect(first.events).toHaveLength(0);
    expect(first.rest).toBe("event: node_start\ndata: {\"ste");

    // 第二段:补上后半截
    const second = parseSSEBuffer(first.rest + "p\":\"x\"}\n\n");
    expect(second.events).toHaveLength(1);
    expect(second.events[0].event).toBe("node_start");
    expect(second.events[0].data).toBe('{"step":"x"}');
    expect(second.rest).toBe("");
  });

  it("忽略注释帧(心跳)", () => {
    const { events, rest } = parseSSEBuffer(
      ": ping\nevent: run_done\ndata: {}\n\n",
    );
    expect(events).toHaveLength(1);
    expect(events[0].event).toBe("run_done");
    expect(rest).toBe("");
  });

  it("多行 data 用 \\n 连接(按 SSE 规范)", () => {
    const { events } = parseSSEBuffer("data: line1\ndata: line2\n\n");
    expect(events[0].data).toBe("line1\nline2");
  });

  it("冒号后只去掉一个空格", () => {
    const { events } = parseSSEBuffer("data:  x\n\n");
    expect(events[0].data).toBe(" x");
  });

  it("支持 \\r\\n\\r\\n 分隔符", () => {
    const { events, rest } = parseSSEBuffer(
      "event: run_done\r\ndata: {\"ok\":true}\r\n\r\n",
    );
    expect(events).toHaveLength(1);
    expect(events[0].event).toBe("run_done");
    expect(events[0].data).toBe('{"ok":true}');
    expect(rest).toBe("");
  });

  it("一次解析多帧", () => {
    const { events } = parseSSEBuffer(
      "event: a\ndata: 1\n\nevent: b\ndata: 2\n\n",
    );
    expect(events.map((e) => e.event)).toEqual(["a", "b"]);
  });

  it("没有 event 行时 event 为 undefined(调用方按 'message' 处理)", () => {
    const { events } = parseSSEBuffer("data: plain\n\n");
    expect(events[0].event).toBeUndefined();
    expect(events[0].data).toBe("plain");
  });
});

describe("iterateSSE", () => {
  /** 造一个带 body 的假 Response —— 分块喂给解析器。 */
  const makeResponse = (chunks: string[]) =>
    new Response(
      new ReadableStream({
        start(controller) {
          const encoder = new TextEncoder();
          for (const c of chunks) controller.enqueue(encoder.encode(c));
          controller.close();
        },
      }),
    );

  it("逐帧吐出事件", async () => {
    const res = makeResponse([
      "event: run_started\ndata: {\"run_id\":1}\n\n",
      "event: run_done\ndata: {\"final_answer\":\"ok\"}\n\n",
    ]);
    const got = [];
    for await (const ev of iterateSSE(res)) got.push(ev);
    expect(got.map((e) => e.event)).toEqual(["run_started", "run_done"]);
    expect(got[1].data).toBe('{"final_answer":"ok"}');
  });

  it("帧跨 chunk 切开也不丢", async () => {
    const res = makeResponse([
      "event: node_end\ndata: {\"st",
      "ep\":\"aggregate\"}\n\n",
    ]);
    const got = [];
    for await (const ev of iterateSSE(res)) got.push(ev);
    expect(got).toHaveLength(1);
    expect(got[0].event).toBe("node_end");
    expect(got[0].data).toBe('{"step":"aggregate"}');
  });

  it("多字节 UTF-8 跨 chunk 不截断", async () => {
    // "完" 是 3 字节 UTF-8,故意从中间切开
    const bytes = new TextEncoder().encode(
      "event: run_done\ndata: {\"answer\":\"完\"}\n\n",
    );
    const res = new Response(
      new ReadableStream({
        start(controller) {
          controller.enqueue(bytes.slice(0, bytes.length - 5));
          controller.enqueue(bytes.slice(bytes.length - 5));
          controller.close();
        },
      }),
    );
    const got = [];
    for await (const ev of iterateSSE(res)) got.push(ev);
    expect(got).toHaveLength(1);
    expect(got[0].data).toContain("完");
  });

  it("body 为空时直接结束", async () => {
    const res = new Response(null);
    const got = [];
    for await (const ev of iterateSSE(res)) got.push(ev);
    expect(got).toHaveLength(0);
  });
});
