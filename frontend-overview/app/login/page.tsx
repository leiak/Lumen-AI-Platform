"use client";
import { useState } from "react";
import { useRouter } from "next/navigation";
import { Alert, Button, Card, Form, Input, Typography } from "antd";
import { UserOutlined, LockOutlined } from "@ant-design/icons";
import { login } from "@/services/auth";

// 运营大屏的登录门。
//
// ⚠️ 2026-12-22:后端 ``/screen/*`` 从「匿名可访问」收紧成
// ``require_admin``(``is_superuser``)—— 这组端点是**平台级**运营
// 视图(租户总数 / top_tenants / 全平台 LLM 调用汇总),匿名能看等于
// 跨租户泄漏。所以大屏必须先登录。
//
// 登录成功后 token 存 localStorage(``access_token``),后续所有
// ``/api/v1`` 请求由 ``services/api.ts`` 的请求拦截器带上
// Authorization 头;token 过期时响应拦截器会清 token 跳回本页。
export default function LoginPage() {
  const router = useRouter();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const onFinish = async (values: { username: string; password: string }) => {
    setLoading(true);
    setError(null);
    try {
      await login(values.username, values.password);
      router.replace("/");
    } catch (e) {
      const status = (e as { response?: { status?: number } })?.response?.status;
      setError(
        status === 401
          ? "用户名或密码错误 / Invalid username or password"
          : `登录失败:${e instanceof Error ? e.message : String(e)}`,
      );
    } finally {
      setLoading(false);
    }
  };

  return (
    <div
      style={{
        minHeight: "100vh",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        background: "radial-gradient(circle at 50% 30%, #10233f 0%, #0a0e1a 60%)",
      }}
    >
      <Card style={{ width: 360 }} styles={{ body: { padding: 24 } }}>
        <Typography.Title level={4} style={{ color: "#00d9ff", textAlign: "center" }}>
          Lumen AI Platform 运营大屏
        </Typography.Title>
        <Typography.Paragraph type="secondary" style={{ textAlign: "center" }}>
          请使用平台管理员账号登录
        </Typography.Paragraph>

        {error && (
          <Alert type="error" message={error} showIcon style={{ marginBottom: 16 }} />
        )}

        <Form layout="vertical" onFinish={onFinish} autoComplete="off">
          <Form.Item
            name="username"
            label="用户名"
            rules={[{ required: true, message: "请输入用户名" }]}
          >
            <Input prefix={<UserOutlined />} placeholder="admin" autoComplete="username" />
          </Form.Item>
          <Form.Item
            name="password"
            label="密码"
            rules={[{ required: true, message: "请输入密码" }]}
          >
            <Input.Password
              prefix={<LockOutlined />}
              placeholder="••••••"
              autoComplete="current-password"
            />
          </Form.Item>
          <Button type="primary" htmlType="submit" loading={loading} block>
            登录
          </Button>
        </Form>
      </Card>
    </div>
  );
}
