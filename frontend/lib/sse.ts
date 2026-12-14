// frontend/lib/sse.ts
// Named-event SSE 帧解析 —— 服务端推送(SSE)帧的解析器。
//
// 为什么不用 frontend/lib/chat-sse-utils.ts:那个文件**不解析 SSE 帧**,
// 它只是从已经解析好的 JSON 里抽字段的纯函数集合。真正的 chat 流解析在
// app/dashboard/chat/hooks/useChatMessages.ts,而它的做法是:
//   1. 按 TCP chunk 边界 split("\n")—— 一个 SSE 帧被切成两段就 JSON.parse 失败
//   2. 只认 "data: " 开头的行 —— "event: xxx" 行直接丢掉
//   3. decoder.decode(value) 没带 { stream: true }—— 多字节 UTF-8 跨 chunk 会截断
//
// 新版 agent-team 的 /runs/stream 发的是 **named event**
// (`event: node_start\ndata: {...}\n\n`,事件名在 event: 行上),上面三条全踩。
// 这里重写一个通用解析器:认 event 名 + 跨 chunk 缓冲 + 正确的流式解码。
//
// 参照 widget/src/core/api.ts 的 parseSSE(那里已有同名需求),但把
// "调用方自己算 consumed 偏移"改成了返回值里直接带 rest —— 偏移算法错位
// 会静默丢帧,不如让解析器自己管。

/** 一帧 SSE 事件。event 缺省时按 SSE 规范为 "message"。 */
export interface SSEEvent {
  event?: string;
  data: string;
  id?: string;
}

/** 帧分隔符:SSE 规范允许 \n\n 与 \r\n\r\n 两种。 */
const FRAME_SEPARATORS = ["\r\n\r\n", "\n\n"];

/**
 * 把缓冲区拆成「已完成的帧」+「剩下的半截」。
 *
 * 返回的 rest 必须由调用方接着喂下一段 —— 这是跨 chunk 缓冲的关键:
 * 一个帧被 TCP 切成两半时,前半截留在 rest 里,等后半截到了再拼成完整帧。
 *
 * @param buffer 已解码的文本缓冲区
 */
export function parseSSEBuffer(buffer: string): {
  events: SSEEvent[];
  rest: string;
} {
  const events: SSEEvent[] = [];
  let rest = buffer;

  for (;;) {
    // 找最早的帧分隔符(注意 \r\n\r\n 与 \n\n 的位置比较)
    let sepIndex = -1;
    let sepLength = 0;
    for (const sep of FRAME_SEPARATORS) {
      const idx = rest.indexOf(sep);
      if (idx !== -1 && (sepIndex === -1 || idx < sepIndex)) {
        sepIndex = idx;
        sepLength = sep.length;
      }
    }
    if (sepIndex === -1) break;

    const frame = rest.slice(0, sepIndex);
    rest = rest.slice(sepIndex + sepLength);
    const parsed = parseFrame(frame);
    if (parsed) events.push(parsed);
  }

  return { events, rest };
}

/**
 * 解析单帧的字段。
 *
 * 注释行(以 ":" 开头)按规范忽略,但**不能因为帧以 ":" 开头就把整帧丢掉** ——
 * 服务端常把心跳注释和事件字段写在同一个帧块里(注释行只是被忽略,事件照样
 * 派发)。只有整帧一个有效字段都没有时才算空帧,返回 null。
 */
function parseFrame(frame: string): SSEEvent | null {
  const trimmed = frame.trim();
  if (!trimmed) return null;

  const ev: SSEEvent = { data: "" };
  const dataLines: string[] = [];
  let hasField = false;

  for (const line of trimmed.split(/\r\n|\n|\r/)) {
    if (!line) continue;
    // 注释行 / 心跳
    if (line.startsWith(":")) continue;
    const colon = line.indexOf(":");
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? "" : line.slice(colon + 1);
    // 规范:冒号后紧跟的单个空格要去掉
    if (value.startsWith(" ")) value = value.slice(1);

    if (field === "event") {
      ev.event = value;
      hasField = true;
    } else if (field === "data") {
      dataLines.push(value);
      hasField = true;
    } else if (field === "id") {
      ev.id = value;
      hasField = true;
    }
    // 其它字段(retry 等)按规范忽略
  }

  // 整帧只有注释 —— 没有事件可派发
  if (!hasField) return null;

  // 多行 data 用 \n 连接
  ev.data = dataLines.join("\n");
  return ev;
}

/**
 * 把一个 fetch Response 的 body 逐帧吐出来。
 *
 * 用原生 fetch 而不是 EventSource —— EventSource 不支持自定义请求头,
 * 而 /runs/stream 需要 `Authorization: Bearer <token>`。
 *
 * @param response 已通过 fetch 拿到的、body 非空的响应
 */
export async function* iterateSSE(
  response: Response,
): AsyncGenerator<SSEEvent> {
  const body = response.body;
  if (!body) return;

  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      // { stream: true } —— 多字节 UTF-8 字符跨 chunk 时不能截断
      buffer += decoder.decode(value, { stream: true });
      const { events, rest } = parseSSEBuffer(buffer);
      buffer = rest;
      for (const ev of events) yield ev;
    }
    // 尾巴:解码器里可能还压着半个多字节字符
    buffer += decoder.decode();
    const { events } = parseSSEBuffer(buffer);
    for (const ev of events) yield ev;
  } finally {
    reader.releaseLock?.();
  }
}
