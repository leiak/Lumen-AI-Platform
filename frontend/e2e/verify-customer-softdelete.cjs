// frontend/e2e/verify-customer-softdelete.cjs
// 验证 CRM 软删闭环在浏览器里真的走通(2026-12-27 上线前审计新增)。
//
// 场景:
//   1. API 建一个客户 → API 软删它;
//   2. 浏览器打开「客户管理」→ 点工具栏「已删除」→ 应该能看到这一行
//      (之前这个入口压根不存在,用户没法找回误删的客户);
//   3. 点「恢复」→ toast 提示成功 → 切回客户列表 → 客户重新出现;
//   4. 顺带验:已删除视图下姓名不是链接(点了会 404)。
//
// 用法:cd frontend && node e2e/verify-customer-softdelete.cjs
const { chromium } = require('playwright');
const path = require('path');
const fs = require('fs');

const CHROMIUM_PATH =
  'C:/Users/wma19/AppData/Local/ms-playwright/chromium_headless_shell-1228/chrome-headless-shell-win64/chrome-headless-shell.exe';

const FRONTEND = 'http://127.0.0.1:11334';
const BACKEND = 'http://127.0.0.1:11335';
const OUT_DIR = path.resolve(__dirname, '../../imgs/menu-audit');
const TAG = `E2E-SOFTDEL-${Date.now().toString(16)}`;

const failures = [];
function check(cond, msg) {
  console.log(`  ${cond ? '✓' : '✗'} ${msg}`);
  if (!cond) failures.push(msg);
}

(async () => {
  fs.mkdirSync(OUT_DIR, { recursive: true });

  // --- 登录拿 token ---
  const loginRes = await fetch(`${BACKEND}/api/v1/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({ username: 'admin', password: 'admin123' }),
  });
  const token = (await loginRes.json()).data.access_token;
  const H = { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' };

  // --- 造一条已删除客户 ---
  const me = await (await fetch(`${BACKEND}/api/v1/auth/me`, { headers: H })).json();
  const ownerId = me.data.id;
  const created = await (
    await fetch(`${BACKEND}/api/v1/customers`, {
      method: 'POST',
      headers: H,
      body: JSON.stringify({ name: TAG, owner_user_id: ownerId }),
    })
  ).json();
  const cid = created.data.id;
  const del = await fetch(`${BACKEND}/api/v1/customers/${cid}`, { method: 'DELETE', headers: H });
  console.log(`\n造好并软删客户 id=${cid} (delete → ${del.status})`);

  const browser = await chromium.launch({ executablePath: CHROMIUM_PATH, headless: true });
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  await ctx.addInitScript((t) => {
    try { localStorage.setItem('access_token', t); } catch {}
  }, token);
  const page = await ctx.newPage();
  const consoleErrors = [];
  page.on('console', (m) => {
    if (m.type() === 'error') consoleErrors.push(m.text().substring(0, 200));
  });
  page.on('pageerror', (e) => consoleErrors.push('PAGEERROR: ' + String(e).substring(0, 200)));

  await page.goto(`${FRONTEND}/dashboard/customer`, { waitUntil: 'domcontentloaded', timeout: 120000 });
  await page.waitForTimeout(6000);

  // --- 1. 列表里不该出现软删客户 ---
  const listText = await page.textContent('body');
  check(!listText.includes(TAG), '客户列表里看不到软删的客户');

  // --- 2. 「已删除」入口存在 ---
  const deletedBtn = page.locator('button', { hasText: '已删除' }).first();
  check((await deletedBtn.count()) > 0, '工具栏有「已删除」按钮');
  await deletedBtn.click();

  // 显式等目标行出现 —— 固定 sleep 在 dev server 首次编译时会不够
  const rowText = page.locator('.ant-table-tbody tr', { hasText: TAG }).first();
  const appeared = await rowText
    .waitFor({ state: 'visible', timeout: 30000 })
    .then(() => true)
    .catch(() => false);
  check(appeared, '「已删除」视图里能看到刚删的客户');
  check(
    (await page.locator('.ant-table-tbody tr', { hasText: '已删除' }).count()) > 0,
    '行上有「已删除」标记'
  );

  // 姓名不应是链接(软删客户详情会 404)
  const rowLink = page.locator(`a:has-text("${TAG}")`).first();
  check((await rowLink.count()) === 0, '已删除视图里姓名不是链接');

  await page.screenshot({ path: path.join(OUT_DIR, 'customer-deleted-view.png') });

  // --- 4. 点恢复 ---
  // antd v5 的 Button 对两个汉字会自动插空格(渲染成「恢 复」),
  // 所以这里用正则而不是字符串匹配。
  const restoreBtn = page.locator('.ant-table-tbody button', { hasText: /恢\s*复/ }).first();
  check((await restoreBtn.count()) > 0, '操作列有「恢复」按钮');
  await restoreBtn.click();

  // --- 5. 切回列表,客户回来了 ---
  const backBtn = page.locator('button', { hasText: '返回客户列表' }).first();
  check((await backBtn.count()) > 0, '切回列表的按钮在');
  await backBtn.click();

  const restored = await page
    .locator('.ant-table-tbody tr', { hasText: TAG })
    .first()
    .waitFor({ state: 'visible', timeout: 30000 })
    .then(() => true)
    .catch(() => false);
  check(restored, '恢复后客户重新出现在列表里');

  await page.screenshot({ path: path.join(OUT_DIR, 'customer-restored.png') });

  if (consoleErrors.length) {
    console.log('\n  console error:');
    for (const c of consoleErrors.slice(0, 8)) console.log('    ', c);
  }

  // --- 收尾:把测试客户删掉 ---
  await fetch(`${BACKEND}/api/v1/customers/${cid}`, { method: 'DELETE', headers: H });

  console.log(`\n=== ${failures.length === 0 ? '全部通过' : '有失败'} ===`);
  for (const f of failures) console.log('  ✗ ' + f);
  await browser.close();
  process.exit(failures.length ? 1 : 0);
})();
