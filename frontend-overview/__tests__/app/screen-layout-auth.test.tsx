// frontend-overview/__tests__/app/screen-layout-auth.test.tsx
// 运营大屏的登录门回归测试。
//
// ⚠️ 2026-12-22:后端 `/screen/*` 从「匿名可访问」收紧成 `require_admin`,
// 大屏必须有 token。前端配套加了登录门:
//   - 没有 token → 跳 /login,且**不渲染**大屏内容(不能先闪一下再跳);
//   - 有 token → 正常渲染。
//
// 这组测试锁住的就是「闪一下」和「忘了跳」这两种回归。
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";

const replace = vi.fn();
vi.mock("next/navigation", () => ({
  useRouter: () => ({ replace, push: vi.fn(), prefetch: vi.fn() }),
}));

vi.mock("@/components/overview/RangeSelector", () => ({
  RangeSelector: () => <div data-testid="range-selector" />,
}));

import ScreenLayout from "@/app/(screen)/layout";

describe("ScreenLayout 登录门", () => {
  beforeEach(() => {
    replace.mockClear();
    localStorage.clear();
  });

  afterEach(() => {
    localStorage.clear();
  });

  it("没有 token 时跳登录页,且不渲染大屏内容", async () => {
    render(
      <ScreenLayout>
        <div data-testid="screen-content">大屏内容</div>
      </ScreenLayout>,
    );

    await waitFor(() => {
      expect(replace).toHaveBeenCalledWith("/login");
    });
    expect(screen.queryByTestId("screen-content")).not.toBeInTheDocument();
  });

  it("有 token 时渲染大屏内容,不跳转", async () => {
    localStorage.setItem("access_token", "fake-token");

    render(
      <ScreenLayout>
        <div data-testid="screen-content">大屏内容</div>
      </ScreenLayout>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("screen-content")).toBeInTheDocument();
    });
    expect(replace).not.toHaveBeenCalled();
  });
});
