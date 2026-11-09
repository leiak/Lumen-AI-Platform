# 工作流执行原理

> Lumen AI Platform 的可视化工作流是怎么跑起来的。
> 文档按自研 BFS 执行器 + `VariablePool` 的真实链路解释执行模型,适合工程师实现 / 排查工作流。

---

## 1. 工作流的本质

### 1.1 用户视角
工作流是**有向无环图(DAG)**:
- 节点(Vertex): 一个具体动作(LLM / HTTP / Code / KB 检索 / 条件分支 / 变量赋值 / ...)
- 边(Edge): 节点间的流向
- 状态(State): 跨节点共享的变量池

### 1.2 实现视角
工作流由 `backend/lumen_services/workflow_executor.py::WorkflowExecutor` 执行,**不是 LangGraph**:
- 节点对应 `BaseNode` 子类:按 `NODE_TYPE_CLASSES_MAPPING[node_type][version]` 查表取类后实例化
- 边对应 `workflows.definition` 里的 `edges` 数组项:执行器 `_route()` 按 `source` / `sourceHandle` 决定哪些下游节点入队
- 状态对应 `VariablePool`:按 `[node_id, var_name]` 二元组存取,跨节点共享

---

## 2. 数据模型

### 2.1 核心表
工作流没有独立的 `workflow_nodes` / `workflow_edges` 表:整张画布(节点 + 边)以 JSON 存在 `workflows.definition`,运行时落 `workflow_runs` + `workflow_node_runs`,保存时另写 `workflow_versions` 快照。

```sql
-- 工作流定义(整张画布快照)
CREATE TABLE workflows (
  id INT PRIMARY KEY,
  name VARCHAR(100) NOT NULL,
  description TEXT,
  definition JSON NOT NULL,   -- {"nodes": [...], "edges": [...]}
  tenant_id INT NOT NULL,
  is_active TINYINT(1),
  version INT NOT NULL DEFAULT 0,  -- 每次保存 +1
  created_at, updated_at
);

-- 每次运行
CREATE TABLE workflow_runs (
  id INT PRIMARY KEY,
  workflow_id INT NOT NULL,
  status VARCHAR(20) DEFAULT 'pending',  -- pending / running / completed / failed / cancelled
  trigger_source VARCHAR(20) NOT NULL DEFAULT 'manual',  -- manual / scheduled
  input_data JSON,
  output_data JSON,
  error_message TEXT,
  started_at, finished_at
);

-- 节点级 BFS 日志
CREATE TABLE workflow_node_runs (
  id INT PRIMARY KEY,
  run_id INT NOT NULL,
  node_id VARCHAR(100) NOT NULL,  -- 对应 definition.nodes[].id
  node_type VARCHAR(50) NOT NULL,
  status VARCHAR(20),             -- running / completed / failed
  input_data JSON,
  output_data JSON,
  error_message TEXT,
  execution_order INT,
  started_at, finished_at
);

-- 版本快照(每次保存写一行)
CREATE TABLE workflow_versions (
  id INT PRIMARY KEY,
  workflow_id INT NOT NULL,
  version INT NOT NULL,
  definition_snapshot JSON NOT NULL,
  change_summary VARCHAR(500),
  created_by_user_id INT,
  created_at
);
```

`definition` 的键(见 `backend/lumen_schemas/workflow.py::WorkflowDefinition`):
- `nodes[]`: `id` / `type` / `config` / `position`(可选,画布坐标)
- `edges[]`: `id` / `source` / `target`;`sourceHandle` 用于 condition 分支路由(`_route()` 里 `e.get("sourceHandle", "default")`)

### 2.2 文件
- 路由: `backend/lumen_api/v1/workflow.py`
- 服务: `backend/lumen_services/workflow_service.py`
- 执行器: `backend/lumen_services/workflow_executor.py`

---

## 3. 执行器

### 3.1 主流程
```python
# backend/lumen_services/workflow_service.py::run_workflow
async def run_workflow(db, workflow_id, tenant_id, input_data, ...):
    # 1. 加载定义,创建 Run 行
    workflow = get_workflow(db, workflow_id, tenant_id)
    run = WorkflowRun(workflow_id=workflow_id, input_data=input_data,
                      status="running", started_at=now())
    db.add(run); db.commit(); db.refresh(run)

    # 2. 交给执行器
    executor = WorkflowExecutor()
    result = await executor.execute(
        definition=workflow.definition,
        input_data=input_data,
        tenant_id=tenant_id,
        run_id=run.id,
        db=db,
        persist_node_runs=True,
    )
    run.status = "failed" if result["status"] == "failed" else "completed"
    run.output_data = result

    # 3. 收尾
    run.finished_at = now(); db.commit()
    return run

# backend/lumen_services/workflow_executor.py::execute
async def execute(definition, input_data, tenant_id, run_id, db, ...):
    # 1. 初始化变量池,把输入写进 ["input", ...] 命名空间
    self.pool = VariablePool()
    for k, v in input_data.items():
        self.pool.add(["input", k], v)

    # 2. 找起点:没有入边的节点
    start_nodes = [n["id"] for n in definition["nodes"]
                   if n["id"] not in reverse_adj]
    queue = deque(start_nodes)
    ran: set[str] = set()

    # 3. BFS:同一节点只跑一次
    while queue:
        node_id = queue.popleft()
        if node_id in ran:
            continue
        ran.add(node_id)
        node = find_node(definition, node_id)

        # 3.1 执行前落库 running 行
        node_run_id = self._start_node_run(node_id=node_id, ...)

        # 3.2 查表取类 → 实例化 → 带超时/重试/error_strategy 执行
        node_instance = self._instantiate(node, tenant_id, user)
        result = await run_node_with_handling(node_instance)

        # 3.3 输出写回 VariablePool,落库 completed 行
        for name, value in result.output_values.items():
            node_instance.pool.add([node_id, name], value)
        self._finish_node_run(node_run_id=node_run_id, status="completed", ...)

        # 3.4 按边路由:condition 按 sourceHandle 选分支,其余下游全部入队
        for nid in self._route(node, node_id, result, edges):
            if nid not in ran:
                queue.append(nid)

    # 4. 汇总:最后一个 output 节点的 output_values
    return {"status": "completed", "final_output": self._collect_final_output()}
```

### 3.2 节点类与版本化注册表
每个节点类型映射到 `BaseNode` 子类(不是函数),注册表在 `backend/lumen_core/workflow/node_mapping.py`,结构是"类型 → 版本 → 类"的两层字典:

```python
DEFAULT_VERSION = "1"
NODE_TYPE_CLASSES_MAPPING: dict[str, dict[str, type[BaseNode]]] = {
    "llm": {DEFAULT_VERSION: LLMNode},
    "code": {DEFAULT_VERSION: CodeNode},
    "http": {DEFAULT_VERSION: HTTPNode},
    # ... 共 22 种,完整清单见第 5 节
}

def resolve_node_class(node_type: str, version: str = DEFAULT_VERSION) -> type[BaseNode]:
    by_version = NODE_TYPE_CLASSES_MAPPING.get(node_type)
    if not by_version:
        raise ValueError(f"未知节点类型: {node_type}")
    cls = by_version.get(version) or by_version.get(DEFAULT_VERSION)
    if not cls:
        raise ValueError(f"未知节点版本: {node_type}@v{version}")
    return cls
```

执行器在 `WorkflowExecutor._instantiate(node, tenant_id, user)` 里完成"查表取类 → 实例化":

```python
cls = resolve_node_class(node["type"], node.get("config", {}).get("version", "1"))
config = {
    **(node.get("config") or {}),
    "tenant_id": tenant_id, "workflow_id": workflow_id,
    "workflow_run_id": run_id, "trace_id": trace_id,
}
cls(node_id=node["id"], config=config, pool=self.pool, db=session,
    tenant_id=tenant_id, user=user)
```

每个节点类(`backend/lumen_core/workflow/nodes/base.py::BaseNode`)实现三个契约方法:
- `init_node_data(config)`: 校验配置并产出 `BaseNodeData` 子类(存为 `_data`),构造时即调用
- `outputs() -> list[OutputVar]`: 声明本节点可输出的变量名与类型
- `async _run() -> NodeRunResult`: 真正的执行逻辑

超时/重试/错误策略不写在 `_run()` 里,统一由 `run_node_with_handling(instance)`(`backend/lumen_core/workflow/executor_helpers.py`)包裹:
- `asyncio.wait_for(instance._run(), timeout)`,默认 60 秒,可由 `config.timeout` 覆盖
- 失败按 `RetryConfig` 指数退避重试(`max_retries` / `retry_interval`)
- 重试耗尽后按 `error_strategy` 决策: `fail_branch`(默认,抛 `NodeRunError`) / `default_value`(回填 `config.default_value`) / `ignore`(空输出)
- 非失败结果由执行器写回 `VariablePool`,供下游节点(如模板渲染)读取

---

## 4. 状态传递

### 4.1 VariablePool
```python
class VariablePool:
    # 内部结构:{node_id: {var_name: VariableUnion}}
    def add(self, selector: list[str], value: Any, description: str = "") -> None:
        # selector 必须是 [node_id, var_name]
        ...

    def get(self, selector: list[str]) -> VariableUnion:
        # selector 支持 [node_id, var_name, ...sub_path] 嵌套取值
        ...

    def snapshot(self) -> dict:
        # 给 Jinja2 模板渲染用:{node_id: {var_name: value}}
        ...
```

### 4.2 变量引用
- LLM prompt 里 `{{ input.user_name }}` / `{{ llm_1.content }}` → 渲染时从 `VariablePool` 取值
- 解析:`build_jinja_context(pool.snapshot())` 把 `{node_id: {var_name: value}}` 转成 Jinja2 上下文
- `input` 节点的变量同时提升到顶层,所以 `{{ user_name }}` 等价于 `{{ input.user_name }}`
- 未定义 → 抛错(`StrictUndefined`)

### 4.3 节点输出
- 每个节点 `_run()` 返回 `NodeRunResult`,`output_values` 按 `[node_id, name]` 写回 `VariablePool`
- 下游节点用 `{{ <node_id>.<var> }}` 引用(如 `{{ llm_1.content }}`)

---

## 5. 22 节点类型

| 节点 | 类型 | 用途 |
|------|------|------|
| Input | `input` | 工作流入口 |
| Output | `output` | 工作流出口 |
| StartNode | `start` | 起点占位节点,无输出;执行器按"无入边"识别真正的起始节点 |
| EndNode | `end` | 终点占位节点,无输出;最终结果由 `output` 节点汇总 |
| LLM | `llm` | 调 LLM |
| Agent | `agent` | 调 Agent(带工具循环) |
| Code | `code` | 跑 Python 代码 |
| HTTP | `http` | 发 HTTP 请求 |
| Tool | `tool` | 调注册的 Tool |
| Knowledge Retrieval | `knowledge_retrieval` | 知识库 RAG |
| Template Transform | `template_transform` | Jinja2 模板 |
| Parameter Extractor | `parameter_extractor` | LLM 提取结构化参数 |
| Question Classifier | `question_classifier` | LLM 分类 |
| Variable Assigner | `variable_assigner` | 赋值给变量 |
| Variable Aggregator | `variable_aggregator` | 合并多个分支的变量 |
| Condition | `condition` | if-else 分支 |
| Parallel | `parallel` | 真并行 |
| Fan Out | `fan_out` | 列表展开 |
| Fan In | `fan_in` | 列表聚合 |
| TTSNode | `tts` | 调度一次语音合成,投递 job 后立即返回 `job_id`(异步,不阻塞工作流) |
| PlaybookInjectNode | `playbook_inject` | 把 playbook 的风格 token 拼接到输入文本 |
| VideoComposeNode | `video_compose` | 同步调度一次 mp4 合成,落盘后输出 `video_url` |

详见 [modules/workflow-nodes.md](../modules/workflow-nodes.md) 每个节点的 spec。

---

## 6. 错误处理基础设施

### 6.1 节点级配置
- `error_strategy`: `fail_branch` (默认) / `default_value` / `ignore`
- `retry_config`: `{ max_retries: 3, retry_interval: 1.0 }`(指数退避,第 n 次重试等待 `retry_interval * 2^n` 秒)
- `timeout`: 60 (默认,`DEFAULT_TIMEOUT_SECONDS`;节点级 `config.timeout` 可覆盖)

### 6.2 执行流程
```
节点开始
  │
  ▼
start_node_run(status=running)
  │
  ▼
run_node_with_handling(instance)
  │   ├─ asyncio.wait_for(instance._run(), timeout)
  │   ├─ 失败 → 按 retry_config 指数退避重试
  │   └─ 重试耗尽 → 按 error_strategy 决策
  │            ├─ fail_branch(默认) → 抛 NodeRunError,Run 标记 failed
  │            ├─ default_value     → 回填 config.default_value,按成功落库
  │            └─ ignore            → 空输出,按成功落库
  ▼
finish_node_run(status=completed / failed)
```

详见 [explanation/error-retry-timeout.md](error-retry-timeout.md)。

---

## 7. 真并行

### 7.1 Parallel 节点
- 类型: `parallel`
- 配置: N 个子节点
- 执行:用 `asyncio.gather` 跑全部子节点,等齐再继续
- 输出: dict[子节点 key, 输出]

### 7.2 执行器实现
- 执行器本身是单线程 BFS 队列:一个节点的多个下游只是依次 `queue.append()`,不会并发
- 真正的并发只发生在 `parallel` 节点内部:各 branch 用 `asyncio.gather` 一起跑
- `fan_out` / `fan_in` 只做列表展开与聚合,调度仍走 BFS 串行

### 7.3 性能
- 串行 4 个 LLM 节点: 4 × 2 秒 = 8 秒
- 并行 4 个 LLM 节点: max(2 秒) = 2 秒
- 加速比 ≈ 4×

---

## 8. 断点续跑(Resume)

### 8.1 场景
- 工作流跑到一半,服务挂了 / 用户取消
- 重启后**不会**自动续跑:必须手动调 `POST .../continue`(带 `skip_node_ids` + `old_run_id`)才会跳过已完成节点;只调 `/resume` 则是整条 DAG 重跑

### 8.2 实现
- 每个节点 `workflow_node_runs` 表记 `status`: `running` / `completed` / `failed` / `cancelled`
- `POST .../resume`:用原 `input_data` 重跑整条 DAG(旧 run 保留作审计)
- `POST .../continue`:收集旧 run 中 `status=completed` 的节点,以 `skip_node_ids` + `old_run_id` 跳过一次执行但仍路由其下游
- 输入:从旧 run 的 `WorkflowNodeRun.output_data` 读,由 `_reconstruct_state_from_skip()` 预填 `VariablePool`

### 8.3 代码
```python
async def resume_run(run_id: int):
    run = load_run(run_id)
    # /resume:同一份 input_data 重跑整条 DAG
    return await service.run_workflow(db, run.workflow_id, run.tenant_id,
                                      run.input_data, trigger_source="resume")

async def continue_run(run_id: int):
    run = load_run(run_id)
    completed = load_completed_node_ids(run_id)   # status=completed
    # /continue:跳过已完成节点,只重跑失败节点及其下游
    return await service.run_workflow(db, run.workflow_id, run.tenant_id,
                                      run.input_data, trigger_source="continue",
                                      skip_node_ids=completed, old_run_id=run_id)
```

---

## 9. 触发方式

### 9.1 手动触发
- API: `POST /api/v1/workflows/{id}/run`
- 立即跑

### 9.2 定时触发
- 表: `workflow_schedules`
- 字段: `cron` / `interval_seconds` / `enabled`
- Celery beat 调度

### 9.3 事件触发
- 当前:无(暂未实现)
- 计划:WebHook / 邮件触发

---

## 10. 监控

### 10.1 实时状态
- 前端: `frontend/components/workflow/designer/RunResultPanel.tsx`
- 轮询: `GET /api/v1/workflow-runs/{id}/status`
- WS 推送:节点完成时

### 10.2 历史
- 前端: `frontend/components/workflow/RunHistoryDrawer.tsx`
- 列表 + 详情

### 10.3 节点级 BFS 日志
- 表: `workflow_node_runs`
- 字段: `inputs` / `outputs` / `error` / `duration_ms` / `attempt`
- 前端: `frontend/components/workflow/RunDetailDrawer.tsx`

---

## 11. 模板市场

### 11.1 发布
- API: `POST /api/v1/workflow-templates`
- 表: `workflow_templates`
- 状态: `draft` / `published` / `archived`

### 11.2 安装
- API: `POST /api/v1/workflow-templates/{id}/install`
- 行为:复制 workflow + nodes + edges 到当前租户
- 引用:全局资源(模型 / 工具)按名字解析

### 11.3 平台 vs 租户
- 平台模板: `tenant_id IS NULL`(系统预置)
- 租户模板: `tenant_id = current_tenant`(用户发布)

---

## 12. 升级路径

### 短期
- 📋 WebHook 触发
- 📋 事件订阅(节点完成事件)

### 中期
- 📋 子工作流(嵌套)
- 📋 工作流版本管理

### 长期
- 📋 AI 自动优化(自动选 LLM 参数)
- 📋 工作流单元测试

---

## 13. 排错

| 症状 | 原因 | 修法 |
|------|------|------|
| 工作流跑不起来 | 节点配置缺失 | 看 error message,补配置 |
| 节点一直 pending | 节点执行异常 / 配置校验失败 | 查后端日志 |
| 节点 timeout | LLM 慢 / HTTP 慢 | 调 timeout 或选小模型 |
| 变量没渲染 | `{{...}}` 拼写错 | 看 Run 详情里"原始 prompt" |
| 边没走 | `condition` 节点的 `sourceHandle` 与边不匹配 | 看 Run 详情里 condition 的 `selected_case_id` |
| 并行不并行 | 没真用 Parallel 节点 | 改用 Parallel 节点 |

---

**维护者**:全栈架构师
**最近更新**:2026-08-06
