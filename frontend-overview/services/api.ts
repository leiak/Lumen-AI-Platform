import axios from "axios";

const api = axios.create({
  baseURL: "/api/v1",
  timeout: 8000,
});

// ⚠️ 2026-12-22:``/screen/*`` 端点不再匿名可访问(后端加了
// ``require_admin``),大屏必须有 token 才能拿到数据。这里:
//
// - 请求拦截器:把 localStorage 里的 access_token 挂到 Authorization 头;
// - 响应拦截器:收到 401 就清 token 并跳登录页 —— token 过期时
//   大屏不能一直转圈,也不能把错误静默吞成「没数据」。
//
// 401 的判定要排除登录接口本身 —— 否则登录失败(密码错)会被当成
// 「token 过期」跳一次登录页,反而把错误信息冲掉。
api.interceptors.request.use((config) => {
  const token = typeof window !== "undefined" ? localStorage.getItem("access_token") : null;
  if (token) {
    config.headers = config.headers ?? {};
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

api.interceptors.response.use(
  (response) => response,
  (error) => {
    const status = error?.response?.status;
    const url = String(error?.config?.url ?? "");
    if (status === 401 && !url.includes("/auth/login") && typeof window !== "undefined") {
      localStorage.removeItem("access_token");
      if (!window.location.pathname.startsWith("/login")) {
        window.location.assign("/login");
      }
    }
    return Promise.reject(error);
  },
);

export default api;
