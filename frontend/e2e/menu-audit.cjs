// frontend/e2e/menu-audit.cjs
// 上线前「逐菜单功能审计」——比 all-pages-screenshot.cjs 严格得多。
//
// 与 all-pages-screenshot.cjs 的区别(为什么单独一个脚本):
//  1. **按渲染出来的菜单驱动**,不是手抄路径 → 手抄清单会漏、会过期;
//  2. **每页独立归因** 5xx / console error / pageerror / 4xx API 响应 ——
//     老脚本把错误塞进全局数组,报告里看不出是哪个页面炸的;
//  3. 额外覆盖**没有菜单入口的页面**(有 page.tsx 但侧边栏点不到);
//  4. 覆盖**详情页**(从真实 API 取 id,不是假 id)。
//
// 判定分级:
//   PASS  —— HTTP 2xx/3xx + 关键 DOM 在位 + 本页无 5xx
//   FAIL  —— HTTP>=400 / 本页有 5xx / React 抛未捕获异常
//   WARN  —— 本页有 401/403(说明该功能需要更高权限,或前端漏带凭据)
//   SKIP  —— 拿不到真实 id 的详情页(数据为空,不是缺陷)
//
// 用法:
//   cd frontend && node e2e/menu-audit.cjs
//   node e2e/menu-audit.cjs --base http://127.0.0.1:11334 --keep-shots

const { chromium } = require('playwright');
const path = require('path');
const fs = require('fs');

const CHROMIUM_PATH =
  'C:/Users/wma19/AppData/Local/ms-playwright/chromium_headless_shell-1228/chrome-headless-shell-win64/chrome-headless-shell.exe';

const ARGS = process.argv.slice(2);
const argVal = (name, dflt) => {
  const i = ARGS.indexOf(name);
  return i >= 0 && ARGS[i + 1] ? ARGS[i + 1] : dflt;
};

const FRONTEND = argVal('--base', 'http://127.0.0.1:11334');
const BACKEND = argVal('--api', 'http://127.0.0.1:11335');
const OUT_DIR = path.resolve(__dirname, '../../imgs/menu-audit');
const REPORT = path.join(OUT_DIR, 'report.json');
const REPORT_TXT = path.join(OUT_DIR, 'report.txt');

// ---------------------------------------------------------------------------
// 菜单清单 —— 来自 frontend/app/dashboard/layout.tsx 的 menuItems 常量。
// 同时在运行时用 DOM 反查侧边栏实际渲染出来的 href,两者交叉核对,
// 任何一边多出来的都会在报告里标出来。
// ---------------------------------------------------------------------------
const MENU = [
  { group: '一级', name: '首页', path: '/dashboard' },
  { group: '一级', name: '知识库', path: '/dashboard/knowledge' },
  { group: '一级', name: 'AI Agent', path: '/dashboard/agent' },
  { group: '客户管理', name: '客户列表', path: '/dashboard/customer' },
  { group: '客户管理', name: '字段管理', path: '/dashboard/customer/settings' },
  { group: '一级', name: '多代理团队', path: '/dashboard/agent/team' },
  { group: '一级', name: 'Chat', path: '/dashboard/chat' },
  { group: '公众号助手', name: '草稿管理', path: '/dashboard/wx-publisher/drafts' },
  { group: '公众号助手', name: '排版模板', path: '/dashboard/wx-publisher/templates' },
  { group: '公众号助手', name: '素材库', path: '/dashboard/wx-publisher/materials' },
  { group: '公众号助手', name: '公众号账号', path: '/dashboard/wx-publisher/accounts' },
  { group: '内容资产', name: '图片生成', path: '/dashboard/image-generation' },
  { group: '内容资产', name: '视频', path: '/dashboard/videos' },
  { group: '内容资产', name: '音频', path: '/dashboard/tts' },
  { group: '内容资产', name: '字幕', path: '/dashboard/subtitles' },
  { group: '一级', name: '智能问数', path: '/dashboard/text2sql' },
  { group: 'RAG 评测', name: '评测看板', path: '/dashboard/eval' },
  { group: 'RAG 评测', name: '评测数据集', path: '/dashboard/eval/datasets' },
  { group: 'RAG 评测', name: '评测运行', path: '/dashboard/eval/runs' },
  { group: '记忆管理', name: '对话记忆', path: '/dashboard/memory' },
  { group: '记忆管理', name: '记忆块', path: '/dashboard/memory/blocks' },
  { group: '工作流', name: '工作流列表', path: '/dashboard/workflow' },
  { group: '工作流', name: '运行历史', path: '/dashboard/workflow/runs' },
  { group: '工作流', name: '模板中心', path: '/dashboard/workflow/templates' },
  { group: '工作流', name: '版本快照', path: '/dashboard/workflow/versions' },
  { group: '一级', name: 'MCP', path: '/dashboard/mcp' },
  { group: '一级', name: '桌面端', path: '/dashboard/electron' },
  { group: '一级', name: '我的技能', path: '/dashboard/skills/installed' },
  { group: '一级', name: '技能市场', path: '/dashboard/skills/market' },
  { group: '一级', name: '工作流市场', path: '/dashboard/marketplace' },
  { group: '系统设置', name: '用户管理', path: '/dashboard/system/users' },
  { group: '系统设置', name: '模型配置', path: '/dashboard/system/models' },
  { group: '系统设置', name: '系统设置', path: '/dashboard/system/settings' },
  { group: '系统设置', name: '外部应用授权', path: '/dashboard/external-apps' },
  { group: '一级', name: '日志审计', path: '/dashboard/logs' },
  // ↓↓↓ 2026-12-28 补:这 10 个页面上一轮补侧边栏入口时(b8fed76)已经
  // 进 layout.tsx 了,当时只把审计脚本的清单也加了一份 —— 但加进了
  // ORPHAN_PAGES(「没有侧边栏入口」)而不是 MENU,导致交叉核对一直报
  // 「侧边栏有但清单没有」。现在归位到 MENU,交叉核对才有意义。
  { group: '多代理团队', name: '运行记录', path: '/dashboard/agent/team/runs' },
  { group: '内容资产', name: '文档生成', path: '/dashboard/document' },
  { group: '模型训练', name: 'NLP 训练中心', path: '/dashboard/training/nlp' },
  { group: '模型训练', name: '标注', path: '/dashboard/training/nlp/annotation' },
  { group: '模型训练', name: '文本分类', path: '/dashboard/training/nlp/classification' },
  { group: '模型训练', name: '问答对', path: '/dashboard/training/nlp/qa' },
  { group: '模型训练', name: '视觉分类', path: '/dashboard/training/vision/classification' },
  { group: '模型训练', name: '图像训练', path: '/dashboard/training/vision/image' },
  { group: '系统设置', name: '技能管理', path: '/dashboard/system/skills' },
  { group: '系统设置', name: '风格模板', path: '/dashboard/system/playbooks' },
];

// 有 page.tsx 但**侧边栏没有入口**的页面 —— 用户点不到 = 功能不可达
//
// ⚠️ 这份清单必须与 layout.tsx 的 menuItems 保持一致:凡是已经有侧边栏
// 入口的页面都要挪到 MENU 去,否则交叉核对会一直喊「侧边栏有但清单
// 没有」,真出事的时候这条告警就没人看了。
const ORPHAN_PAGES = [
  // 旧版技能页,已被 /dashboard/skills/installed 与 /market 取代,
  // page.tsx 还在但侧边栏没入口(有意保留,方便老链接直达)。
  { name: '技能(旧)', path: '/dashboard/skills' },
];

// 折叠组 parent path(点父标题只展开不跳转,但直接敲 URL 应该也能到)
const GROUP_PARENTS = [
  { name: '公众号助手(parent)', path: '/dashboard/wx-publisher' },
  { name: '系统设置(parent)', path: '/dashboard/system' },
];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function apiGet(pathname, token) {
  const r = await fetch(`${BACKEND}${pathname}`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!r.ok) return null;
  const j = await r.json().catch(() => null);
  return j;
}

/** 从 API 捞一个真实 id,拿不到返回 null(数据为空,不是缺陷)。 */
async function pickId(token, listPath, itemKey = 'id') {
  const j = await apiGet(listPath, token);
  if (!j) return null;
  const items = j.data?.items || j.data || (Array.isArray(j) ? j : null);
  if (!Array.isArray(items) || items.length === 0) return null;
  const first = items[0];
  return first?.[itemKey] ?? null;
}

/** 组装详情页清单 —— 动态段用真实 id 替换。 */
async function buildDetailPages(token) {
  const out = [];

  const customerId = await pickId(token, '/api/v1/customers');
  out.push({
    name: '客户详情',
    path: customerId ? `/dashboard/customer/${customerId}` : '/dashboard/customer/999999999',
    dynamic: !!customerId,
  });

  const datasetId = await pickId(token, '/api/v1/eval/datasets');
  out.push({
    name: '评测集详情',
    path: datasetId ? `/dashboard/eval/datasets/${datasetId}` : '/dashboard/eval/datasets/999999999',
    dynamic: !!datasetId,
  });

  const runId = await pickId(token, '/api/v1/eval/runs');
  out.push({
    name: '评测运行详情',
    path: runId ? `/dashboard/eval/runs/${runId}` : '/dashboard/eval/runs/999999999',
    dynamic: !!runId,
  });

  // 工作流运行详情:先拿一个 workflow,再拿它的 runs
  let wfRunId = null;
  const wfId = await pickId(token, '/api/v1/workflows');
  if (wfId) {
    const runs = await apiGet(`/api/v1/workflows/${wfId}/runs`, token);
    const items = runs?.data?.items || runs?.data;
    if (Array.isArray(items) && items.length) wfRunId = items[0].id;
  }
  out.push({
    name: '工作流运行详情',
    path: wfRunId ? `/dashboard/workflow/runs/${wfRunId}` : '/dashboard/workflow/runs/999999999',
    dynamic: !!wfRunId,
  });

  let versionId = null;
  if (wfId) {
    const vs = await apiGet(`/api/v1/workflows/${wfId}/versions`, token);
    const items = vs?.data?.items || vs?.data;
    if (Array.isArray(items) && items.length) versionId = items[0].id;
  }
  out.push({
    name: '工作流版本详情',
    path: versionId ? `/dashboard/workflow/versions/${versionId}` : '/dashboard/workflow/versions/999999999',
    dynamic: !!versionId,
  });

  const extId = await pickId(token, '/api/v1/external-apps');
  out.push({
    name: '外部应用详情',
    path: extId ? `/dashboard/external-apps/${extId}` : '/dashboard/external-apps/999999999',
    dynamic: !!extId,
  });
  out.push({ name: '外部应用新建', path: '/dashboard/external-apps/new' });

  const draftId = await pickId(token, '/api/v1/wx-publisher/drafts');
  out.push({
    name: '公众号草稿详情',
    path: draftId ? `/dashboard/wx-publisher/drafts/${draftId}` : '/dashboard/wx-publisher/drafts/999999999',
    dynamic: !!draftId,
  });

  // 工作流设计器 —— 需要 workflowId query
  out.push({
    name: '工作流设计器',
    path: wfId ? `/dashboard/workflow/designer?workflowId=${wfId}` : '/dashboard/workflow/designer',
    dynamic: !!wfId,
  });

  return out;
}

async function main() {
  console.log('=== 逐菜单功能审计 ===');
  console.log(`frontend: ${FRONTEND}`);
  console.log(`api     : ${BACKEND}`);
  console.log(`output  : ${OUT_DIR}`);
  fs.mkdirSync(OUT_DIR, { recursive: true });

  // ---- 1. 登录 ----
  console.log('\n[1/4] login...');
  const loginRes = await fetch(`${BACKEND}/api/v1/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams({ username: 'admin', password: 'admin123' }),
  });
  if (!loginRes.ok) throw new Error(`login failed: ${loginRes.status} ${await loginRes.text()}`);
  const token = (await loginRes.json()).data?.access_token;
  if (!token) throw new Error('no access_token');
  console.log('  ✓ token acquired');

  // ---- 2. 组装页面清单 ----
  console.log('\n[2/4] building page list...');
  const detailPages = await buildDetailPages(token);
  const pages = [
    ...MENU.map((m) => ({ ...m, kind: 'menu' })),
    ...GROUP_PARENTS.map((m) => ({ ...m, kind: 'group-parent' })),
    ...ORPHAN_PAGES.map((m) => ({ ...m, kind: 'orphan' })),
    ...detailPages.map((m) => ({ ...m, kind: 'detail' })),
  ];
  console.log(`  ${pages.length} pages (${MENU.length} menu + ${GROUP_PARENTS.length} group + ${ORPHAN_PAGES.length} orphan + ${detailPages.length} detail)`);

  // ---- 3. 启动浏览器 ----
  const browser = await chromium.launch({ executablePath: CHROMIUM_PATH, headless: true });

  // ---- 4. 逐页审计 ----
  const results = [];
  let menuDomHrefs = null;

  console.log('\n[3/4] auditing pages...\n');
  for (let i = 0; i < pages.length; i++) {
    const p = pages[i];
    const url = `${FRONTEND}${p.path}`;
    // 截图文件名要 sanitize —— 带 ? / & 的路径在 Windows 上是非法文件名,
    // 直接拼会 ENOENT 崩掉整个审计(2026-12-27 踩过:
    // "57-_dashboard_workflow_designer?workflowId=2691.png")。
    const safePath = p.path.replace(/\//g, '_').replace(/[?&=<>:"|*]/g, '_');
    const shot = path.join(OUT_DIR, `${String(i + 1).padStart(2, '0')}-${safePath}.png`);
    const label = `[${String(i + 1).padStart(2, '0')}/${pages.length}] ${p.name}`;
    process.stdout.write(`  ${label.padEnd(46)} `);

    const errors = [];
    const pageErrors = [];
    const server5xx = [];
    const client4xx = [];

    let ctx;
    try {
      ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
      await ctx.addInitScript((t) => {
        try { localStorage.setItem('access_token', t); } catch {}
      }, token);
      const page = await ctx.newPage();

      page.on('response', (r) => {
        const u = r.url();
        if (!u.includes('/api/')) return;
        if (r.status() >= 500) server5xx.push(`${r.status()} ${u.replace(FRONTEND, '').replace(BACKEND, '')}`);
        else if (r.status() === 401 || r.status() === 403) client4xx.push(`${r.status()} ${u.replace(FRONTEND, '').replace(BACKEND, '')}`);
      });
      page.on('console', (m) => {
        if (m.type() === 'error') errors.push(m.text().substring(0, 300));
      });
      page.on('pageerror', (e) => {
        pageErrors.push(String(e).substring(0, 300));
      });

      // Next dev 首次编译某个路由可能很慢(冷启动 + 磁盘 IO 忙时能到 60s+),
      // 用 domcontentloaded 而不是 load —— 后者要等所有子资源,Next 的 HMR
      // websocket 常常把 'load' 拖到超时。
      //
      // 整个「导航 + 等内容区渲染」最多跑两轮:Next dev server 偶发把静态
      // 资源请求打成 net::ERR_EMPTY_RESPONSE(2026-12-27 三轮审计里各有一页
      // 中招:/dashboard/customer、/dashboard/system/users、/dashboard/mcp ——
      // 单独复验全部正常渲染)。不重试就会把**环境抖动**当成页面缺陷报
      // FAIL,污染真实缺陷清单;重试后仍然失败才算真缺陷。
      let status = 0;
      let hasLayout = false;
      for (let attempt = 0; attempt < 2 && !hasLayout; attempt++) {
        try {
          const resp = await page.goto(url, {
            waitUntil: 'domcontentloaded',
            timeout: 60000,
          });
          status = resp ? resp.status() : 0;
          await sleep(2500);
          await page.waitForLoadState('networkidle', { timeout: 15000 }).catch(() => {});
          // 关键 DOM:ProLayout 内容区必须渲染出来
          await page.waitForSelector('.ant-pro-layout-content', { timeout: 30000 });
          hasLayout = true;
        } catch {
          hasLayout = false;
          if (attempt === 0) {
            console.log('→ retry once (dev server 偶发 ERR_EMPTY_RESPONSE)...');
            server5xx.length = 0;
            client4xx.length = 0;
            errors.length = 0;
            pageErrors.length = 0;
          }
        }
      }
      // 页面不能是"404 未找到"文案。
      //
      // ⚠️ 不能直接用裸的 /404/ —— 会话 ID 里带 404 会误判:
      // 例 `m15chatuuid548404f08c` 会把 /dashboard/chat 和
      // /dashboard/memory 两个页面判成 FAIL(2026-12-27 prod 环境踩过)。
      // 所以 404 必须是「独立数字 token」(前后不是字母/数字/连字符)。
      const bodyText = await page.evaluate(() => document.body?.innerText || '');
      const is404 =
        /(?<![\w-])404(?![\w-])|Page Not Found|页面不存在|This page could not be found/i.test(
          bodyText.slice(0, 800)
        );

      // 侧边栏真实渲染出的菜单项(第一个**成功渲染**的页面采集一次)
      // —— 不能只在第 1 页采:第 1 页导航超时时侧边栏根本没渲染,
      // 采集到空数组会让菜单交叉核对整个失效(2026-12-27 踩过)。
      //
      // ⚠️ antd v5 的 MenuItem **不渲染 <a href>**(rc-menu 用
      // <li role="menuitem">,href 挂在 data-menu-id 上),所以老写法
      // `aside a[href]` 永远抓不到东西。真实 path 在 data-menu-id 的
      // 最后一段:「rc-menu-uuid-XXXX-<path>」。
      //
      // ⚠️ 折叠组的 children 默认**不渲染**(SubMenu 展开时才挂载)——
      // 必须先把所有 SubMenu 点开,否则未展开那几组的子项会被误报成
      // 「清单有但侧边栏没有」。
      if (!menuDomHrefs) {
        await page.evaluate(() => {
          document
            .querySelectorAll('.ant-menu-submenu-title')
            .forEach((el) => {
              if (el.getAttribute('aria-expanded') === 'false') el.click();
            });
        });
        await sleep(800);
        const hrefs = await page.evaluate(() =>
          Array.from(
            document.querySelectorAll(
              'aside [data-menu-id], .ant-menu [data-menu-id]'
            )
          )
            .map((el) => {
              const id = el.getAttribute('data-menu-id') || '';
              // ⚠️ 不能用 `lastIndexOf('-')` 剥前缀(`rc-menu-uuid-XXXX-<path>`):
              // path 自身带连字符时会被截断 —— `/dashboard/wx-publisher/drafts`
              // 会变成 `publisher/drafts`、`/dashboard/image-generation` 变成
              // `generation`,于是交叉核对误报「清单有但侧边栏没有」。
              // 直接从 `/dashboard` 开始切,跟 path 有没有连字符无关。
              const i = id.indexOf('/dashboard');
              const p = i >= 0 ? id.slice(i) : '';
              return p.startsWith('/dashboard') ? p : null;
            })
            .filter(Boolean)
        );
        if (hrefs.length) menuDomHrefs = hrefs;
      }

      await page.screenshot({ path: shot, fullPage: false });

      let verdict = 'PASS';
      const reasons = [];
      if (status >= 400) { verdict = 'FAIL'; reasons.push(`HTTP ${status}`); }
      if (!hasLayout) { verdict = 'FAIL'; reasons.push('ProLayout 内容区未渲染'); }
      if (is404) { verdict = 'FAIL'; reasons.push('页面显示 404 文案'); }
      if (server5xx.length) { verdict = 'FAIL'; reasons.push(`${server5xx.length} 个 5xx`); }
      if (pageErrors.length) { verdict = 'FAIL'; reasons.push(`${pageErrors.length} 个未捕获异常`); }
      if (verdict === 'PASS' && client4xx.length) {
        verdict = 'WARN';
        reasons.push(`${client4xx.length} 个 401/403`);
      }
      if (verdict === 'PASS' && errors.length) {
        reasons.push(`${errors.length} 条 console error`);
      }

      const finalUrl = page.url();
      results.push({
        kind: p.kind, name: p.name, path: p.path, status, verdict,
        reasons, finalUrl, screenshot: path.basename(shot),
        server5xx, client4xx, consoleErrors: errors, pageErrors,
        dynamic: p.dynamic !== false,
      });

      console.log(`${verdict.padEnd(5)} ${status} ${reasons.length ? '| ' + reasons.join('; ') : ''}`);
    } catch (err) {
      results.push({
        kind: p.kind, name: p.name, path: p.path, status: 0, verdict: 'FAIL',
        reasons: [`异常: ${String(err).substring(0, 150)}`], server5xx, client4xx,
        consoleErrors: errors, pageErrors, screenshot: '',
      });
      console.log(`FAIL  | ${String(err).substring(0, 120)}`);
    } finally {
      try { await ctx?.close(); } catch {}
    }
  }

  await browser.close();

  // ---- 5. 菜单交叉核对 ----
  const menuPaths = new Set(MENU.map((m) => m.path));
  // 折叠组的 parent 在 DOM 里渲染成 SubMenu —— 属于预期,不能算「侧边栏
  // 有但清单没有」(它的 path 就是 parent 的 path)。
  const groupParentPaths = new Set(GROUP_PARENTS.map((m) => m.path));
  const domOnly = (menuDomHrefs || []).filter(
    (h) => h.startsWith('/dashboard') && !menuPaths.has(h) && !groupParentPaths.has(h)
  );
  // 折叠组的 parent 本来就不会成为可点击项,排除掉。
  const listOnly = [...menuPaths].filter(
    (p) => !(menuDomHrefs || []).includes(p) && !groupParentPaths.has(p)
  );

  // ---- 6. 报告 ----
  const tally = results.reduce((a, r) => ((a[r.verdict] = (a[r.verdict] || 0) + 1), a), {});
  const report = {
    generatedAt: new Date().toISOString(),
    frontend: FRONTEND,
    total: results.length,
    tally,
    menuCrossCheck: { domOnly: [...new Set(domOnly)], listOnly },
    results,
  };
  fs.writeFileSync(REPORT, JSON.stringify(report, null, 2));

  const L = [];
  L.push('=== 逐菜单功能审计报告 ===');
  L.push(`生成时间: ${report.generatedAt}`);
  L.push(`前端: ${FRONTEND}  后端: ${BACKEND}`);
  L.push(`总计: ${report.total} 页`);
  L.push(`PASS ${tally.PASS || 0} / FAIL ${tally.FAIL || 0} / WARN ${tally.WARN || 0}`);
  L.push('');
  L.push('--- 按类型 ---');
  for (const kind of ['menu', 'group-parent', 'orphan', 'detail']) {
    const rs = results.filter((r) => r.kind === kind);
    if (!rs.length) continue;
    const t = rs.reduce((a, r) => ((a[r.verdict] = (a[r.verdict] || 0) + 1), a), {});
    L.push(`  ${kind.padEnd(12)} 共 ${rs.length}  PASS ${t.PASS || 0} / FAIL ${t.FAIL || 0} / WARN ${t.WARN || 0}`);
  }
  L.push('');
  L.push('--- 明细 ---');
  for (const r of results) {
    L.push(
      `${r.verdict.padEnd(5)} ${String(r.status).padEnd(4)} ${r.kind.padEnd(12)} ${r.path.padEnd(46)} ${r.reasons.join('; ')}`
    );
    if (r.server5xx.length) for (const s of r.server5xx.slice(0, 5)) L.push(`         5xx: ${s}`);
    if (r.client4xx.length) for (const s of r.client4xx.slice(0, 5)) L.push(`         4xx: ${s}`);
    if (r.pageErrors.length) for (const s of r.pageErrors.slice(0, 3)) L.push(`         exc : ${s}`);
    if (r.consoleErrors.length) for (const s of r.consoleErrors.slice(0, 3)) L.push(`         err : ${s}`);
  }
  if (domOnly.length || listOnly.length) {
    L.push('');
    L.push('--- 菜单交叉核对 ---');
    if (domOnly.length) L.push(`  侧边栏有但清单没有: ${[...new Set(domOnly)].join(', ')}`);
    if (listOnly.length) L.push(`  清单有但侧边栏没有: ${listOnly.join(', ')}`);
  }
  fs.writeFileSync(REPORT_TXT, L.join('\n'));

  console.log('\n=== Summary ===');
  console.log(`  总计 ${report.total} | PASS ${tally.PASS || 0} | FAIL ${tally.FAIL || 0} | WARN ${tally.WARN || 0}`);
  console.log(`  报告: ${REPORT_TXT}`);
  const fails = results.filter((r) => r.verdict === 'FAIL');
  if (fails.length) {
    console.log('\n  FAIL 明细:');
    for (const f of fails) console.log(`   - ${f.path} :: ${f.reasons.join('; ')}`);
  }
  process.exit(fails.length ? 1 : 0);
}

main().catch((e) => {
  console.error('Fatal:', e);
  process.exit(2);
});
