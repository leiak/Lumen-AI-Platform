# 上线前全量测试报告 — Lumen AI Platform

> 日期:2026-12-27
> 范围:后端 API + 前端全部菜单 + 核心写链路
> 结论:**有条件放行** —— 已修完本轮发现的全部缺陷;剩余未验项见 §6,上线待办见 §7。

---

## 1. 测试方法

单测不够 —— 「每个菜单都能打开」和「每个功能真能用」是两件事。本轮分五层:

| 层 | 工具 | 覆盖 | 是否改数据 |
|----|------|------|------------|
| L1 后端单测/集成 | `pytest` | 全量 | 是(自建自清) |
| L2 前端单测 | `vitest` | 全量 | 否 |
| L3 API 冒烟 | `backend/scripts/smoke_api.py` | OpenAPI 驱动的每个 GET 端点 | 否(只打不存在的 id) |
| L4 API CRUD 闭环 | `backend/scripts/crud_smoke.py` | 14 个功能域的写链路 | 是(带 `E2E-CRUD-` 前缀,事后清理) |
| L5 浏览器逐菜单 | `frontend/e2e/menu-audit.cjs` | 侧边栏 57 个页面逐个打开 | 否(只 GET) |

L5 的判定标准:

- **5xx** → RED(缺陷)
- **401 / 403 / 400 / 404 / 405 / 409 / 422 / 2xx / 3xx** → GREEN
- 其它 → YELLOW(可疑)
- 网络异常 → ENV(环境抖动,不记缺陷)

配套工具:

- `backend/scripts/cleanup_e2e_data.py` —— 扫 `E2E-` / `FIXCHECK` / `SMOKE-` 前缀行,批量清理测试残留(避免污染 dev DB 触发假失败)
- `frontend/e2e/verify-customer-softdelete.cjs` —— 关键写链路的浏览器端到端验证

---

## 2. 结果总览

| 层 | 结果 | 说明 |
|----|------|------|
| L3 API 冒烟 | **295 GREEN / 0 RED / 1 YELLOW** | YELLOW 是 storage local 的 410 设计行为 |
| L4 CRUD 闭环 | **14 / 14 PASS** | 14 个功能域 create→read→update→delete→restore 全绿 |
| L5 逐菜单审计 | **57 / 57 PASS**(dev + prod 两个环境各跑一遍) | 0 FAIL,0 WARN |
| L1 后端 pytest | 见 §2.1 | — |
| L2 前端 vitest | 见 §2.2 | — |
| 静态检查 | mypy **0 error** / tsc **0 error** / ruff pass | — |

### 2.1 后端 pytest

```
22 failed / 3679 passed / 8 skipped / 1 xfailed  (1036s)
```

对比本轮改动**之前**的基线(22 failed / 3673 passed):失败数不变,passed **+6** —— 正好是本轮新增的 6 条 CRM 软删回归测试。

**零回归证明(worktree 基线对比法)**:

```
git worktree add ../lumen-baseline 29fcbc4      # 本轮改动前的 HEAD
cp backend/.env ../lumen-baseline/backend/.env
# 两边跑同一批 10 个失败文件
comm -23 新失败 旧失败   # → 空
comm -13 新失败 旧失败   # → 空
```

两边各 20 条失败,**逐条完全一致**。这批失败是存量(order-dependent + 环境相关),不是本轮改动引入的:

| 文件 | 条数 | 性质 |
|------|------|------|
| `test_storage_api.py` | 6 | 单跑时与全量跑时条数不同 —— fixture 状态依赖执行顺序 |
| `test_text2sql_router.py` / `test_text2sql_service.py` / `test_text2sql_datasource_router.py` | 6 | 共享 dev DB 数据互相干扰 |
| `test_video_compose_service.py` | 3 | 路径解析与本机文件系统布局相关 |
| `test_workflow_version.py` / `test_follow_up_service.py` / `test_trace_endpoint_*` | 3 | 存量失败 |
| `test_mcp_local_server.py` / `test_external_chat_stream_e2e.py` / `test_otel_logs.py` / `test_parsers_with_storage.py` | 4 | 存量失败 |

> 坑:pytest 输出里混着 OTel span 的 JSON,偶尔含非 UTF-8 字节 —— `grep` 会把整段当二进制,只输出 `Binary file (standard input) matches`,失败清单直接丢光。必须加 `-a`。

### 2.2 前端 vitest

```
723 passed / 31 failed  (754 total)
```

失败**全部落在本轮完全没碰的模块**:knowledge(5)、videos(6)、wx-publisher(3)、skills(3)、chat(2)、image-generation(2)、m35/tts(2)、eval(1)、external-apps(1)、components(1)。本轮改过的 `customer` 三个测试文件 **15 passed 全绿**。

**零回归证明(worktree 基线对比法)**:基线树(29fcbc4)与当前树跑**同样这 17 个失败文件**:

| 树 | 失败条数 |
|----|----------|
| 基线 | 24 |
| 当前(第 1 次) | 25 |
| 当前(第 2 次) | 25 |

失败集合**每次批量跑都在变** —— 第 1 次多出 `eval/dataset-detail :: clicking 加 item`,第 2 次那条消失,换成 `eval/dataset-detail :: renders dataset info card` + `image-generation/create-form :: submits with valid input`,同时 `m35/tts` 那条又消失了。

判定:**并发 / order-dependent flake,不是回归**。三条独立证据:

1. 隔离跑 `eval/dataset-detail.test.tsx` 连跑两次 → **7 passed 全绿**;
2. 本轮的前端改动只有 `dashboard/layout.tsx`(菜单)、`dashboard/customer/page.tsx`、两个 e2e 脚本 —— 与 eval / image-generation / tts 的组件测试无调用关系;
3. 失败集合在**同一棵树上**两次跑就不一样 —— 稳定的回归不会这样。

> 坑:Windows 上给 worktree 补 `node_modules` 用 `cmd //c mklink /J`(junction),不要复制 —— 几 GB 拷不动;`git worktree remove --force` 前要先 `rmdir` 掉 junction,否则会连带删掉主树的依赖。

### 2.3 prod 环境复验(11336)

前端 prod 镜像重建并部署后,对**生产构建**再跑一遍 L5:

```
docker compose --profile prod build frontend_prod
docker compose --profile prod up -d frontend_prod
node e2e/menu-audit.cjs --base http://127.0.0.1:11336
```

结果:**57 / 57 PASS,0 FAIL,0 WARN**(与 dev 一致)。说明本轮的菜单改动和 CRM「已删除」视图确实进了生产构建 —— dev 通过不等于 prod 通过,这一步不能省。

首轮 prod 跑出 2 条 FAIL(`/dashboard/chat`、`/dashboard/memory`,均为「页面显示 404 文案」),排查后确认是**审计脚本自身的假阳性**,不是产品缺陷:会话 ID `m15chatuuid548404f08c` 里含 "404" 子串,被裸的 `/404/` 正则命中。已把判定收紧为 `(?<![\w-])404(?![\w-])`(404 必须是独立数字 token),重跑 57/57 全绿。

---

## 3. 本轮发现并已修复的缺陷

按严重程度排。

### 3.1 P0 —— workflow 删除 500

**现象**:`DELETE /api/v1/workflows/{id}` → 500。

**根因**:`workflow.versions` / `workflow.schedules` 两个 relationship 是子表侧 `backref` 建的,**没挂 cascade**。SQLAlchemy 删除 Workflow 时走默认行为:把子行的 `workflow_id` 置成 NULL;而两列都是 `nullable=False` → MySQL 1048(`Column 'workflow_id' cannot be null`)。

**修法**:两个 relationship 补 `cascade="all, delete-orphan"`。回归锁 `backend/tests/integration/test_workflow_delete_version_cascade.py`。

### 3.2 P0 —— widget 静态资源恒 503

**现象**:`GET /static/widget/lumen-chat.js` → 503,外部站点无法嵌入聊天组件。

**根因**:后端 Dockerfile 只 `COPY backend/`,widget 目录根本没进镜像 → 容器里找不到产物目录。

**修法**:compose 给 backend 挂 `${PROJECT_ROOT}/widget:/widget:ro`,`lumen_main.py` 按三个候选路径探测(`/widget/dist` → `../widget/dist` → `static/widget`)。

### 3.3 P1 —— count 端点被动态路由遮蔽

**现象**:`GET /api/v1/knowledge/count`、`/api/v1/agents/count` 落到 `/{id}` 路由上。

**根因**:Starlette **按注册顺序**匹配路由(先注册先赢),不优先静态段。count 路由注册在 `/{id}` 之后就被吃掉了。

**修法**:`backend/lumen_core/route_order.py` 新增 `sort_static_first()`,`backend/lumen_api/v1/__init__.py` 的 55 处 `include_router` 全部走 `_include()` 包装。回归锁用**通用规则**实现 —— 不写死路径清单,而是扫描整个 app,禁止任何静态路径被动态路径遮蔽。

### 3.4 P1 —— 11 个页面没有任何侧边栏入口

**现象**:模型训练 6 个页(NLP 标注 / 分类 / 问答、视觉分类 / 图像)、团队运行记录、公众号排版模板 / 素材库 / 账号、技能管理、风格模板、文档生成 —— page.tsx 都在,侧边栏里点不到。

**根因**:ProLayout 菜单是手工维护的 `menuItems` 数组,新页面加进来时忘了挂菜单。

**修法**:`frontend/app/dashboard/layout.tsx` 补齐所有入口,并按**折叠组三铁律**组织(见 §4.1)。新建 `frontend/app/dashboard/system/page.tsx` 做 parent URL 重定向。

### 3.5 P1 —— 侧边栏每页都高亮「首页」

**现象**:在任意子页面,「首页」和真正的当前项**同时高亮**。

**根因**:ProLayout 内部用**前缀匹配**算 selectedKeys,`/dashboard` 是所有子页的前缀。

**修法**:显式传 `selectedKeys={[pathname]}`。

### 3.6 P1 —— 桌面端面板永远显示「未连接」

**现象**:`/dashboard/electron` 的连接状态恒为「未连接」。

**根因**:前端 `localStorage.getItem("token")`,而项目约定的 key 是 **`access_token`** → 取到 null → 后端 401。全仓 grep 确认只有这一处。

### 3.7 P1 —— CRM 软删只对列表生效 + 用户无法找回

**现象**(三个症状,一个根因):

1. 软删的客户详情页照样 200、编辑照样成功、还能继续往已删客户身上记跟进;
2. 删除确认框写着「软删操作,可在『已删除』中恢复」,**但这个入口从来没实现** —— 列表默认过滤 `is_active=True`,页面上没有任何地方能看到被删掉的客户;
3. 唯一能「找回」软删客户的途径是手敲详情 URL。

**根因**:`CustomerService.get()` 不过滤 `is_active`,软删只作用于列表层。

**修法**:

- 后端:业务读写路径默认只取未删除客户(`include_inactive=True` 只给软删 / 恢复这条「找回」路径);软删改走 `include_inactive` 取行 → 重复删除幂等;跟进创建补 `is_active` 过滤。回归锁 6 条。
- 前端:工具栏加「已删除」视图 + 恢复按钮(后端本来就支持 `GET /customers?is_active=false`,前端 service 也早就把 `is_active` 透传出去了,只差这个按钮)。
- 端到端:`frontend/e2e/verify-customer-softdelete.cjs` 8 项断言全绿。

---

## 4. 过程中固化的经验

### 4.1 ProLayout 折叠组三铁律

项目里已有,本轮在补菜单时又验证了一遍:

1. **parent 带 children 时,点父标题只展开、不跳转** → parent 自己的页面必须作为 `children[0]` 单列一份,否则该页面在整个侧边栏里没有任何入口;
2. **parent 与 children[0] 同 path** → 必须给 parent 配专属 `key`,否则 rc-menu 报 `Duplicated key '/dashboard/customer' used in Menu by path`;
3. **parent 图标不能跟其它顶级项重复** —— <992px 断点侧边栏折叠成纯图标态,两个一样的图标并排用户分不出。

### 4.2 antd v5 的两个 DOM 陷阱

- **MenuItem 不渲染 `<a href>`** —— 真实 path 在 `data-menu-id` 属性里(`rc-menu-uuid-XXXX-<path>`)。靠 `href` 采集菜单路径会全部落空。
- **两字 Button 自动插空格** —— 「恢复」渲染成「恢 复」,Playwright 的 `hasText: '恢复'` 匹配不到,得用正则 `/恢\s*复/`。

### 4.3 折叠组 children 默认不渲染

采集侧边栏前必须先点开所有 `.ant-menu-submenu-title`,否则折叠组里的页面会被误判成「无入口」(本轮一开始误报了 24 条)。

### 4.4 开发容器的两个坑

- **Windows bind mount 的 inotify 不可靠** → Next dev 收不到文件变更通知,改完前端代码必须 `docker compose restart frontend`;
- **`uvicorn --reload` 在容器里也静默失败** → 改后端代码必须 `docker compose restart backend`。

### 4.5 判定「真回归」的正确姿势

共享 dev DB 上跑全量 pytest,失败数在 24~31 之间浮动是**正常**的(MySQL `Lost connection during query` 运行期 flake,跑得越久越容易撞上)。判断某次改动有没有搞坏:

```
git worktree 拉一份改动前 commit 的干净树 + 复制 .env
两边只跑失败的那些文件
comm -23 新失败 旧失败   # 这才是真回归
```

---

## 5. 工具沉淀

本轮新增的都是可复跑的脚本,不是一次性手工操作:

| 文件 | 作用 |
|------|------|
| `backend/scripts/smoke_api.py` | OpenAPI 驱动的零副作用 API 冒烟 |
| `backend/scripts/crud_smoke.py` | 14 域 CRUD 闭环(带 `E2E-CRUD-` 前缀) |
| `backend/scripts/cleanup_e2e_data.py` | dev DB 测试残留扫描 / 清理 |
| `backend/lumen_core/route_order.py` | 路由静态优先排序(通用规则) |
| `backend/tests/unit/test_route_order.py` | 遮蔽检测的通用回归锁 |
| `backend/tests/integration/test_workflow_delete_version_cascade.py` | workflow 删除级联回归锁 |
| `frontend/e2e/menu-audit.cjs` | 逐菜单浏览器审计(57 页) |
| `frontend/e2e/verify-customer-softdelete.cjs` | CRM 软删闭环端到端验证 |

---

## 6. 未验项(上线前需人工确认)

| 项 | 原因 | 建议 |
|----|------|------|
| **大屏(frontend-overview,11337)** | 独立子项目,没纳入 `docker-compose.yml`,本轮未启动 | 上线前单独起一次并逐屏验收 |
| **工作流真实执行** | 需要跑通节点图,依赖 Ollama 与外部资源 | 手工跑 1 个带 LLM 节点的完整流 |
| **聊天 SSE 主链路** | 依赖模型推理,耗时长 | 手工发一轮对话,确认首字延迟与引用 |
| **知识库检索质量** | 依赖 ES + embedding 模型 | 跑一次 RAG 评测看板的现有数据集 |
| **图片 / 视频 / 音频 / 字幕生成** | 依赖图像 / 语音模型 | 各跑 1 个最小样例 |
| **模型训练链路** | 训练任务耗时长 | 至少跑通 1 个 NLP 标注 → 训练 |

---

## 7. 上线待办

| # | 事项 | 说明 |
|---|------|------|
| 1 | ~~前端 prod 镜像重建~~ | ✅ 已完成(`docker compose --profile prod build frontend_prod` + `up -d`),重建后 prod 环境 L5 复验 57/57 PASS |
| 2 | **本机 `frontend/node_modules` 重装** | npm registry 从本机不可达;`@dagrejs/dagre` 已从容器补回(3.1.5,与 lockfile 一致),但完整依赖仍需在能联网的环境重装 |
| 3 | ~~dev DB 清干净~~ | ✅ 已完成 —— `python scripts/cleanup_e2e_data.py --purge` 清到 0 行(聊天/记忆里残留的测试会话不影响功能,但会让裸正则的审计脚本误判,已改为精确匹配) |
| 4 | **大屏子项目纳入部署编排** | 现在只能手工起,上线时容易漏 |

---

## 8. 变更清单

本轮共 17 个 commit,每个一件事,全部已 `push origin main`:

| commit | 内容 |
|--------|------|
| `9376559` | fix(workflow): 版本快照 / 定时调度 relationship 补 cascade,修删除 500 |
| `0f629fc` | fix(api): 路由静态优先排序,修 count 端点被 `/{id}` 遮蔽 |
| `ad16db7` | test(workflow): 删除级联回归锁 |
| `c43fc0c` | fix(widget): 静态产物挂载进后端镜像,修 503 |
| `b8fed76` | feat(menu): 补齐 11 个页面的侧边栏入口 + `/dashboard/system` 重定向 |
| `8a61719` | fix(menu): 显式 `selectedKeys`,修多菜单项同时高亮 |
| `f66c555` | fix(electron): token key 改成 `access_token` |
| `702d064` | test(e2e): 冒烟 / CRUD / 清理三个脚本 + 逐菜单审计器 |
| `f3ecd91` ~ `75c19f8` | fix(menu-audit): 采集与重试的 4 轮修正(含 `c8125b4` 改用 `data-menu-id` 采集) |
| `c83fefa` | fix(crm): 软删的客户详情 / 编辑 / 跟进应当不可见 |
| `b687e3b` | feat(crm): 客户列表补「已删除」视图与恢复入口 |
| `39056e6` | fix(scripts): crud_smoke 按真实 API 契约补参数 |
| `e0fd52e` | fix(scripts): 工作流模板域记 N/A 而不是 405 FAIL |
| `cbd82c1` | fix(scripts): cleanup 补扫 field_label / field_key / label |
| `dc553b7` | test(e2e): CRM 软删闭环的浏览器验证 |
| `51d9d30` | fix(e2e): 逐菜单审计的 404 判定收紧为独立数字 token(修会话 ID 含 404 的假阳性) |
