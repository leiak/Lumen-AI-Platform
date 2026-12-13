/**
 * Tests for the P0-3 agent transparency events.
 *
 * The backend streams `tool_call` / `tool_result` / `step` events over
 * SSE; the frontend folds them into `metadata.agent_steps` and renders
 * them in the "执行过程" panel. These tests cover the folding logic
 * (pure, in lib/chat-sse-utils) and the rendering.
 */
import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { ConfigProvider } from "antd";
import {
  applyAgentEvent,
  applyAgentEventToMessages,
  extractAgentSteps,
  extractStopInfo,
  mergeDoneMetadata,
} from "@/lib/chat-sse-utils";
import { AgentStepsPanel } from "@/components/chat/AgentStepsPanel";
import { MessageBubble } from "@/components/chat/MessageBubble";
import type { Message } from "@/types/chat";

const TestWrapper = ({ children }: { children: React.ReactNode }) => (
  <ConfigProvider button={{ autoInsertSpace: false }}>{children}</ConfigProvider>
);

const baseMsg: Message = {
  id: 0,
  conversation_id: 1,
  role: "assistant",
  content: "",
  created_at: "2026-06-04T00:00:00Z",
};

describe("applyAgentEvent", () => {
  it("returns the same message for events we don't display", () => {
    expect(applyAgentEvent(baseMsg, { type: "content" })).toBe(baseMsg);
    expect(applyAgentEvent(baseMsg, {})).toBe(baseMsg);
  });

  it("records a tool_call as a running tool step", () => {
    const out = applyAgentEvent(baseMsg, {
      type: "tool_call",
      tool_call: {
        index: 0,
        name: "http_post",
        call_id: "call_1",
        args_preview: "url='https://example.com'",
      },
    });
    const steps = extractAgentSteps(out);
    expect(steps).toHaveLength(1);
    expect(steps[0]).toMatchObject({
      kind: "tool",
      name: "http_post",
      call_id: "call_1",
      status: "running",
      args_preview: "url='https://example.com'",
    });
  });

  it("pairs a tool_result with its tool_call by call_id", () => {
    const withCall = applyAgentEvent(baseMsg, {
      type: "tool_call",
      tool_call: { index: 0, name: "http_post", call_id: "call_1" },
    });
    const out = applyAgentEvent(withCall, {
      type: "tool_result",
      tool_result: {
        index: 0,
        name: "http_post",
        call_id: "call_1",
        ok: true,
        duration_ms: 120,
        result_preview: "done",
      },
    });
    const steps = extractAgentSteps(out);
    expect(steps).toHaveLength(1);
    expect(steps[0].status).toBe("ok");
    expect(steps[0].duration_ms).toBe(120);
    expect(steps[0].result_preview).toBe("done");
  });

  it("marks a failed tool_result as error and keeps the message", () => {
    const withCall = applyAgentEvent(baseMsg, {
      type: "tool_call",
      tool_call: { index: 0, name: "http_post", call_id: "call_1" },
    });
    const out = applyAgentEvent(withCall, {
      type: "tool_result",
      tool_result: {
        call_id: "call_1",
        ok: false,
        error: "TimeoutError: boom",
      },
    });
    const steps = extractAgentSteps(out);
    expect(steps[0].status).toBe("error");
    expect(steps[0].error).toBe("TimeoutError: boom");
  });

  it("records an LLM step with token usage", () => {
    const out = applyAgentEvent(baseMsg, {
      type: "step",
      step: {
        kind: "llm",
        index: 0,
        model: "qwen2.5:7b",
        ok: true,
        duration_ms: 42,
        input_tokens: 10,
        output_tokens: 5,
        total_tokens: 15,
        tool_call_count: 1,
      },
    });
    const steps = extractAgentSteps(out);
    expect(steps).toHaveLength(1);
    expect(steps[0].kind).toBe("llm");
    expect(steps[0].name).toBe("qwen2.5:7b");
    expect(steps[0].total_tokens).toBe(15);
  });

  it("does not mutate the input message", () => {
    applyAgentEvent(baseMsg, {
      type: "tool_call",
      tool_call: { name: "x", call_id: "c" },
    });
    expect(baseMsg.metadata).toBeUndefined();
  });

  it("carries the verification verdict into the tool step (P1-3)", () => {
    const withCall = applyAgentEvent(baseMsg, {
      type: "tool_call",
      tool_call: { index: 0, name: "sql", call_id: "call_1" },
    });
    const out = applyAgentEvent(withCall, {
      type: "tool_result",
      tool_result: {
        index: 0,
        name: "sql",
        call_id: "call_1",
        ok: true,
        verification: {
          verdict: "fail",
          attempt: 2,
          max_rounds: 4,
          violations: ["返回里没有用户要的月份"],
        },
      },
    });
    const steps = extractAgentSteps(out);
    expect(steps[0].verification).toMatchObject({
      verdict: "fail",
      attempt: 2,
      max_rounds: 4,
    });
  });
});

describe("applyAgentEventToMessages", () => {
  it("creates the assistant placeholder when the model calls a tool before answering", () => {
    const out = applyAgentEventToMessages(
      [],
      { type: "tool_call", tool_call: { name: "http_post", call_id: "call_1" } },
      7
    );
    expect(out).toHaveLength(1);
    expect(out[0].role).toBe("assistant");
    expect(out[0].id).toBe(0);
    expect(out[0].conversation_id).toBe(7);
    expect(extractAgentSteps(out[0])).toHaveLength(1);
  });

  it("updates the existing placeholder in place", () => {
    const msgs: Message[] = [
      { ...baseMsg, content: "partial" },
    ];
    const out = applyAgentEventToMessages(
      msgs,
      { type: "tool_call", tool_call: { name: "http_post", call_id: "call_1" } },
      1
    );
    expect(out).toHaveLength(1);
    expect(out[0].content).toBe("partial");
    expect(extractAgentSteps(out[0])).toHaveLength(1);
  });

  it("keeps other messages untouched", () => {
    const msgs: Message[] = [
      { ...baseMsg, id: 5, role: "user", content: "hi" },
    ];
    const out = applyAgentEventToMessages(
      msgs,
      { type: "step", step: { kind: "llm", model: "m", ok: true } },
      1
    );
    expect(out).toHaveLength(2);
    expect(out[0].role).toBe("user");
  });
});

describe("AgentStepsPanel", () => {
  it("renders nothing when there are no steps", () => {
    render(<AgentStepsPanel steps={[]} />, { wrapper: TestWrapper });
    expect(screen.queryByTestId("agent-steps-panel")).toBeNull();
  });

  it("shows the tool name and its result preview", () => {
    render(
      <AgentStepsPanel
        steps={[
          {
            kind: "tool",
            name: "http_post",
            call_id: "call_1",
            status: "ok",
            duration_ms: 120,
            result_preview: "tool-output",
          },
        ]}
      />,
      { wrapper: TestWrapper }
    );
    expect(screen.getByTestId("agent-steps-panel")).toBeInTheDocument();
    expect(screen.getByText("http_post")).toBeInTheDocument();
  });

  it("marks a tool step whose result failed the grounding check (P1-3)", () => {
    render(
      <AgentStepsPanel
        steps={[
          {
            kind: "tool",
            name: "skill_3_text2sql",
            call_id: "call_1",
            status: "ok",
            duration_ms: 120,
            result_preview: "rows=0",
            verification: {
              verdict: "fail",
              attempt: 1,
              max_rounds: 4,
              violations: ["返回里没有用户要的月份"],
            },
          },
        ]}
      />,
      { wrapper: TestWrapper }
    );
    expect(screen.getByText(/结果未通过校验/)).toBeInTheDocument();
  });

  it("does not mark steps that passed or were skipped (P1-3)", () => {
    render(
      <AgentStepsPanel
        steps={[
          {
            kind: "tool",
            name: "ok_tool",
            call_id: "c1",
            status: "ok",
            verification: { verdict: "pass", attempt: 1, max_rounds: 4 },
          },
          {
            kind: "tool",
            name: "skip_tool",
            call_id: "c2",
            status: "ok",
            verification: { verdict: "skip", attempt: 1, max_rounds: 4 },
          },
        ]}
      />,
      { wrapper: TestWrapper }
    );
    expect(screen.queryByText(/结果未通过校验/)).toBeNull();
  });
});

describe("MessageBubble with agent steps", () => {
  it("renders the execution panel when metadata.agent_steps is present", () => {
    render(
      <MessageBubble
        message={{
          ...baseMsg,
          content: "the answer",
          metadata: {
            agent_steps: [
              {
                kind: "tool",
                name: "http_post",
                call_id: "call_1",
                status: "ok",
                duration_ms: 30,
              },
            ],
          },
        }}
      />,
      { wrapper: TestWrapper }
    );
    expect(screen.getByTestId("agent-steps-panel")).toBeInTheDocument();
  });

  it("does NOT render the panel for a plain message", () => {
    render(
      <MessageBubble message={{ ...baseMsg, content: "the answer" }} />,
      { wrapper: TestWrapper }
    );
    expect(screen.queryByTestId("agent-steps-panel")).toBeNull();
  });
});

describe("stop reason (P0-4)", () => {
  it("mergeDoneMetadata patches the stop reason onto the message", () => {
    const out = mergeDoneMetadata(baseMsg, {
      content: "",
      done: true,
      conversation_id: 1,
      stop_reason: "budget_exhausted",
      truncated: true,
    });
    expect((out.metadata as any).stop_reason).toBe("budget_exhausted");
    expect((out.metadata as any).truncated).toBe(true);
  });

  it("mergeDoneMetadata leaves the message untouched when there is no stop info", () => {
    const out = mergeDoneMetadata(baseMsg, {
      content: "",
      done: true,
      conversation_id: 1,
    });
    expect(out).toBe(baseMsg);
  });

  it("extractStopInfo tolerates a message without metadata", () => {
    expect(extractStopInfo(baseMsg)).toEqual({
      stop_reason: undefined,
      truncated: false,
    });
  });

  it("extractStopInfo reads the patched values", () => {
    const out = mergeDoneMetadata(baseMsg, {
      content: "",
      done: true,
      conversation_id: 1,
      stop_reason: "no_progress",
      truncated: true,
    });
    expect(extractStopInfo(out)).toEqual({
      stop_reason: "no_progress",
      truncated: true,
    });
  });

  it("the panel shows a warning tag when the turn was truncated", () => {
    render(
      <AgentStepsPanel
        steps={[
          {
            kind: "tool",
            name: "http_post",
            call_id: "call_1",
            status: "ok",
            duration_ms: 30,
          },
        ]}
        stopReason="budget_exhausted"
        truncated
      />,
      { wrapper: TestWrapper }
    );
    expect(screen.getByText("已达工具轮次上限")).toBeInTheDocument();
  });

  it("the panel shows no warning tag for a normal stop", () => {
    render(
      <AgentStepsPanel
        steps={[
          {
            kind: "tool",
            name: "http_post",
            call_id: "call_1",
            status: "ok",
            duration_ms: 30,
          },
        ]}
        stopReason="model_done"
        truncated={false}
      />,
      { wrapper: TestWrapper }
    );
    expect(screen.queryByText("已达工具轮次上限")).toBeNull();
  });
});
