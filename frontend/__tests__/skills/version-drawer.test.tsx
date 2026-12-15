// frontend/__tests__/skills/version-drawer.test.tsx
// P2-4 — 技能版本历史 / 依赖边抽屉的渲染与交互。
//
// 钉住三件事:
//   1. 版本历史按后端返回渲染,当前版本不显示「回滚」按钮;
//   2. 点「回滚」→ 确认 → 调 POST /skills/{id}/rollback;
//   3. 依赖页签显示「钉子陈旧」标记,「重新钉版」调 repin 接口。
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { ConfigProvider, App } from "antd";

const mockListVersions = vi.fn();
const mockListDependencies = vi.fn();
const mockRollback = vi.fn();
const mockRepin = vi.fn();
const mockDeclareDependency = vi.fn();
const mockDeleteDependency = vi.fn();

vi.mock("@/services/skillVersions", () => ({
  skillVersionApi: {
    listVersions: (...args: any[]) => mockListVersions(...args),
    listDependencies: (...args: any[]) => mockListDependencies(...args),
    rollback: (...args: any[]) => mockRollback(...args),
    repin: (...args: any[]) => mockRepin(...args),
    declareDependency: (...args: any[]) => mockDeclareDependency(...args),
    deleteDependency: (...args: any[]) => mockDeleteDependency(...args),
  },
}));

import SkillVersionDrawer from "@/components/skills/SkillVersionDrawer";

const TestWrapper = ({ children }: { children: React.ReactNode }) => (
  <ConfigProvider button={{ autoInsertSpace: false }}>
    <App>{children}</App>
  </ConfigProvider>
);

const skill = { id: 5, name: "技能A", version: "1.1.0" };

const candidates = [
  { id: 5, name: "技能A", version: "1.1.0" },
  { id: 7, name: "前置技能B", version: "2.0.0" },
];

const versionRows = [
  {
    id: 2,
    skill_id: 5,
    version: "1.1.0",
    name: "技能A",
    description: "当前版",
    category: "code",
    content: "新内容",
    type: "prompt",
    change_note: "修了个 typo",
    created_by: 1,
    created_at: "2026-12-01T10:00:00",
  },
  {
    id: 1,
    skill_id: 5,
    version: "1.0.0",
    name: "技能A",
    description: "初版",
    category: "code",
    content: "老内容",
    type: "prompt",
    change_note: null,
    created_by: 1,
    created_at: "2026-11-01T10:00:00",
  },
];

const depRows = [
  {
    skill_id: 5,
    depends_on_skill_id: 7,
    pinned_version: "1.5.0",
    current_version: "2.0.0",
    stale: true,
  },
];

beforeEach(() => {
  vi.clearAllMocks();
  mockListVersions.mockResolvedValue({
    data: { code: 200, message: "ok", data: versionRows },
  });
  mockListDependencies.mockResolvedValue({
    data: { code: 200, message: "ok", data: depRows },
  });
  mockRollback.mockResolvedValue({
    data: { code: 200, message: "ok", data: null },
  });
  mockRepin.mockResolvedValue({
    data: { code: 200, message: "ok", data: null },
  });
  mockDeclareDependency.mockResolvedValue({
    data: { code: 200, message: "ok", data: depRows[0] },
  });
  mockDeleteDependency.mockResolvedValue({
    data: { code: 200, message: "ok", data: null },
  });
});

function renderDrawer() {
  return render(
    <TestWrapper>
      <SkillVersionDrawer
        open
        skill={skill}
        candidates={candidates}
        onClose={() => {}}
        onChanged={() => {}}
      />
    </TestWrapper>,
  );
}

describe("SkillVersionDrawer — 版本历史", () => {
  it("渲染后端返回的版本行,并标出当前版本", async () => {
    renderDrawer();

    await waitFor(() => {
      expect(mockListVersions).toHaveBeenCalledWith(5);
    });
    expect(await screen.findByText("1.1.0")).toBeInTheDocument();
    expect(await screen.findByText("1.0.0")).toBeInTheDocument();
    expect(await screen.findByText("修了个 typo")).toBeInTheDocument();
  });

  it("当前版本不显示回滚按钮,历史版本点回滚会调 rollback 接口", async () => {
    renderDrawer();

    await screen.findByText("1.0.0");
    // 两个版本行 → 只有历史版本那一行有「回滚」按钮。
    const rollbackButtons = await screen.findAllByRole("button", {
      name: /回滚/,
    });
    expect(rollbackButtons).toHaveLength(1);

    fireEvent.click(rollbackButtons[0]);
    const confirmBtn = await waitFor(() => {
      const btn = document.querySelector(
        ".ant-popconfirm-buttons .ant-btn-primary",
      ) as HTMLElement | null;
      expect(btn).toBeTruthy();
      return btn!;
    });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(mockRollback).toHaveBeenCalledWith(5, "1.0.0", "回滚到 1.0.0");
    });
  });
});

describe("SkillVersionDrawer — 依赖边", () => {
  it("依赖页签显示钉子陈旧标记,并能显式重钉", async () => {
    renderDrawer();

    await screen.findByText("1.1.0");
    fireEvent.click(screen.getByText(/依赖 \(/));

    expect(await screen.findByText("前置技能B")).toBeInTheDocument();
    expect(await screen.findByText("钉子陈旧")).toBeInTheDocument();
    // 钉的是 1.5.0,前置当前是 2.0.0 —— 两个版本号都要在表里。
    expect(screen.getByText("1.5.0")).toBeInTheDocument();
    expect(screen.getByText("2.0.0")).toBeInTheDocument();

    const repinBtn = await screen.findByRole("button", { name: /重新钉版/ });
    fireEvent.click(repinBtn);

    await waitFor(() => {
      expect(mockRepin).toHaveBeenCalledWith(5, 7);
    });
  });
});
