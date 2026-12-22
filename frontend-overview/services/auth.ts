import api from "./api";

/** localStorage 里放 token 的 key —— 与主前端(frontend/)保持一致。 */
export const TOKEN_KEY = "access_token";

export interface LoginResult {
  access_token: string;
  token_type: string;
}

/**
 * 登录并把 token 写进 localStorage。
 *
 * 后端 `/api/v1/auth/login` 走的是 ``OAuth2PasswordRequestForm`` ——
 * 请求体是 ``application/x-www-form-urlencoded``,不是 JSON。
 */
export async function login(username: string, password: string): Promise<LoginResult> {
  const body = new URLSearchParams();
  body.append("username", username);
  body.append("password", password);

  const res = await api.post("/auth/login", body, {
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
  });
  const payload = res.data?.data as LoginResult | undefined;
  if (!payload?.access_token) {
    throw new Error("登录失败:响应里没有 access_token");
  }
  localStorage.setItem(TOKEN_KEY, payload.access_token);
  return payload;
}

/** 退出登录 —— 清 token 并回登录页。 */
export function logout(): void {
  if (typeof window !== "undefined") {
    localStorage.removeItem(TOKEN_KEY);
    window.location.assign("/login");
  }
}
