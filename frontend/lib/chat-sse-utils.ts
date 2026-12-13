/**
 * Pure helpers for the /chat/stream SSE client in the chat page.
 *
 * Extracted out of page.tsx so the metadata-merge logic (the part with
 * real business rules: "patch keys, don't clobber, don't mutate") can
 * be unit-tested without standing up the whole streaming pipeline.
 *
 * P0-3 (2026-12-12): besides the answer text, the backend now streams
 * *agent transparency* events — `tool_call` (a tool is about to run),
 * `tool_result` (it finished) and `step` (one LLM round finished).
 * These helpers turn that event stream into the `agent_steps` array
 * rendered by the "执行过程" panel.
 */
import type { AgentStep, CitationSource, Message } from "@/types/chat";

export interface DoneEvent {
  content: string;
  done: boolean;
  conversation_id: number;
  search_status?: "ok" | "empty" | "error" | "disabled";
  sources?: Array<{ title?: string; url?: string; snippet?: string }>;
  /** Marketplace skill display names applied to this message. */
  skills?: string[];
  /**
   * P0-4: why the agent loop stopped.
   *
   * `model_done` = the model finished on its own; `budget_exhausted` =
   * the tool-round budget ran out; `no_progress` = the model kept
   * repeating the same call without gaining anything.
   */
  stop_reason?: string;
  /** True when the turn was cut short (budget / no progress). */
  truncated?: boolean;
  /**
   * P2-2:统一引用清单 —— 记忆 / 知识库 / 联网搜索合并成一份。
   *
   * 每条带 `citation_id`(正文里出现的那个标记,如 `记忆#550`),
   * 前端按它把正文角标和引用清单对上,点开角标就能溯源。
   */
  citations?: CitationSource[];
  /** P2-2:从正文里解析出的引用标记(去重保序)。 */
  citation_markers?: string[];
}

/** One transparency event as it arrives on the wire. */
export interface AgentEvent {
  type?: string;
  tool_call?: {
    index?: number;
    name?: string;
    call_id?: string;
    args_preview?: string | null;
  };
  tool_result?: {
    index?: number;
    name?: string;
    call_id?: string;
    ok?: boolean;
    error?: string | null;
    duration_ms?: number;
    result_preview?: string | null;
    /** P1-3:工具结果的接地校验结论。 */
    verification?: {
      verdict?: string;
      attempt?: number;
      max_rounds?: number;
      violations?: string[];
    } | null;
  };
  step?: {
    kind?: string;
    index?: number;
    model?: string;
    ok?: boolean;
    error?: string | null;
    duration_ms?: number;
    content_chars?: number;
    tool_call_count?: number;
    input_tokens?: number;
    output_tokens?: number;
    total_tokens?: number;
  };
}

/**
 * Merge the metadata fields from the final SSE `done` event into the
 * streaming assistant message that page.tsx is keeping in local state.
 *
 * Returns the same reference when the event has nothing to patch, so
 * React's `setMessages` doesn't trigger a needless re-render.
 */
export function mergeDoneMetadata(message: Message, ev: DoneEvent): Message {
  const hasSearchStatus = ev.search_status !== undefined;
  const hasSources = ev.sources !== undefined;
  const hasSkills = ev.skills !== undefined;
  const hasStopReason = ev.stop_reason !== undefined;
  const hasCitations = ev.citations !== undefined;
  const hasCitationMarkers = ev.citation_markers !== undefined;
  if (
    !hasSearchStatus &&
    !hasSources &&
    !hasSkills &&
    !hasStopReason &&
    !hasCitations &&
    !hasCitationMarkers
  ) {
    return message;
  }
  return {
    ...message,
    metadata: {
      ...(message.metadata || {}),
      ...(hasSearchStatus ? { search_status: ev.search_status } : {}),
      ...(hasSources ? { sources: ev.sources } : {}),
      ...(hasSkills ? { skills: ev.skills } : {}),
      ...(hasStopReason
        ? { stop_reason: ev.stop_reason, truncated: ev.truncated === true }
        : {}),
      // P2-2:统一引用清单 + 正文里的引用标记。
      ...(hasCitations ? { citations: ev.citations } : {}),
      ...(hasCitationMarkers ? { citation_markers: ev.citation_markers } : {}),
    },
  };
}

/**
 * 读一条消息上的引用清单(P2-2)。
 *
 * 优先用 `metadata.citations`(统一清单:记忆 / 知识库 / 联网);
 * 没有就退回老的 `metadata.sources`(P2-2 之前的消息只有它)。
 *
 * 过滤掉既没有标题也没有片段的空壳条目 —— 它们点开是空弹窗。
 */
export function extractCitations(message: Message): CitationSource[] {
  const meta = message.metadata;
  if (!meta || typeof meta !== "object") return [];
  const raw = meta as Record<string, any>;
  const list = Array.isArray(raw.citations)
    ? raw.citations
    : Array.isArray(raw.sources)
      ? raw.sources
      : [];
  return list.filter(
    (c) =>
      c &&
      (c.title || c.name || c.snippet || c.content || c.url || c.citation_id),
  ) as CitationSource[];
}

/**
 * Read the stop reason of a message (P0-4).
 *
 * Tolerates a missing / malformed `metadata.stop_reason` — a message
 * from before P0-4 (or a plain chat without tools) simply has none.
 */
export function extractStopInfo(message: Message): {
  stop_reason?: string;
  truncated: boolean;
} {
  const meta = message.metadata;
  if (!meta || typeof meta !== "object") return { truncated: false };
  const raw = meta as Record<string, any>;
  return {
    stop_reason:
      typeof raw.stop_reason === "string" ? raw.stop_reason : undefined,
    truncated: raw.truncated === true,
  };
}

/**
 * Read the agent steps collected on a message.
 *
 * Tolerates a missing / malformed `metadata.agent_steps` — an older
 * message (or a message from before P0-3) simply has none.
 */
export function extractAgentSteps(message: Message): AgentStep[] {
  const meta = message.metadata;
  if (!meta || typeof meta !== "object") return [];
  const raw = (meta as Record<string, any>).agent_steps;
  if (!Array.isArray(raw)) return [];
  return raw.filter(
    (s) => s && (s.kind === "llm" || s.kind === "tool")
  ) as AgentStep[];
}

/**
 * Apply one transparency event to a message.
 *
 * Returns the *same reference* when the event carries nothing we
 * display — callers rely on that to skip a re-render.
 */
export function applyAgentEvent(message: Message, ev: AgentEvent): Message {
  const steps = extractAgentSteps(message);
  let next: AgentStep[] | null = null;

  if (ev.type === "tool_call" && ev.tool_call) {
    const c = ev.tool_call;
    next = [
      ...steps,
      {
        kind: "tool",
        index: c.index,
        name: c.name,
        call_id: c.call_id,
        status: "running",
        args_preview: c.args_preview ?? undefined,
      },
    ];
  } else if (ev.type === "tool_result" && ev.tool_result) {
    const r = ev.tool_result;
    const ok = r.ok !== false;
    let matched = false;
    const updated = steps.map((s) => {
      if (
        s.kind === "tool" &&
        s.status === "running" &&
        ((r.call_id && s.call_id === r.call_id) ||
          (!r.call_id && !s.call_id))
      ) {
        matched = true;
        return {
          ...s,
          status: ok ? ("ok" as const) : ("error" as const),
          duration_ms: r.duration_ms ?? s.duration_ms,
          result_preview: r.result_preview ?? s.result_preview,
          error: r.error ?? undefined,
          verification: r.verification ?? s.verification,
        };
      }
      return s;
    });
    // 理论上每个 result 都配得上一个 call;配不上就补一条终态,
    // 免得面板上凭空少一步。
    if (!matched) {
      updated.push({
        kind: "tool",
        index: r.index,
        name: r.name,
        call_id: r.call_id,
        status: ok ? "ok" : "error",
        duration_ms: r.duration_ms,
        result_preview: r.result_preview ?? undefined,
        error: r.error ?? undefined,
        verification: r.verification ?? undefined,
      });
    }
    next = updated;
  } else if (ev.type === "step" && ev.step) {
    const s = ev.step;
    next = [
      ...steps,
      {
        kind: "llm",
        index: s.index,
        name: s.model,
        status: s.ok === false ? "error" : "ok",
        duration_ms: s.duration_ms,
        error: s.error ?? undefined,
        input_tokens: s.input_tokens,
        output_tokens: s.output_tokens,
        total_tokens: s.total_tokens,
        tool_call_count: s.tool_call_count,
      },
    ];
  }

  if (!next) return message;
  return {
    ...message,
    metadata: {
      ...(message.metadata || {}),
      agent_steps: next,
    },
  };
}

/**
 * Apply a transparency event to the message list.
 *
 * The streaming assistant message is the one with `id === 0` (the
 * optimistic placeholder). If no such message exists yet — the model
 * called a tool before emitting any text — one is created so the panel
 * can render immediately.
 */
export function applyAgentEventToMessages(
  messages: Message[],
  ev: AgentEvent,
  convId: number
): Message[] {
  const idx = messages.findIndex((m) => m.role === "assistant" && m.id === 0);
  const current: Message =
    idx === -1
      ? {
          id: 0,
          conversation_id: convId,
          role: "assistant",
          content: "",
          created_at: new Date().toISOString(),
        }
      : messages[idx];
  const updated = applyAgentEvent(current, ev);
  if (updated === current && idx !== -1) return messages;
  if (idx === -1) return [...messages, updated];
  return [...messages.slice(0, idx), updated, ...messages.slice(idx + 1)];
}
