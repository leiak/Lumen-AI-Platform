/**
 * P2-2 引用契约 —— 前端溯源的组件级测试。
 *
 * 覆盖两件事:
 * 1. 正文里的引用标记(`[记忆#550]`)渲染成可点击角标;
 * 2. 点角标弹出溯源弹窗,显示当初被引用的那段原文。
 *
 * 另有一条回归:引用清单里没有的标记(模型幻觉)不能变成角标 ——
 * 做成死链反而误导用户。
 */
import { describe, it, expect } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { ConfigProvider } from "antd";
import { MessageBubble } from "@/components/chat/MessageBubble";
import { Citations } from "@/components/chat/Citations";
import type { Message } from "@/types/chat";

const TestWrapper = ({ children }: { children: React.ReactNode }) => (
  <ConfigProvider button={{ autoInsertSpace: false }}>{children}</ConfigProvider>
);

const citations = [
  {
    citation_id: "记忆#550",
    kind: "memory",
    ref_id: "550",
    title: "记忆 · fact",
    snippet: "本店本月销售额 120 万元",
  },
  {
    citation_id: "网页#1",
    kind: "web",
    title: "某新闻",
    snippet: "新闻摘要内容",
    url: "https://example.com/a",
  },
];

const msgWithCitations = (content: string): Message => ({
  id: 1,
  conversation_id: 1,
  role: "assistant",
  content,
  created_at: new Date().toISOString(),
  metadata: { citations },
});

describe("MessageBubble 引用角标", () => {
  it("正文里的引用标记渲染成角标按钮", () => {
    render(
      <MessageBubble message={msgWithCitations("销售额是 120 万[记忆#550]")} />,
      { wrapper: TestWrapper },
    );
    const chip = document.querySelector(".chat-md-citation");
    expect(chip).not.toBeNull();
    expect(chip?.textContent).toContain("记忆#550");
  });

  it("点角标弹出溯源弹窗,显示被引用的原文片段", () => {
    render(
      <MessageBubble message={msgWithCitations("销售额是 120 万[记忆#550]")} />,
      { wrapper: TestWrapper },
    );
    const chip = document.querySelector(".chat-md-citation") as HTMLElement;
    expect(chip).not.toBeNull();
    fireEvent.click(chip);
    expect(screen.getByText("本店本月销售额 120 万元")).toBeInTheDocument();
  });

  it("对不上清单的标记(幻觉引用)不渲染成角标", () => {
    render(
      <MessageBubble message={msgWithCitations("我瞎编的 [记忆#999]")} />,
      { wrapper: TestWrapper },
    );
    expect(document.querySelector(".chat-md-citation")).toBeNull();
    expect(screen.getByText(/我瞎编的/)).toBeInTheDocument();
  });

  it("没有引用清单时正文照常渲染", () => {
    const msg: Message = {
      id: 2,
      conversation_id: 1,
      role: "assistant",
      content: "普通回答[记忆#550]",
      created_at: new Date().toISOString(),
    };
    render(<MessageBubble message={msg} />, { wrapper: TestWrapper });
    expect(document.querySelector(".chat-md-citation")).toBeNull();
    expect(screen.getByText(/普通回答/)).toBeInTheDocument();
  });
});

describe("Citations 角标列表", () => {
  it("角标编号用 citation_id —— 和正文里的标记是同一个号", () => {
    render(<Citations sources={citations} />, { wrapper: TestWrapper });
    const chips = document.querySelectorAll(".chat-citation-chip__index");
    expect(chips).toHaveLength(2);
    expect(chips[0].textContent).toBe("记忆#550");
    expect(chips[1].textContent).toBe("网页#1");
  });

  it("没有 citation_id 时退回序号", () => {
    render(
      <Citations sources={[{ title: "老来源", url: "https://a" }]} />,
      { wrapper: TestWrapper },
    );
    const chip = document.querySelector(".chat-citation-chip__index");
    expect(chip?.textContent).toBe("1");
  });

  it("onPreview 存在时不自己开弹窗(交给调用方统一处理)", () => {
    let clicked: unknown = null;
    render(
      <Citations sources={citations} onPreview={(c) => (clicked = c)} />,
      { wrapper: TestWrapper },
    );
    const btn = document.querySelector(
      ".chat-citation-chip",
    ) as HTMLElement;
    fireEvent.click(btn);
    expect((clicked as any)?.citation_id).toBe("记忆#550");
    // 内部弹窗没开
    expect(document.querySelector(".ant-modal")).toBeNull();
  });

  it("S4:记忆来源的溯源弹窗里带「查看记忆块详情」深链", () => {
    render(<Citations sources={citations} />, { wrapper: TestWrapper });
    // 点第一个角标(记忆)—— 弹出溯源弹窗
    fireEvent.click(
      document.querySelectorAll(".chat-citation-chip")[0] as HTMLElement,
    );
    const link = screen.getByTestId("citation-memory-deep-link");
    expect(link.getAttribute("href")).toBe(
      "/dashboard/memory/blocks?block_id=550",
    );
  });
});
