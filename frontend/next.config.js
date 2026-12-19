/** @type {import('next').NextConfig} */
// 2026-09-29 �?API_PROXY_TARGET 支持:docker �?dev �?容器�?127.0.0.1
// 不是 host 上的 backend(backend 跑在另一�?docker 容器),需要走
// host.docker.internal(host gateway)。host dev 不设 env 时仍是默�?
// 127.0.0.1:11335,行为不变�?
const API_PROXY = process.env.API_PROXY_TARGET || 'http://127.0.0.1:11335';

const nextConfig = {
  reactStrictMode: false,
  // 产物目录可被环境变量改写 —— 让 dev server 和 production build 能共用
  // 同一份源码/同一份 bind mount 而互不覆盖(dev 用 .next,prod build 用
  // .next-prod)。prod 构建很慢,单独目录才能两个模式同时跑着。
  distDir: process.env.NEXT_DIST_DIR || '.next',
  // standalone 输出 —— 只打进运行期真正用到的依赖,镜像比全量 node_modules
  // 小很多。构建镜像时用 NEXT_OUTPUT=standalone 打开,dev server 保持关闭
  // (undefined = Next 默认行为)。
  output: process.env.NEXT_OUTPUT === 'standalone' ? 'standalone' : undefined,
  // SWC-level tree-shake for these heavy libs �?much faster than
  // `transpilePackages: ['antd', ...]` which forces Babel re-compile on
  // every request and OOMs the dev process. (See CLAUDE.md dev workflow.)
  experimental: {
    optimizePackageImports: [
      'antd',
      '@ant-design/icons',
      '@ant-design/pro-components',
      '@xyflow/react',
      'dayjs',
      'lodash',
    ],
  },
  async rewrites() {
    return [
      {
        source: '/api/:path*',
        destination: `${API_PROXY}/api/:path*`,
      },
    ];
  },
};

module.exports = nextConfig;
