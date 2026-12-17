// frontend/__tests__/memory/blocks.test.tsx
// S4(2026-12-17 虚拟上下文方案 · 提案 D)—— /dashboard/memory/blocks 测试。
//
// 覆盖方案 D.4 的四个必测点:
//   1. 列表渲染 —— 记忆块行(标签 / 版本 / 状态 / 作用域)正确上屏
//   2. 过滤     —— scope / scope_key 变化后重新请求,且 scope=user 时
//                  **不**把 scope_key 发给后端(后端强制用当前用户)
//   3. 失效动作 —— 点「失效」→ 填原因 → 调 invalidate 接口(不删行)
//   4. 空态     —— 没有记忆块时显示占位文案
//
// 另加:详情抽屉(正文 + 版本链)。

import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import { App, ConfigProvider } from "antd";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// ---------- mock 服务 ----------

const mockList = vi.fn();
const mockInvalidate = vi.fn();
const mockWrite = vi.fn();
const mockSearch = vi.fn();

vi.mock("@/services/memory_blocks", () => ({
  listMemoryBlocks: (...args: any[]) => mockList(...args),
  invalidateMemoryBlock: (...args: any[]) => mockInvalidate(...args),
  writeMemoryBlock: (...args: any[]) => mockWrite(...args),
  searchMemoryBlocks: (...args: any[]) => mockSearch(...args),
}));

import MemoryBlocksPage from "@/app/dashboard/memory/blocks/page";

// ---------- 测试脚手架 ----------

const TestWrapper = ({ children }: { children: React.ReactNode }) => {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return (
    <ConfigProvider button={{ autoInsertSpace: false }}>
      <App>
        <QueryClientProvider client={qc}>{children}</QueryClientProvider>
      </App>
    </ConfigProvider>
  );
};

const BLOCK_CORE = {
  id: 11,
  scope: "agent",
  scope_key: "3",
  block_type: "core",
  label: "persona",
  content: "用户是华东区店长",
  description: null,
  limit_chars: null,
  version: 2,
  superseded_by: null,
  invalidated_at: null,
  invalidated_reason: null,
  session_id: null,
  turn_id: null,
  source: "api",
  content_ref: null,
  importance: 8,
  created_at: "2026-12-01T10:00:00Z",
};

const BLOCK_RECALL = {
  id: 12,
  scope: "agent",
  scope_key: "3",
  block_type: "recall",
  label: "fact",
  content: "用户周三要巡店",
  description: null,
  limit_chars: null,
  version: 1,
  superseded_by: null,
  invalidated_at: null,
  invalidated_reason: null,
  session_id: 77,
  turn_id: 4,
  source: "api",
  content_ref: null,
  importance: 5,
  created_at: "2026-12-02T10:00:00Z",
};

/** v1 已被 v2 取代 —— 用来验证版本链。 */
const BLOCK_CORE_V1 = {
  ...BLOCK_CORE,
  id: 10,
  version: 1,
  content: "用户是华北区店长",
  superseded_by: 11,
};

beforeEach(() => {
  vi.clearAllMocks();
  mockList.mockResolvedValue([BLOCK_CORE, BLOCK_RECALL]);
  mockInvalidate.mockResolvedValue({
    ...BLOCK_RECALL,
    invalidated_at: "2026-12-18T00:00:00Z",
    invalidated_reason: "与新事实矛盾",
  });
  mockWrite.mockResolvedValue(BLOCK_CORE);
  mockSearch.mockResolvedValue({ hits: [], total: 0, citation_ids: [] });
});

describe("MemoryBlocksPage — S4 记忆可观测 UI", () => {
  it("列表渲染:记忆块的标签 / 版本 / 状态 / 作用域上屏", async () => {
    render(<MemoryBlocksPage />, { wrapper: TestWrapper });

    await waitFor(() => {
      expect(screen.getByText("persona")).toBeInTheDocument();
    });
    expect(screen.getByText("fact")).toBeInTheDocument();
    // 版本列渲染成 v2 / v1
    expect(screen.getByText("v2")).toBeInTheDocument();
    expect(screen.getByText("v1")).toBeInTheDocument();
    // 作用域列渲染 "智能体 · 3"(下拉里的选项文案里也含"智能体",用 getAll)
    expect(screen.getAllByText(/智能体/).length).toBeGreaterThan(0);
    // 状态列 —— 两条都还生效
    expect(screen.getAllByText("生效中")).toHaveLength(2);
    // 类型列
    expect(screen.getByText("常驻 (core)")).toBeInTheDocument();
    expect(screen.getByText("会话 (recall)")).toBeInTheDocument();
  });

  it("过滤:填 scope_key 后点查询,scope_key 传给后端", async () => {
    render(<MemoryBlocksPage />, { wrapper: TestWrapper });

    await waitFor(() => {
      expect(mockList).toHaveBeenCalled();
    });

    const input = screen.getByLabelText("作用域标识");
    fireEvent.change(input, { target: { value: "3" } });
    fireEvent.click(screen.getByRole("button", { name: "查询" }));

    await waitFor(() => {
      const calls = mockList.mock.calls.map((c: any[]) => c[0]);
      expect(calls.some((p: any) => p.scope_key === "3")).toBe(true);
    });
  });

  it("过滤:切到 user 作用域后请求里不带 scope_key(后端强制当前用户)", async () => {
    render(<MemoryBlocksPage />, { wrapper: TestWrapper });

    await waitFor(() => {
      expect(mockList).toHaveBeenCalled();
    });

    // 打开作用域下拉,选 user
    const scopeSelect = screen.getAllByRole("combobox")[0];
    fireEvent.mouseDown(scopeSelect);
    await waitFor(() => {
      const options = document.querySelectorAll(".ant-select-item-option");
      expect(
        Array.from(options).some((o) => o.textContent?.includes("user(当前用户)")),
      ).toBe(true);
    });
    const options = document.querySelectorAll(".ant-select-item-option");
    const userOption = Array.from(options).find((o) =>
      o.textContent?.includes("user(当前用户)"),
    );
    if (userOption) fireEvent.click(userOption);

    fireEvent.click(screen.getByRole("button", { name: "查询" }));

    await waitFor(() => {
      const calls = mockList.mock.calls.map((c: any[]) => c[0]);
      const userCall = calls.find((p: any) => p.scope === "user");
      expect(userCall).toBeTruthy();
      expect(userCall.scope_key).toBeUndefined();
    });
  });

  it("失效动作:点「失效」→ 填原因 → 调 invalidate 接口(不删行)", async () => {
    render(<MemoryBlocksPage />, { wrapper: TestWrapper });

    await waitFor(() => {
      expect(screen.getByText("persona")).toBeInTheDocument();
    });

    // 表头行里的「失效」链接(两行都有,取第一个)
    fireEvent.click(screen.getAllByText("失效")[0]);

    // 弹窗出现 —— 强调的是"标记失效"而不是"删除"
    await waitFor(() => {
      expect(screen.getByText("标记记忆失效")).toBeInTheDocument();
    });
    expect(screen.getByText(/这条记忆将被标记为失效,但不会被删除/)).toBeInTheDocument();

    const textarea = screen.getByPlaceholderText(/与新事实矛盾/);
    fireEvent.change(textarea, { target: { value: "与新事实矛盾" } });

    fireEvent.click(screen.getByRole("button", { name: "标记失效" }));

    await waitFor(() => {
      expect(mockInvalidate).toHaveBeenCalledWith(11, "与新事实矛盾");
    });
  });

  it("空态:没有记忆块时显示占位文案", async () => {
    mockList.mockResolvedValue([]);
    render(<MemoryBlocksPage />, { wrapper: TestWrapper });

    await waitFor(() => {
      expect(screen.getByText("该作用域下还没有记忆块")).toBeInTheDocument();
    });
  });

  it("详情抽屉:打开后展示正文与版本链", async () => {
    mockList.mockResolvedValue([BLOCK_CORE_V1, BLOCK_CORE, BLOCK_RECALL]);
    render(<MemoryBlocksPage />, { wrapper: TestWrapper });

    await waitFor(() => {
      expect(screen.getAllByText("persona").length).toBeGreaterThan(0);
    });

    // 打开 #11(v2)那条 —— 表格第一行是 v1,别点错。
    const row = screen.getByText("#11").closest("tr");
    expect(row).toBeTruthy();
    fireEvent.click(within(row as HTMLElement).getByText("详情"));

    await waitFor(() => {
      expect(screen.getByTestId("memory-block-content")).toBeInTheDocument();
    });
    // v2 的正文
    expect(screen.getByTestId("memory-block-content").textContent).toContain(
      "用户是华东区店长",
    );
    // 版本链 —— 同 label 的两个版本
    expect(screen.getByText("版本链 (2)")).toBeInTheDocument();
  });
});
