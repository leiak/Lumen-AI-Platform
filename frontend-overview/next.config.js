/** @type {import('next').NextConfig} */

// API_PROXY_TARGET 支持(2026-12-28 大屏纳入 docker 编排时加):
// 容器内的 127.0.0.1 指向容器自己,不是 host 上的 backend(11335),
// 所以在 compose 里要显式传 http://host.docker.internal:11335。
// host 上直接 `npm run dev` 时不设该 env,仍然是默认 127.0.0.1:11335,
// 行为不变。
const API_PROXY = process.env.API_PROXY_TARGET || 'http://127.0.0.1:11335';

const nextConfig = {
  reactStrictMode: true,
  // 产物目录可被环境变量改写 —— 让 dev server 和 production build 能共用
  // 同一份源码/同一份 bind mount 而互不覆盖(与主前端 frontend/ 同套路)。
  distDir: process.env.NEXT_DIST_DIR || '.next',
  async rewrites() {
    return [{
      source: "/api/v1/:path*",
      destination: `${API_PROXY}/api/v1/:path*`,
    }];
  },
};

module.exports = nextConfig;
