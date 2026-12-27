// app/dashboard/system/page.tsx
// 「系统设置」折叠组的 parent URL —— 重定向到用户管理。
//
// 为什么需要这个文件:侧边栏里「系统设置」是带 children 的折叠组,
// ProLayout 渲染成 SubMenu,点父标题只展开、不跳转(见 layout.tsx 里的
// 「折叠组三铁律」)。但 /dashboard/system 这个 URL 本身没有对应页面 ——
// 手动输入 / 直接访问会拿到 Next.js 的 404 白页。
//
// 上线前逐菜单审计把它判成了 FAIL(「系统设置(parent)」HTTP 404)。
// 这里补一个重定向,让这个 URL 至少落到一个真实页面。
import { redirect } from "next/navigation";

export default function SystemSettingsRedirect() {
  redirect("/dashboard/system/users");
}
