"use client";
import { useEffect, useState } from "react";
import { TOKEN_KEY } from "@/services/auth";

/**
 * 读 localStorage 里的 access_token。
 *
 * ⚠️ 2026-12-22 之前这个 hook 是个恒返回 ``{ ready: true, token: null }``
 * 的空壳 —— 因为当时 ``/screen/*`` 是匿名可访问的。现在后端给这组
 * 端点加了 ``require_admin``,大屏必须带 token,所以这里改成真读。
 *
 * ``ready`` 的语义:首次渲染时是 ``false``(SSR/首帧拿不到
 * localStorage),挂载后变成 ``true``。调用方要在 ``ready`` 之前
 * 渲染 loading,否则会闪一下「未登录」。
 */
export function useScreenToken(): { ready: boolean; token: string | null } {
  const [token, setToken] = useState<string | null>(null);
  const [ready, setReady] = useState(false);

  useEffect(() => {
    setToken(localStorage.getItem(TOKEN_KEY));
    setReady(true);
  }, []);

  return { ready, token };
}
