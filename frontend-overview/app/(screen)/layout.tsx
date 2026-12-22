"use client";
import { ReactNode, useEffect } from "react";
import { useRouter } from "next/navigation";
import { Button, Typography } from "antd";
import { LogoutOutlined } from "@ant-design/icons";
import { RangeSelector } from "@/components/overview/RangeSelector";
import { useScreenToken } from "@/hooks/useScreenToken";
import { logout } from "@/services/auth";

// ⚠️ 2026-12-22:``/screen/*`` 端点不再匿名可访问(后端加了
// ``require_admin``),所以这里加登录门:没有 token 就跳 ``/login``。
//
// 之前(2026-06-06)是「screen endpoints are public, so the layout
// renders immediately with no token gate」—— 那正是匿名跨租户看运营
// 数据的根因。
export default function ScreenLayout({ children }: { children: ReactNode }) {
  const router = useRouter();
  const { ready, token } = useScreenToken();

  // 没有 token → 跳登录页。放在 effect 里(而不是渲染期直接跳),
  // 避免 SSR / hydration 不一致。
  useEffect(() => {
    if (ready && !token) {
      void router.replace("/login");
    }
  }, [ready, token, router]);

  if (!ready || !token) {
    return (
      <div style={{ minHeight: "100vh", display: "flex", alignItems: "center", justifyContent: "center" }}>
        <Typography.Text type="secondary">正在校验登录状态…</Typography.Text>
      </div>
    );
  }

  return (
    <div>
      <header style={{ display: "flex", justifyContent: "space-between", alignItems: "center",
                       padding: "12px 16px", borderBottom: "1px solid rgba(0,217,255,0.2)" }}>
        <span style={{ color: "#00d9ff", fontSize: 18, fontWeight: 600, letterSpacing: 2 }}>Lumen AI Platform 运营大屏</span>
        <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
          <RangeSelector />
          <Button size="small" icon={<LogoutOutlined />} onClick={logout}>
            退出
          </Button>
        </div>
      </header>
      <main>{children}</main>
    </div>
  );
}
