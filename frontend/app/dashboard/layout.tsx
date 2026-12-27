"use client";

import { useState, useEffect } from "react";
import { App, ConfigProvider, Button } from "antd";
import { useRouter, usePathname } from "next/navigation";
import {
  MenuFoldOutlined,
  MenuUnfoldOutlined,
  UserOutlined,
  ContactsOutlined,
  LogoutOutlined,
  BookOutlined,
  RobotOutlined,
  MessageOutlined,
  ShareAltOutlined,
  CloudServerOutlined,
  SettingOutlined,
  TeamOutlined,
  AppstoreOutlined,
  ClockCircleOutlined,
  FileTextOutlined,
  ApiOutlined,
  PictureOutlined,
  SendOutlined,
  DatabaseOutlined,
  DashboardOutlined,
  HistoryOutlined,
  ExperimentOutlined,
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
  //
  // **每个折叠组的三条铁律**(2026-12-19 修,见下):
  //  1. parent 带 children 时,ProLayout 渲染成 SubMenu —— **点父标题只展开、
  //     不跳转**(实测 7 个组全部如此)。所以 parent 自己的页面必须作为
  //     children[0] 单列一份,否则该页面在整个侧边栏里没有任何入口。
  //     d50152d(2026-12-11)把平铺的「客户列表」收进折叠组时漏了这一步,
  //     客户列表页就此失联。
  //  2. parent 与 children[0] 的 path 相同 → ProLayout 用 `item.key || item.path`
  //     生成 rc-menu 的 key → 两项 key 撞车,antd 报
  //     "Duplicated key '/dashboard/customer' used in Menu by path"。
  //     给 parent 配一个专属 key(如 "customer-group")即可根治 —— ProLayout
  //     优先用 item.key,选中/展开逻辑仍按 path 匹配,不受影响。
  //  3. parent 图标不能跟其它顶级项重复 —— 侧边栏在 <992px 断点会自动折叠成
  //     纯图标态(layout="mix"),两个一模一样的图标并排,用户根本分不出。
  //     客户管理用 ContactsOutlined,跟首页的 UserOutlined 区分开。
  {
    path: "/dashboard/customer",
    key: "customer-group",
    name: "客户管理",
    icon: <ContactsOutlined />,
    children: [
      { path: "/dashboard/customer", name: "客户列表" },
      { path: "/dashboard/customer/settings", name: "字段管理" },
    ],
  },
  // M39 P2-5 —— 多代理团队拆 parent + children。
  // 折叠组三铁律(见上面「客户管理」组的注释):
  //   1. parent 带 children 时点父标题只展开不跳转 → 团队对话页必须
  //      作为 children[0] 单列一份,否则 /dashboard/agent/team 失联;
  //   2. parent 与 children[0] 同 path → 必须给 parent 专属 key,
  //      否则 rc-menu 报 "Duplicated key"。
  // 新增「运行记录」子页 —— 团队 run 的 SSE 执行流 / HiTL 审批 / 时间旅行
  // 这条新链路的前端入口,之前完全没有侧边栏入口。
  {
    path: "/dashboard/agent/team",
    key: "agent-team-group",
    name: "多代理团队",
    icon: <TeamOutlined />,
    children: [
      { path: "/dashboard/agent/team", name: "团队对话" },
      { path: "/dashboard/agent/team/runs", name: "运行记录" },
    ],
  },
  {
    path: "/dashboard/chat",
    name: "Chat",
    icon: <MessageOutlined />,
  },
  // M32 公众号助手 — placed between Chat and Image Generation (运营工具聚集).
  // M32 公众号助手 — placed between Chat and Image Generation (运营工具聚集).
  //
  // parent 配专属 key("wx-publisher-group")避免与 children 的 key 撞车
  // (antd "Duplicated key" 警告)。parent 自己的 URL /dashboard/wx-publisher
  // **不单列为菜单项** —— 它的 page.tsx 内部会 redirect 到
  // /dashboard/wx-publisher/drafts,列出来点进去只会跳到草稿管理,
  // 是个误导入口。
  {
    path: "/dashboard/wx-publisher",
    key: "wx-publisher-group",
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
  // 铁律见上面「客户管理」组的注释: parent 带 children 时点父标题不跳转,
  // 所以「图片生成」要作为 children[0] 单列一份;parent 配专属 key 避免
  // ProLayout "Duplicated key" 警告。
  {
    path: "/dashboard/image-generation",
    key: "content-assets-group",
    name: "内容资产",
    icon: <PictureOutlined />,
    children: [
      { path: "/dashboard/image-generation", name: "图片生成" },
      { path: "/dashboard/videos", name: "视频" },
      { path: "/dashboard/tts", name: "音频" },
      { path: "/dashboard/subtitles", name: "字幕" },
      // 文档生成(Word 导出)—— 之前有 page.tsx 但侧边栏完全没入口,
      // 上线后用户根本找不到(2026-12-27 逐菜单审计发现)。
      { path: "/dashboard/document", name: "文档生成" },
    ],
  },
  // M33 智能问数(Text2SQL) — placed between Image Generation and Memory
  // (数据 / 业务问数聚集,运营常用)。
  {
    path: "/dashboard/text2sql",
    name: "智能问数",
    icon: <DatabaseOutlined />,
  },
  // M37.1 + M37.3 — RAG 评测拆 parent + children。
  // parent path = /dashboard/eval 即 M37.3 评测看板 (KPI + trend + run 列表);
  // 铁律见上面「客户管理」组的注释 —— parent 带 children 时点父标题不跳转,
  // 所以评测看板要作为 children[0] 单列一份,parent 配专属 key。
  //   - 评测看板   → /dashboard/eval        (M37.3)
  //   - 评测数据集 → /dashboard/eval/datasets (M37.1 列表)
  //   - 评测运行   → /dashboard/eval/runs    (M37.3 新增列表)
  {
    path: "/dashboard/eval",
    key: "rag-eval-group",
    name: "RAG 评测",
    icon: <DashboardOutlined />,
    children: [
      { path: "/dashboard/eval", name: "评测看板" },
      { path: "/dashboard/eval/datasets", name: "评测数据集" },
      { path: "/dashboard/eval/runs", name: "评测运行" },
    ],
  },
  // S4(2026-12-17 虚拟上下文方案 · 提案 D)—— 记忆管理拆 parent + children。
  // parent path = /dashboard/memory 是**老的**对话记忆页(M15 全局上下文),
  // **不动**(老用户的书签 + 现有测试都指着它);新增的「记忆块」页挂在
  // 下面 —— 分层记忆(core / recall / archival)的查看 / 纠错入口。
  // 铁律见上面「客户管理」组的注释 —— 老的对话记忆页要作为 children[0] 单列
  // 一份(否则它失联),parent 配专属 key。
  {
    path: "/dashboard/memory",
    key: "memory-group",
    name: "记忆管理",
    icon: <ClockCircleOutlined />,
    children: [
      { path: "/dashboard/memory", name: "对话记忆" },
      { path: "/dashboard/memory/blocks", name: "记忆块" },
    ],
  },
  // M30b 2.0 (2026-09-07): 工作流拆 4 子页 + sidebar 4 menu items。
  // 铁律见上面「客户管理」组的注释 —— 「工作流列表」要作为 children[0] 单列
  // 一份(parent 带 children 时点父标题不跳转,不带就失联),parent 配专属 key
  // 避免 ProLayout "Duplicated key" 警告。
  // 模板中心 / 运行历史 / 版本快照 全部作为 child 整合进 parent,
  // 删除之前 2026-06-18 立的 sibling 模板中心(因为 ProLayout parent +
  // child 模式 + drawer 内容被拆出来后,子路由 4 个比 sibling 1 个体验更好)。
  {
    path: "/dashboard/workflow",
    key: "workflow-group",
    name: "工作流",
    icon: <ShareAltOutlined />,
    children: [
      { path: "/dashboard/workflow", name: "工作流列表" },
      { path: "/dashboard/workflow/runs", name: "运行历史" },
      { path: "/dashboard/workflow/templates", name: "模板中心" },
      { path: "/dashboard/workflow/versions", name: "版本快照" },
    ],
  },
  // 模型训练(NLP 标注 / 分类 / 问答 + 视觉分类 / 图像)—— 整块功能此前
  // 完全没有侧边栏入口,6 个 page.tsx 用户一个都点不到。
  // 铁律见「客户管理」组的注释:parent 与 children[0] 同 path → parent
  // 必须配专属 key,否则 rc-menu 报 Duplicated key。
  {
    path: "/dashboard/training/nlp",
    key: "training-group",
    name: "模型训练",
    icon: <ExperimentOutlined />,
    children: [
      { path: "/dashboard/training/nlp", name: "NLP 训练中心" },
      { path: "/dashboard/training/nlp/annotation", name: "标注" },
      { path: "/dashboard/training/nlp/classification", name: "文本分类" },
      { path: "/dashboard/training/nlp/qa", name: "问答对" },
      { path: "/dashboard/training/vision/classification", name: "视觉分类" },
      { path: "/dashboard/training/vision/image", name: "图像训练" },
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
        path: "/dashboard/system/models",
        name: "模型配置",
        icon: <AppstoreOutlined />,
      },
      {
        path: "/dashboard/system/settings",
        name: "系统设置",
        icon: <SettingOutlined />,
      },
      // 管理员技能库 —— 之前有 page.tsx 但这个组里没挂,用户点不到
      // (2026-12-27 逐菜单审计发现)。
      {
        path: "/dashboard/system/skills",
        name: "技能管理",
        icon: <AppstoreOutlined />,
      },
      // 内置 playbook(风格模板)—— 同上,之前无入口。
      {
        path: "/dashboard/system/playbooks",
        name: "风格模板",
        icon: <FileTextOutlined />,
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
          // 显式指定选中项 —— 只精确匹配当前 pathname。
          //
          // 不传的话 ProLayout 会用**前缀匹配**算 selectedKeys:"/dashboard"
          // 是所有子页面的前缀,于是「首页」在 /dashboard/customer、
          // /dashboard/system/users 等每一页都跟真正的当前项**同时高亮**
          // (实测 antd-menu-item-selected 出现两个)。上线前逐菜单审计
          // 时从 DOM 里发现的。
          selectedKeys={[pathname]}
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
