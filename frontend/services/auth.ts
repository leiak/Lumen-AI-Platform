import axios from "axios";
import type { LoginRequest, LoginResponse, ApiResponse } from "@/types/api";

const api = axios.create({
  baseURL: process.env.NEXT_PUBLIC_API_URL || "http://localhost:11335/api/v1",
  timeout: 120000,
});

// Add interceptor for auth token
api.interceptors.request.use((config) => {
  if (typeof window !== "undefined") {
    const token = localStorage.getItem("access_token");
    // 刻意不打 console.log:React 19 dev 模式会给每条 console 附加 owner stack,
    // Next dev overlay 再逐帧去拉 `__nextjs_original-stack-frame`(源文件在
    // Windows bind mount 上,每个 ~240ms)。一个页面十几个 API 请求 → 十几个
    // 日志 → 几十个堆栈请求,菜单切换直接多花好几秒。生产构建没有 owner stack,
    // 但这里也纯属噪音(每次请求打一行 token 存在性),一并去掉。
    if (token) {
      config.headers.Authorization = `Bearer ${token}`;
    }
  }
  return config;
});

// Response interceptor for 401 handling
api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401 && typeof window !== "undefined") {
      localStorage.removeItem("access_token");
      localStorage.removeItem("user");
      window.location.href = "/login";
    }
    return Promise.reject(error);
  }
);

// Auth API
export const authApi = {
  login: (data: LoginRequest) => {
    const params = new URLSearchParams();
    params.append('username', data.username);
    params.append('password', data.password);
    return api.post<ApiResponse<LoginResponse>>("/auth/login", params);
  },
  getMe: () => api.get("/auth/me"),
};

export default api;
