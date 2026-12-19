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
// 退出码:0 = 全部通过,1 = 有失败项

const { chromium } = require('playwright');

const CHROMIUM_PATH =
  'C:/Users/wma19/AppData/Local/ms-playwright/chromium_headless_shell-1223/chrome-headless-shell-win64/chrome-headless-shell.exe';

const FRONTEND = 'http://localhost:11334';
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
    await loc.click();

    // dev 模式首次编译某路由要 20~40s,轮询 URL 而不是固定 sleep
    for (let i = 0; i < 40; i++) {
      await page.waitForTimeout(1500);
      if (page.url().includes(expect)) break;
    }
    const got = page.url().replace(FRONTEND, '');
    const good = got === expect;
    console.log(`  ${good ? '✔' : '✘'} 「${group} > ${item}」→ ${got} (期望 ${expect})`);
    good ? ok++ : fail++;
  }

  console.log(`\n  通过 ${ok} / 失败 ${fail}`);
  await browser.close();
  if (fail > 0) process.exit(1);
}

main().catch((e) => {
  console.error('FAIL', e.message);
  process.exit(1);
});
