// frontend/e2e/verify-menu-links.cjs
// Sidebar navigation regression check for collapsible menu groups.
//
// 背景(2026-12-19):ProLayout 里带 children 的菜单项会渲染成 SubMenu ——
// **点父标题只展开、不跳转**。所以每个折叠组的"父页"必须作为 children[0]
// 单列一份,否则该页面在整个侧边栏里没有任何入口(d50152d 就是这么把
// /dashboard/customer 客户列表页的入口弄丢的)。
//
// 本脚本逐个验证:展开折叠组 → 点子项 → URL 落到期望路由。
// dev 模式首次编译某路由要 20~40s,所以点击后轮询 URL 而不是固定 sleep。
//
// 用法:node frontend/e2e/verify-menu-links.cjs
//       FRONTEND_URL=http://localhost:11336 node frontend/e2e/verify-menu-links.cjs
// 退出码:0 = 全部通过,1 = 有失败项

const { chromium } = require('playwright');

const CHROMIUM_PATH =
  'C:/Users/wma19/AppData/Local/ms-playwright/chromium_headless_shell-1223/chrome-headless-shell-win64/chrome-headless-shell.exe';

const FRONTEND = process.env.FRONTEND_URL || 'http://localhost:11334';
const BACKEND = 'http://127.0.0.1:11335';

// 折叠组名 | 子项名 | 期望路由
const TARGETS = [
  ['客户管理', '客户列表', '/dashboard/customer'],
  ['客户管理', '字段管理', '/dashboard/customer/settings'],
  ['内容资产', '图片生成', '/dashboard/image-generation'],
  ['RAG 评测', '评测看板', '/dashboard/eval'],
  ['记忆管理', '对话记忆', '/dashboard/memory'],
  ['记忆管理', '记忆块', '/dashboard/memory/blocks'],
  ['工作流', '工作流列表', '/dashboard/workflow'],
];

async function main() {
  const loginBody = new URLSearchParams({ username: 'admin', password: 'admin123' });
  const res = await fetch(`${BACKEND}/api/v1/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: loginBody,
  });
  const token = (await res.json()).data?.access_token;
  if (!token) throw new Error('登录失败,拿不到 access_token');

  const browser = await chromium.launch({ executablePath: CHROMIUM_PATH });
  const ctx = await browser.newContext({ viewport: { width: 1600, height: 1000 } });
  await ctx.addInitScript((t) => {
    localStorage.setItem('access_token', t);
  }, token);
  const page = await ctx.newPage();

  let ok = 0;
  let fail = 0;
  const timings = [];
  for (const [group, item, expect] of TARGETS) {
    await page.goto(`${FRONTEND}/dashboard`, { waitUntil: 'domcontentloaded' });
    await page.waitForTimeout(4000);

    // 展开折叠组
    await page
      .locator('.ant-menu-root .ant-menu-submenu-title', { hasText: new RegExp(`^${group}$`) })
      .first()
      .click();
    await page.waitForTimeout(900);

    const loc = page
      .locator('.ant-menu-root .ant-menu-item', { hasText: new RegExp(`^${item}$`) })
      .first();
    if (!(await loc.count())) {
      console.log(`  ✘ 「${group} > ${item}」菜单里没有`);
      fail++;
      continue;
    }
    // 从点击到 URL 落地 = 用户感知的「菜单切换」耗时
    const t0 = Date.now();
    await loc.click();

    // 轮询 URL 而不是固定 sleep。间隔取 50ms —— 间隔太粗会把测量值撑大
    // (1.5s 的轮询会把 200ms 的真实导航测成 1.5s)。上限 60s 够 dev 模式
    // 首次懒编译(20~40s)。
    for (let i = 0; i < 1200; i++) {
      await page.waitForTimeout(50);
      if (page.url().includes(expect)) break;
    }
    const ms = Date.now() - t0;
    const got = page.url().replace(FRONTEND, '');
    const good = got === expect;
    timings.push(ms);
    console.log(
      `  ${good ? '✔' : '✘'} 「${group} > ${item}」→ ${got} (期望 ${expect}) ${(ms / 1000).toFixed(2)}s`
    );
    good ? ok++ : fail++;
  }

  console.log(`\n  通过 ${ok} / 失败 ${fail}`);
  if (timings.length) {
    const sorted = [...timings].sort((a, b) => a - b);
    const mid = sorted[Math.floor(sorted.length / 2)];
    console.log(
      `  菜单切换耗时: 最短 ${(sorted[0] / 1000).toFixed(2)}s / 中位 ${(mid / 1000).toFixed(2)}s / 最长 ${(sorted[sorted.length - 1] / 1000).toFixed(2)}s`
    );
  }
  await browser.close();
  if (fail > 0) process.exit(1);
}

main().catch((e) => {
  console.error('FAIL', e.message);
  process.exit(1);
});
