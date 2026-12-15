// frontend/__tests__/agent-team/team-chat-modal.test.tsx
// 团队对话弹窗 —— 从已 sunset 的 `POST /agent-teams/{id}/chat` 迁到 P2-5 的
// `/runs` 主路径之后的行为钉死。
//
// 覆盖:
//   1. 发消息走 createRun + streamRun(不再碰废弃的 chat 端点);
//   2. run_done 之后回服务端重拉消息(折叠区要 worker_outputs 元数据);
//   3. interrupt → 审批弹窗 → 批准 → resumeRun + 重新订阅流;
//   4. error 事件 → 内联 Alert,不用 toast。
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { ConfigProvider, App } from "antd";

const mockListConversations = vi.fn();
const mockCreateConversation = vi.fn();
const mockGetMessages = vi.fn();
const mockDeleteConversation = vi.fn();
const mockGetTeam = vi.fn();

const mockCreateRun = vi.fn();
const mockStreamRun = vi.fn();
const mockResumeRun = vi.fn();

vi.mock("@/services/agentTeam", () => ({
  agentTeamApi: {
    listConversations: (...args: any[]) => mockListConversations(...args),
    createConversation: (...args: any[]) => mockCreateConversation(...args),
    getMessages: (...args: any[]) => mockGetMessages(...args),
    deleteConversation: (...args: any[]) => mockDeleteConversation(...args),
    get: (...args: any[]) => mockGetTeam(...args),
  },
}));

vi.mock("@/services/agentTeamRun", () => ({
  createRun: (...args: any[]) => mockCreateRun(...args),
  streamRun: (...args: any[]) => mockStreamRun(...args),
  resumeRun: (...args: any[]) => mockResumeRun(...args),
}));

import TeamChatModal from "@/components/agent-team/TeamChatModal";

const TestWrapper = ({ children }: { children: React.ReactNode }) => (
  <ConfigProvider>
    <App>{children}</App>
  </ConfigProvider>
);

const TEAM = { id: 7, name: "客服三人组", manager_agent_id: 11 };

/** 服务端返回的消息(助手消息带 worker_outputs 元数据)。 */
const SERVER_MESSAGES = [
  {
    id: 1,
    conversation_id: 42,
    role: "user" as const,
    content: "帮我查一下退款政策",
    metadata: null,
    created_at: "2026-12-15T10:00:00",
  },
  {
    id: 2,
    conversation_id: 42,
    role: "assistant" as const,
    content: "退款政策是 7 天内无理由。",
    metadata: {
      routing_decision: [21],
      worker_outputs: [
        {
          agent_id: 21,
          agent_name: "退款助手",
          role: "worker",
          response: "政策原文:7 天内无理由退货。",
        },
      ],
      policy_used: "manager_decides",
      manager_reasoning: "这个问题归退款助手管。",
    },
    created_at: "2026-12-15T10:00:05",
  },
];

/** 让 mockStreamRun 按脚本吐事件。 */
function scriptStream(events: any[]) {
  mockStreamRun.mockImplementation(async function* () {
    for (const ev of events) {
      yield ev;
    }
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  mockListConversations.mockResolvedValue({
    data: { code: 200, message: "ok", data: [] },
  });
  mockCreateConversation.mockResolvedValue({
    data: { code: 200, message: "ok", data: { id: 99, title: "新对话" } },
  });
  mockGetMessages.mockResolvedValue({
    data: { code: 200, message: "ok", data: [] },
  });
  mockDeleteConversation.mockResolvedValue({
    data: { code: 200, message: "ok", data: null },
  });
  mockGetTeam.mockResolvedValue({
    data: { code: 200, message: "ok", data: { id: 7, members: [] } },
  });
  mockCreateRun.mockResolvedValue({ id: 100, team_id: 7, conversation_id: 42 });
  mockResumeRun.mockResolvedValue({ id: 100 });
  scriptStream([]);
});

function renderModal() {
  return render(
    <TestWrapper>
      <TeamChatModal open team={TEAM} onClose={() => {}} />
    </TestWrapper>,
  );
}

async function sendMessage(text: string) {
  const input = await screen.findByPlaceholderText("向团队提问...");
  fireEvent.change(input, { target: { value: text } });
  fireEvent.click(screen.getByRole("button", { name: /发送/ }));
}

describe("TeamChatModal — 走 /runs 主路径", () => {
  it("发消息建 run 并订阅执行流,不再调废弃的 chat 端点", async () => {
    scriptStream([
      { event: "run_started", data: { run_id: 100, thread_id: "t", status: "running", conversation_id: 42 } },
      { event: "run_done", data: { run_id: 100, status: "completed", final_answer: "答案", conversation_id: 42, latency_ms: 12 } },
    ]);
    renderModal();
    await sendMessage("查退款政策");

    await waitFor(() => {
      expect(mockCreateRun).toHaveBeenCalledTimes(1);
    });
    const [teamId, payload] = mockCreateRun.mock.calls[0];
    expect(teamId).toBe(7);
    expect(payload.message).toBe("查退款政策");
    // 默认关掉 HiTL —— 聊天流不该停在等人审批上。
    expect(payload.enable_hil).toBe(false);

    await waitFor(() => {
      expect(mockStreamRun).toHaveBeenCalledTimes(1);
    });
    const [streamTeamId, runId] = mockStreamRun.mock.calls[0];
    expect(streamTeamId).toBe(7);
    expect(runId).toBe(100);
  });

  it("run_done 之后回服务端重拉消息(折叠区要 worker_outputs)", async () => {
    scriptStream([
      { event: "run_started", data: { run_id: 100, thread_id: "t", status: "running", conversation_id: 42 } },
      { event: "run_done", data: { run_id: 100, status: "completed", final_answer: "答案", conversation_id: 42, latency_ms: 12 } },
    ]);
    mockGetMessages.mockResolvedValue({
      data: { code: 200, message: "ok", data: SERVER_MESSAGES },
    });
    renderModal();
    await sendMessage("查退款政策");

    expect(await screen.findByText("退款政策是 7 天内无理由。")).toBeInTheDocument();
    // 折叠区:策略 / Manager 思路 / Worker 输出
    expect(await screen.findByText("manager_decides")).toBeInTheDocument();
    expect(await screen.findByText("这个问题归退款助手管。")).toBeInTheDocument();
    expect(await screen.findByText("退款助手")).toBeInTheDocument();
  });

  it("节点事件渲染成执行时间线", async () => {
    scriptStream([
      { event: "node_start", data: { step: "decide_routing", trace_id: "x" } },
      { event: "node_end", data: { step: "decide_routing", trace_id: "x", chosen_count: 1 } },
      { event: "run_done", data: { run_id: 100, status: "completed", final_answer: "答案", conversation_id: 42, latency_ms: 12 } },
    ]);
    renderModal();
    await sendMessage("查退款政策");

    expect(await screen.findByText("路由决策")).toBeInTheDocument();
  });

  it("中断 → 审批弹窗 → 批准 → resumeRun 并重新订阅流", async () => {
    scriptStream([
      { event: "interrupt", data: { run_id: 100, phase: "plan", payload: { phase: "plan", proposed_workers: [1], worker_outputs: [], manager_reasoning: "先跑一个" } } },
    ]);
    renderModal();
    await sendMessage("查退款政策");

    expect(await screen.findByText("计划审批")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /批准并继续/ }));

    await waitFor(() => {
      expect(mockResumeRun).toHaveBeenCalledWith(7, 100, "approve", undefined);
    });
    // 决策只是落库 —— 图还没继续跑,要重新订阅一次流。
    await waitFor(() => {
      expect(mockStreamRun).toHaveBeenCalledTimes(2);
    });
  });

  it("流报错时用内联 Alert 显示,不用 toast", async () => {
    scriptStream([
      { event: "error", data: { error: "模型不可用", run_id: 100 } },
    ]);
    renderModal();
    await sendMessage("查退款政策");

    expect(await screen.findByText("团队对话出错")).toBeInTheDocument();
    expect(await screen.findByText("模型不可用")).toBeInTheDocument();
  });
});
