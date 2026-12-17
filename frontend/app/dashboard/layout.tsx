"use client";

import { useState, useEffect } from "react";
import { App, ConfigProvider, Button } from "antd";
import { useRouter, usePathname } from "next/navigation";
import {
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  UserOutlined,
  LogoutOutlined,
  BookOutlined,
  RobotOutlined,
  MessageOutlined,
  ShareAltOutlined,
  CloudServerOutlined,
  SettingOutlined,
  TeamOutlined,
  AppstoreOutlined,
  SafetyOutlined,
  ClockCircleOutlined,
  FileTextOutlined,
  ApiOutlined,
  PictureOutlined,
  SendOutlined,
  DatabaseOutlined,
  DashboardOutlined,
  HistoryOutlined,
} from "@ant-design/icons";
import { ProLayout } from "@ant-design/pro-components";
import zhCN from "antd/locale/zh_CN";
import { BellBadge } from "@/components/notifications/BellBadge";
import { NotificationDrawer } from "@/components/notifications/NotificationDrawer";
import { useNotificationsStore } from "@/store/notifications";

const menuItems = [
  {
    path: "/dashboard",
    name: "首页",
    icon: <UserOutlined />,
  },
  {
    path: "/dashboard/knowledge",
    name: "知识库",
    icon: <BookOutlined />,
  },
  {
    path: "/dashboard/agent",
    name: "AI Agent",
    icon: <RobotOutlined />,
  },
  // M33 客户管理(CRM) — placed between AI Agent and 多代理团队(销售运营聚集)。
  // parent 指向客户列表页,字段管理作为子菜单 —— 之前把"字段管理"平铺成
  // 独立顶级项,看不出它属于客户管理;收进折叠组后归属一目了然。
  // children 不含 parent path,避免 ProLayout "Duplicated key" 警告(同 eval 组模式)。
  {
    path: "/dashboard/customer",
    name: "客户管理",
    icon: <UserOutlined />,
    children: [
      { path: "/dashboard/customer/settings", name: "字段管理" },
    ],
  },
  {
    path: "/dashboard/agent/team",
    name: "多代理团队",
    icon: <TeamOutlined />,
  },
  {
    path: "/dashboard/chat",
    name: "Chat",
    icon: <MessageOutlined />,
  },
  // M32 公众号助手 — placed between Chat and Image Generation (运营工具聚集).
  {
    path: "/dashboard/wx-publisher",
    name: "公众号助手",
    icon: <SendOutlined />,
    children: [
      { path: "/dashboard/wx-publisher/drafts", name: "草稿管理" },
      { path: "/dashboard/wx-publisher/templates", name: "排版模板" },
      { path: "/dashboard/wx-publisher/materials", name: "素材库" },
      { path: "/dashboard/wx-publisher/accounts", name: "公众号账号" },
    ],
  },
  // M1 内容工作台收敛: 图片/视频/音频/字幕都是"内容资产", 收进一个折叠组,
  // 不再各占一级菜单。旧 URL 全部保留(不加 301), 只是入口位置变了。
  // parent path 指向"图片生成"页(点父菜单直接进图片), children 只列其余三项,
  // 不重复 parent path —— 同 eval 组模式, 避免 ProLayout "Duplicated key" 警告。
  {
    path: "/dashboard/image-generation",
    name: "内容资产",
    icon: <PictureOutlined />,
    children: [
      { path: "/dashboard/videos", name: "视频" },
      { path: "/dashboard/tts", name: "音频" },
      { path: "/dashboard/subtitles", name: "字幕" },
    ],
  },
  // M33 智能问数(Text2SQL) — placed between Image Generation and Memory
  // (数据 / 业务问数聚集,运营常用)。
  {
    path: "/dashboard/text2sql",
    name: "智能问数",
    icon: <DatabaseOutlined />,
  },
  // M37.1 + M37.3 — RAG 评测拆 parent + 2 children。
  // parent path = /dashboard/eval 即 M37.3 评测看板 (KPI + trend + run 列表) —
  // 借 layout.tsx:291-299 menuItemRender 强 router.push(item.path),点 parent
  // 直接去看板。子菜单展开后:
  //   - 评测数据集 → /dashboard/eval/datasets (M37.1 列表)
  //   - 评测运行   → /dashboard/eval/runs    (M37.3 新增列表)
  // 参照 wx-publisher (layout.tsx:60-69) parent + children 的现有形态。
  {
    path: "/dashboard/eval",
    name: "RAG 评测",
    icon: <DashboardOutlined />,
    children: [
      { path: "/dashboard/eval/datasets", name: "评测数据集" },
      { path: "/dashboard/eval/runs", name: "评测运行" },
    ],
  },
  // S4(2026-12-17 虚拟上下文方案 · 提案 D)—— 记忆管理拆 parent + 1 child。
  // parent path = /dashboard/memory 是**老的**对话记忆页(M15 全局上下文),
  // **不动**(老用户的书签 + 现有测试都指着它);新增的「记忆块」页挂在
  // 下面 —— 分层记忆(core / recall / archival)的查看 / 纠错入口。
  // children 不含 parent path,避免 ProLayout "Duplicated key" 警告(同 eval 组模式)。
  {
    path: "/dashboard/memory",
    name: "记忆管理",
    icon: <ClockCircleOutlined />,
    children: [
      { path: "/dashboard/memory/blocks", name: "记忆块" },
    ],
  },
  // M30b 2.0 (2026-09-07): 工作流拆 4 子页 + sidebar 4 menu items。
  // parent path = /dashboard/workflow 即 list 页(ProLayout child[0]
  // = parent path 是硬限制,见 layout.tsx:54 注释 — eval 子菜单同款模式)。
  // 模板中心 / 运行历史 / 版本快照 全部作为 child 整合进 parent,
  // 删除之前 2026-06-18 立的 sibling 模板中心(因为 ProLayout parent +
  // child 模式 + drawer 内容被拆出来后,子路由 4 个比 sibling 1 个体验更好)。
  {
    path: "/dashboard/workflow",
    name: "工作流",
    icon: <ShareAltOutlined />,
    children: [
      { path: "/dashboard/workflow", name: "工作流列表" },
      { path: "/dashboard/workflow/runs", name: "运行历史" },
      { path: "/dashboard/workflow/templates", name: "模板中心" },
      { path: "/dashboard/workflow/versions", name: "版本快照" },
    ],
  },
  {
    path: "/dashboard/mcp",
    name: "MCP",
    icon: <CloudServerOutlined />,
  },
  {
    path: "/dashboard/electron",
    name: "桌面端",
    icon: <AppstoreOutlined />,
  },
  {
    path: "/dashboard/skills/installed",
    name: "我的技能",
    icon: <AppstoreOutlined />,
  },
  {
    path: "/dashboard/skills/market",
    name: "技能市场",
    icon: <AppstoreOutlined />,
  },
  {
    path: "/dashboard/marketplace",
    name: "工作流市场",
    icon: <AppstoreOutlined />,
  },
  {
    path: "/dashboard/system",
    name: "系统设置",
    icon: <SettingOutlined />,
    children: [
      {
        path: "/dashboard/system/users",
        name: "用户管理",
        icon: <TeamOutlined />,
      },
      {
        path: "/dashboard/system/roles",
        name: "角色管理",
        icon: <SafetyOutlined />,
      },
      {
        path: "/dashboard/system/models",
        name: "模型配置",
        icon: <AppstoreOutlined />,
      },
      {
        path: "/dashboard/system/settings",
        name: "系统设置",
        icon: <SettingOutlined />,
      },
      {
        path: "/dashboard/external-apps",
        name: "外部应用授权",
        icon: <ApiOutlined />,
      },
    ],
  },
  {
    path: "/dashboard/logs",
    name: "日志审计",
    icon: <FileTextOutlined />,
  },
];

export default function DashboardLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  const [collapsed, setCollapsed] = useState(false);
  const [mounted, setMounted] = useState(false);
  const [currentUser, setCurrentUser] = useState<{ username: string; tenant_id: number } | null>(null);
  const router = useRouter();
  const pathname = usePathname();
  // 通知抽屉打开时,右上角 fixed 顶栏要降 z-index,否则 z=9999 盖在 AntD Drawer (z=1000) 之上
  const drawerOpen = useNotificationsStore((s) => s.drawerOpen);

  useEffect(() => {
    setMounted(true);
  }, []);

  // Fetch current user info from /auth/me
  useEffect(() => {
    const token = localStorage.getItem("access_token");
    if (!token) return;
    // NEXT_PUBLIC_API_URL 已经含 /api/v1 前缀, 这里不能再拼一次 ——
    // 拼了会变成 /api/v1/api/v1/auth/me 直接 404, 顶栏永远拿不到真实用户名。
    fetch(`${process.env.NEXT_PUBLIC_API_URL}/auth/me`, {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then((r) => r.json())
      .then((body) => {
        if (body.code === 200 && body.data) {
          setCurrentUser({ username: body.data.username, tenant_id: body.data.tenant_id });
        }
      })
      .catch(() => {});
  }, []);

  // Fire-and-forget: init() mutates the store; subscribers re-render.
  // The store's _inited guard makes this safe under React StrictMode
  // double-mount. Token rotation is handled by the auth 401 interceptor
  // (services/auth.ts) which triggers a full reload.
  useEffect(() => {
    const token = localStorage.getItem("access_token");
    if (token) useNotificationsStore.getState().init(token);
  }, []);

  const handleLogout = () => {
    if (window.confirm("确定要退出登录吗？")) {
      localStorage.removeItem("access_token");
      localStorage.removeItem("user");
      useNotificationsStore.getState().reset();
      router.push("/login");
    }
  };

  return (
    <ConfigProvider locale={zhCN}>
      <App>
        {/* 退出按钮 - 固定在右上角。drawer 打开时 zIndex 降到 900,让出给 AntD Drawer (z=1000) */}
        <div
          style={{
            position: "fixed",
            top: 16,
            right: 24,
            zIndex: drawerOpen ? 900 : 9999,
            display: "flex",
            alignItems: "center",
            gap: 12,
            transition: "z-index 0s",
          }}
        >
          <span style={{ color: "#000", fontSize: 14 }}>{currentUser?.username ?? "Admin"}</span>
          <Button
            type="text"
            icon={<LogoutOutlined />}
            onClick={handleLogout}
            style={{ color: "#000" }}
          >
            退出
          </Button>
          <BellBadge />
        </div>
        <NotificationDrawer />
        {mounted ? (
        <ProLayout
          title="Lumen AI Platform"
          layout="mix"
          contentWidth="Fluid"
          fixedHeader
          fixSiderbar
          collapsed={collapsed}
          onCollapse={setCollapsed}
          menuDataRender={() => menuItems}
          location={{ pathname }}
          menuItemRender={(item, dom) => (
            <div
              onClick={() => {
                router.push(item.path || "/dashboard");
              }}
            >
              {dom}
            </div>
          )}
          avatarProps={{
            title: currentUser?.username ?? "User",
            render: () => null,
          }}
        >
          {children}
        </ProLayout>
        ) : (
          <div style={{ minHeight: "100vh" }}>{children}</div>
        )}
      </App>
    </ConfigProvider>
  );
}
