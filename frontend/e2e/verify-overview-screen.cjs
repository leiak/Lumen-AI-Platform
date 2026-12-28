// frontend/e2e/verify-overview-screen.cjs
// 大屏子项目(frontend-overview,11337)端到端验收(2026-12-28)。
//
// 这是上线前测试报告 §6 里唯一「完全没验」的模块 —— 独立子项目,
// 之前既没进 docker-compose,也没跑过任何自动化。
//
// 覆盖:
//   1. /login 页面能打开、有登录表单;
//   2. 未登录访问大屏 → 后端 /screen/* 返 401 → 前端跳登录页(鉴权兜底生效);
//   3. 登录成功 → token 落 localStorage;
//   4. 大屏主页面:6 张 KPI 卡有真实数字、5 个面板渲染、图表 canvas 存在;
//   5. /overview 兼容路由能打开;
//   6. 时间范围切换(1h/24h/7d/30d)触发重新取数且不报错;
//   7. 全程无 console error、无 5xx。
//
// 用法:cd frontend && node e2e/verify-overview-screen.cjs
const { chromium } = require('playwright');
const path = require('path');
const fs = require('fs');

const CHROMIUM_PATH =
  'C:/Users/wma19/AppData/Local/ms-playwright/chromium_headless_shell-1228/chrome-headless-shell-win64/chrome-headless-shell.exe';

const SCREEN = process.argv[2] || 'http://127.0.0.1:11337';
const OUT_DIR = path.resolve(__dirname, '../../imgs/overview-screen');

const failures = [];
function check(cond, msg) {
  console.log(`  ${cond ? '✓' : '✗'} ${msg}`);
  if (!cond) failures.push(msg);
}

(async () => {
  fs.mkdirSync(OUT_DIR, { recursive: true });
  const browser = await chromium.launch({ executablePath: CHROMIUM_PATH, headless: true });
  const ctx = await browser.newContext({ viewport: { width: 1920, height: 1080 } });
  const page = await ctx.newPage();

  const consoleErrors = [];
  const server5xx = [];
  page.on('console', (m) => {
    if (m.type() === 'error') consoleErrors.push(m.text().substring(0, 200));
  });
  page.on('pageerror', (e) => consoleErrors.push('PAGEERROR: ' + String(e).substring(0, 200)));
  page.on('response', (r) => {
    if (r.status() >= 500) server5xx.push(`${r.status()} ${r.url()}`);
  });

  // --- 1. 登录页 ---
  await page.goto(`${SCREEN}/login`, { waitUntil: 'domcontentloaded', timeout: 120000 });
  await page.waitForTimeout(3000);
  const hasUserInput = (await page.locator('input[type="text"], input#username').count()) > 0;
  const hasPwdInput = (await page.locator('input[type="password"]').count()) > 0;
  check(hasUserInput, '登录页有用户名输入框');
  check(hasPwdInput, '登录页有密码输入框');
  await page.screenshot({ path: path.join(OUT_DIR, '01-login.png') });

  // --- 2. 未登录访问大屏 → 401 → 跳回登录页 ---
  //
  // ⚠️ 不能用固定 waitForTimeout 判定:Next dev **冷编译**一个页面可能
  // 要 20~60 秒(容器里首次编译 `/` 实测 56s),redirect 是编译完成 +
  // 客户端发起 /screen/* 请求拿到 401 之后才发生的。固定等 5s 会
  // 在冷编译场景下假红。
  await page.goto(`${SCREEN}/`, { waitUntil: 'domcontentloaded', timeout: 120000 });
  let redirectedToLogin = false;
  try {
    await page.waitForURL(/\/login/, { timeout: 60000 });
    redirectedToLogin = true;
  } catch {
    redirectedToLogin = page.url().includes('/login');
  }
  check(redirectedToLogin, `未登录访问大屏被挡回登录页(实际 URL: ${page.url()})`);
  await page.screenshot({ path: path.join(OUT_DIR, '02-anon-redirect.png') });

  // --- 3. 登录 ---
  await page.locator('input[type="text"], input#username').first().fill('admin');
  await page.locator('input[type="password"]').first().fill('admin123');
  const loginBtn = page.locator('button', { hasText: /登\s*录/ }).first();
  check((await loginBtn.count()) > 0, '登录页有登录按钮');
  await loginBtn.click();
  await page.waitForTimeout(6000);
  const token = await page.evaluate(() => localStorage.getItem('access_token'));
  check(!!token, '登录后 access_token 已写入 localStorage');
  check(!page.url().includes('/login'), `登录后跳离登录页(实际 URL: ${page.url()})`);

  // --- 4. 大屏主页面 ---
  await page.goto(`${SCREEN}/`, { waitUntil: 'domcontentloaded', timeout: 120000 });
  // 等面板真的渲染出来(Next dev 冷编译可能几十秒,固定 sleep 不可靠)
  await page
    .waitForFunction(() => document.querySelectorAll('.panel-title').length >= 6, null, {
      timeout: 60000,
    })
    .catch(() => {});
  await page.waitForTimeout(2000);

  const kpiLabels = ['租户数', '活跃租户', '用户数', 'Agent 数', '工作流', 'AI 调用 (24h)'];
  const bodyText = await page.textContent('body');
  for (const label of kpiLabels) {
    check(bodyText.includes(label), `KPI 卡片「${label}」存在`);
  }
  // KPI 数值:CountUp 渲染后是 <span> 里的数字。
  //
  // ⚠️ 不能把所有 .panel-title 都当 KPI —— 其它面板(知识库/工作流等)
  // 也用 .panel-title 当标题,它们的第二格不是数字。所以**只取标题
  // 命中 KPI 名单的**那些卡片。
  const kpiValues = await page.evaluate((labels) => {
    return Array.from(document.querySelectorAll('.panel-title'))
      .filter((t) => labels.includes(t.textContent?.trim() ?? ''))
      .map((t) => {
        const card = t.parentElement;
        const v = card?.querySelector('div:nth-child(2)')?.textContent?.trim() ?? '';
        return { label: t.textContent?.trim(), value: v };
      });
  }, kpiLabels);
  console.log('  KPI 实际值:', JSON.stringify(kpiValues));
  const numericKpis = kpiValues.filter((k) => /^\d[\d,]*$/.test(k.value));
  check(
    numericKpis.length === kpiLabels.length,
    `KPI 卡片都有真实数字(命中 ${numericKpis.length}/${kpiLabels.length})`
  );

  // 5 个面板
  const panelTitles = await page.evaluate(() =>
    Array.from(document.querySelectorAll('.panel-title')).map((t) => t.textContent?.trim())
  );
  console.log('  面板标题:', JSON.stringify(panelTitles));
  check(panelTitles.length >= 6, `面板渲染数量 ${panelTitles.length} ≥ 6`);

  // 图表 canvas(ant-design/charts 是 canvas 渲染)
  const canvasCount = await page.locator('canvas').count();
  check(canvasCount > 0, `图表 canvas 已渲染(数量 ${canvasCount})`);

  await page.screenshot({ path: path.join(OUT_DIR, '03-screen-root.png'), fullPage: true });

  // --- 5. /overview 兼容路由 ---
  await page.goto(`${SCREEN}/overview`, { waitUntil: 'domcontentloaded', timeout: 120000 });
  // 同样要等面板渲染(该路由在 Next dev 下要单独冷编译一次)
  await page
    .waitForFunction(() => document.querySelectorAll('.panel-title').length >= 6, null, {
      timeout: 60000,
    })
    .catch(() => {});
  await page.waitForTimeout(2000);
  const ovText = await page.textContent('body');
  check(ovText.includes('租户数'), '/overview 兼容路由渲染出同一套大屏');
  await page.screenshot({ path: path.join(OUT_DIR, '04-screen-overview.png'), fullPage: true });

  // --- 6. 时间范围切换 ---
  //
  // ⚠️ RangeSelector 用的是 antd `Segmented`,**不渲染 <button>**,
  // 渲染的是 `.ant-segmented-item`。而且页面上有**两个** Segmented
  // (第一个 = 时间范围 1h/24h/7d/30d,第二个 = 轮询间隔 5s/10s/30s/关),
  // 必须取第一个 group,否则会点到间隔那一组去。
  const rangeGroup = page.locator('.ant-segmented').first();
  const rangeItems = await rangeGroup.locator('.ant-segmented-item').allTextContents();
  console.log('  时间范围选项:', JSON.stringify(rangeItems));
  const targetIdx = rangeItems.findIndex((t) => t.trim() === '7d');
  if (targetIdx >= 0) {
    const before5xx = server5xx.length;
    await rangeGroup.locator('.ant-segmented-item').nth(targetIdx).click();
    await page.waitForTimeout(6000);
    check(server5xx.length === before5xx, '切到 7 天区间没有触发 5xx');
    const stillHasKpi = (await page.textContent('body')).includes('租户数');
    check(stillHasKpi, '切区间后 KPI 区仍在(没白屏)');
    // 切换后应该真的重新取数:选中项变了
    const selected = await page
      .locator('.ant-segmented-item-selected')
      .first()
      .textContent();
    check((selected || '').trim() === '7d', `切换后选中项是 7d(实际: ${selected})`);
    await page.screenshot({ path: path.join(OUT_DIR, '05-range-7d.png'), fullPage: true });
  } else {
    check(false, '找不到时间范围选项 7d(选项: ' + JSON.stringify(rangeItems) + ')');
  }

  // --- 7. 汇总 ---
  if (server5xx.length) {
    console.log('\n  5xx:');
    for (const s of server5xx.slice(0, 10)) console.log('    ', s);
  }
  if (consoleErrors.length) {
    console.log('\n  console error:');
    for (const c of consoleErrors.slice(0, 10)) console.log('    ', c);
  }
  check(server5xx.length === 0, `全程无 5xx(实际 ${server5xx.length} 条)`);

  // antd v5 在 React 19 下会打一条兼容警告(antd 官方已提供
  // @ant-design/v5-patch-for-react-19 补丁包)。它不是业务缺陷,
  // 但要在报告里如实记一条 —— 单独列出,不混进「真错误」里。
  const knownAntdWarn = /antd v5 support React is 16 ~ 18/i;
  const realErrors = consoleErrors.filter((e) => !knownAntdWarn.test(e));
  const antdWarns = consoleErrors.filter((e) => knownAntdWarn.test(e));
  if (antdWarns.length) {
    console.log(
      `  ⚠ 已知 antd v5 + React 19 兼容警告 ${antdWarns.length} 条(非业务缺陷,记入报告待办)`
    );
  }
  check(realErrors.length === 0, `无 console error(排除已知 antd 兼容警告,实际 ${realErrors.length} 条)`);

  console.log(`\n=== ${failures.length === 0 ? '全部通过' : `有 ${failures.length} 条失败`} ===`);
  for (const f of failures) console.log('  ✗ ' + f);
  await browser.close();
  process.exit(failures.length ? 1 : 0);
})();
