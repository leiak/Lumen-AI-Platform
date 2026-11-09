# How-to:新增一个工作流节点

> 业务需要新能力 → 加一个工作流节点类型。
> 5 个步骤:Python 类 → Registry → 测试 → 前端 Panel → 截图。

---

## 1. 总览

每个工作流节点由 3 部分组成:

| 部分 | 位置 | 职责 |
|------|------|------|
| **后端节点** | `backend/lumen_core/workflow/nodes/<node_type>.py` | 执行逻辑 |
| **节点规范** | `backend/lumen_core/workflow/node_mapping.py::NODE_TYPE_CLASSES_MAPPING` | 注册 |
| **前端 Panel** | `frontend/components/workflow/nodes/<NodeType>Panel.tsx` | 配置 UI |
| **前端节点** | `frontend/components/workflow/nodes/NodeTypeNode.tsx` | 画布节点 |

**前置**:
- 读 [workflow-nodes.md](../modules/workflow-nodes.md) — 22 节点规范
- 读 [spec](#5-节点开发规范) — 节点规范

---

## 2. 步骤

### 2.1 创建后端节点

**文件**:`backend/lumen_core/workflow/nodes/my_node.py`

```python
"""My custom node — does something."""
from pydantic import ConfigDict

from lumen_core.workflow.entities import BaseNodeData, NodeRunResult, OutputVar
from lumen_core.workflow.nodes.base import BaseNode
from lumen_core.workflow.template_parser import VariableTemplateParser
from lumen_core.workflow.types import SegmentType


class MyNodeData(BaseNodeData):
    model_config = ConfigDict(extra="ignore")
    input_field: str


class MyNode(BaseNode):
    """Brief description on one line. (英文 1 行摘要,中文详细)"""

    metadata_type = "my_node"
    metadata_label = "我的节点"
    metadata_description = "把输入字符串转成大写"
    metadata_category = "process"

    def init_node_data(self, config: dict) -> BaseNodeData:
        return MyNodeData.model_validate(config)

    def outputs(self) -> list[OutputVar]:
        return [
            OutputVar(name="result", type=SegmentType.STRING, description="大写后的结果"),
        ]

    async def _run(self) -> NodeRunResult:
        input_value = VariableTemplateParser(self._data.input_field).format(self.pool)

        # 业务逻辑
        result = input_value.upper()

        return NodeRunResult(
            node_id=self.node_id,
            output_values={"result": result},
        )
```

### 2.2 注册节点

**文件**:`backend/lumen_core/workflow/node_mapping.py`

```python
from lumen_core.workflow.nodes.my_node import MyNode

NODE_TYPE_CLASSES_MAPPING = {
    # ... 其他节点
    "my_node": {"1": MyNode},
}
```

### 2.3 写测试

**文件**:`backend/tests/unit/test_workflow_my_node.py`

```python
import pytest
from lumen_core.workflow.executor_helpers import NodeRunError, run_node_with_handling
from lumen_core.workflow.nodes.my_node import MyNode
from lumen_core.workflow.variable_pool import VariablePool


def _make_node(config: dict, pool: VariablePool | None = None) -> MyNode:
    return MyNode(node_id="my_1", config=config, pool=pool or VariablePool(), db=None)


@pytest.mark.asyncio
async def test_my_node_basic():
    node = _make_node({"input_field": "hello"})
    result = await run_node_with_handling(node)
    assert result.output_values["result"] == "HELLO"


@pytest.mark.asyncio
async def test_my_node_template():
    """test that {{ ... }} 模板渲染"""
    pool = VariablePool()
    pool.add(["input", "user_input"], "world")
    node = _make_node({"input_field": "{{ user_input }}"}, pool)
    result = await run_node_with_handling(node)
    assert result.output_values["result"] == "WORLD"


@pytest.mark.asyncio
async def test_my_node_retry_on_error(monkeypatch):
    """test error_strategy + retry_config"""
    node = _make_node({
        "input_field": "boom",
        "error_strategy": "fail_branch",
        "retry_config": {"max_retries": 1, "retry_interval": 0},
    })

    async def boom():
        raise ValueError("boom")

    monkeypatch.setattr(node, "_run", boom)
    with pytest.raises(NodeRunError):
        await run_node_with_handling(node)
```

### 2.4 前端 Panel

**文件**:`frontend/components/workflow/nodes/MyNodePanel.tsx`

```tsx
"use client";
import React from "react";
import { Form, Input, InputNumber } from "antd";

interface Props {
  config: Record<string, any>;
  onChange: (config: Record<string, any>) => void;
}

export default function MyNodePanel({ config, onChange }: Props) {
  return (
    <Form layout="vertical">
      <Form.Item label="输入字段">
        <Input
          value={config.input_field || ""}
          onChange={(e) => onChange({ ...config, input_field: e.target.value })}
          placeholder="支持 {{ ... }} 模板"
        />
      </Form.Item>
      <Form.Item label="最大重试">
        <InputNumber
          value={config.max_retries || 3}
          onChange={(v) => onChange({ ...config, max_retries: v })}
          min={0}
          max={10}
        />
      </Form.Item>
    </Form>
  );
}
```

### 2.5 前端画布节点

**文件**:`frontend/components/workflow/nodes/MyNodeNode.tsx`

```tsx
"use client";
import React from "react";
import { Handle, Position, NodeProps } from "reactflow";

export default function MyNodeNode({ data, selected }: NodeProps) {
  return (
    <div className={`node my-node ${selected ? "selected" : ""}`}>
      <Handle type="target" position={Position.Top} />
      <div className="node-header">
        <span className="icon">🎯</span>
        <span className="title">My Node</span>
      </div>
      <div className="node-body">
        <code>{data.input_field || "(empty)"}</code>
      </div>
      <Handle type="source" position={Position.Bottom} />
    </div>
  );
}
```

### 2.6 注册到前端

**文件**:`frontend/components/workflow/registry.ts`

```ts
import MyNodePanel from "./nodes/MyNodePanel";
import MyNodeNode from "./nodes/MyNodeNode";

export const NODE_TYPES = {
  // ...
  my_node: {
    label: "My Node",
    icon: "🎯",
    category: "execution",
    Panel: MyNodePanel,
    Node: MyNodeNode,
    defaultConfig: { input_field: "", max_retries: 3 },
  },
};
```

### 2.7 集成测

```bash
# 跑后端测试
cd backend && pytest tests/unit/test_workflow_my_node.py -v

# 跑前端测试
cd frontend && npm run test:unit -- workflow-nodes

# 跑全套
cd backend && pytest
cd frontend && npm run test:unit
```

### 2.8 截图验证

```bash
# 启 dev
docker compose up -d
cd backend && uvicorn lumen_main:app --reload --port 11335
cd frontend && npm run dev

# 用 Playwright 截图(脚本位于 backend/scripts/ 下的 e2e_screenshot_*.py,按场景定制)
python backend/scripts/e2e_screenshot_today.py
```

详见 [e2e-screenshots.md](e2e-screenshots.md)。

---

## 3. 节点规范

### 3.1 必须

- **三个契约方法**:`init_node_data(config)` / `outputs()` / `async _run() -> NodeRunResult`
- **元数据**:`metadata_type` / `metadata_label` / `metadata_description` / `metadata_category`
- **错误处理**:不要自己吞错,交给 `run_node_with_handling()` 按 `error_strategy` + `retry_config` 处理
- **写入 WorkflowNodeRun**:由执行器统一落库,节点里不手写

### 3.2 最佳实践

- **别同步阻塞**:用 `async` 包装同步操作
- **限流**:外部 API 调用要限速
- **超时**:默认 60 秒(`config.timeout` 可覆盖)
- **单元测试**:`_run()` / `run_node_with_handling()` 至少 1 个测试

### 3.3 严禁

- ❌ 不要 `print()` — 用 `logger`
- ❌ 不要 `try/except` 吞错 — 透传
- ❌ 不要同步阻塞 — `time.sleep(1)` 不行
- ❌ 不要写数据库不放进 transaction
- ❌ 不要把 LLM token 写进 node.inputs(可能被 LLMCallLog 重复存)

---

## 4. 节点类型示例

### 4.1 简单转换节点

```python
class StringUpperNodeData(BaseNodeData):
    text: str


class StringUpperNode(BaseNode):
    metadata_type = "string_upper"

    def init_node_data(self, config):
        return StringUpperNodeData.model_validate(config)

    async def _run(self) -> NodeRunResult:
        text = VariableTemplateParser(self._data.text).format(self.pool)
        return NodeRunResult(
            node_id=self.node_id,
            output_values={"output": text.upper()},
        )
```

### 4.2 异步 HTTP 节点

```python
class HttpRequestNodeData(BaseNodeData):
    url: str
    method: str = "GET"
    headers: dict = {}
    body: dict | None = None


class HttpRequestNode(BaseNode):
    metadata_type = "http_request"

    def init_node_data(self, config):
        return HttpRequestNodeData.model_validate(config)

    async def _run(self) -> NodeRunResult:
        url = VariableTemplateParser(self._data.url).format(self.pool)
        method = self._data.method.upper()

        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self._data.timeout)
        ) as session:
            async with session.request(
                method, url, headers=self._data.headers, json=self._data.body
            ) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status}: {await resp.text()}")
                return NodeRunResult(
                    node_id=self.node_id,
                    output_values={"status": resp.status, "body": await resp.json()},
                )
```

### 4.3 条件分支节点

```python
class ConditionNode(BaseNode):
    metadata_type = "condition"

    def init_node_data(self, config):
        return ConditionNodeData.model_validate(config)

    async def _run(self) -> NodeRunResult:
        matched, case_id = ConditionProcessor.process_cases(
            self._data.cases, self.pool
        )
        return NodeRunResult(
            node_id=self.node_id,
            output_values={"result": matched, "selected_case_id": case_id},
            edge_source_handle=case_id,
        )
```

### 4.4 长跑任务节点

```python
class LongRunningNodeData(BaseNodeData):
    task_type: str


class LongRunningNode(BaseNode):
    metadata_type = "long_running"

    def init_node_data(self, config):
        return LongRunningNodeData.model_validate(config)

    async def _run(self) -> NodeRunResult:
        task_id = await self.submit_task(self._data.task_type)
        result = await self.poll_task(task_id, timeout=300)
        return NodeRunResult(
            node_id=self.node_id,
            output_values={"result": result},
        )
```

---

## 5. 调试

### 5.1 单元测试

```python
@pytest.mark.asyncio
async def test_my_node_with_pool():
    pool = VariablePool()
    pool.add(["input", "foo"], "bar")
    node = MyNode(node_id="my_1", config={"input_field": "{{ foo }}"}, pool=pool, db=None)
    result = await run_node_with_handling(node)
    assert result.output_values["result"] == "BAR"
```

### 5.2 跑真实工作流

```bash
# 创建工作流
curl -X POST http://localhost:11335/api/v1/workflows \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"name":"test","definition":{"nodes":[...],"edges":[...]}}'

# 跑
curl -X POST http://localhost:11335/api/v1/workflows/$ID/run \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"input_data": {"x": "hello"}}'
```

### 5.3 看 trace

```bash
# 节点级
curl http://localhost:11335/api/v1/logs/llm-calls/trace/$TRACE_ID \
  -H "Authorization: Bearer $TOKEN"
```

---

## 6. 集成测试

**文件**:`backend/tests/integration/test_workflow_my_node.py`

```python
def test_my_node_in_workflow(client, headers):
    # 1. 创建工作流
    workflow = client.post("/api/v1/workflows", json={
        "name": "test_my_node",
        "definition": {
            "nodes": [
                {"id": "input_1", "type": "input", "config": {"inputs": [{"name": "x", "type": "string"}]}},
                {"id": "my_1", "type": "my_node", "config": {"input_field": "{{ x }}"}},
                {"id": "output_1", "type": "output", "config": {"output_key": "result"}},
            ],
            "edges": [
                {"id": "e1", "source": "input_1", "target": "my_1"},
                {"id": "e2", "source": "my_1", "target": "output_1"},
            ],
        },
    }, headers=headers).json()["data"]

    # 2. 跑
    run = client.post(f"/api/v1/workflows/{workflow['id']}/run",
                      json={"input_data": {"x": "hello"}}, headers=headers).json()["data"]

    # 3. 验证
    assert run["status"] == "completed"
    assert run["output_data"]["final_output"]["result"] == "HELLO"
```

---

## 7. 文档

**更新**:
- `docs/modules/workflow-nodes.md` — 加 §"MyNode 节点"
- `docs/requirements/02-feature-list.md` — 加新功能行
- `docs/requirements/04-roadmap-milestones.md` — 加 milestone

---

## 8. PR 模板

```markdown
## 新工作流节点:MyNode

### 动机
业务需要 [具体场景]

### 实现
- 后端:`backend/lumen_core/workflow/nodes/my_node.py`
- 前端:`frontend/components/workflow/nodes/MyNode*.tsx`
- 测试:8 个后端 + 4 个前端

### 配置
- input_field(模板字符串)
- max_retries

### 输出
- result
- metadata.input_value

### 测试
- pytest: 8 passed
- vitest: 4 passed
- mypy: 0 errors
- tsc: 0 errors
```

---

## 9. 排错

| 症状 | 原因 | 修法 |
|------|------|------|
| 节点不显示在前端 | 没在 registry | 检查 `frontend/components/workflow/registry.ts` |
| 节点跑不起来 | 后端没注册 | 检查 `node_mapping.NODE_TYPE_CLASSES_MAPPING` |
| 模板 `{{ x }}` 不渲染 | `state` 没传 | 链前面的节点输出 |
| 节点 500 | 没 try/except | 改用 `error_strategy` |
| 异步任务卡住 | 没加 timeout | 加 `timeout_seconds` |
| 前端 Alert | 后端 registry 改了但前端没更新 | 同步 |
| LLMs 没有响应 | Prompt 里 token 太多 | 减少 input |

---

**相关文档**
- [workflow.md](../modules/workflow.md)
- [workflow-nodes.md](../modules/workflow-nodes.md) — 22 节点
- [workflow-execution.md](../explanation/workflow-execution.md) — 执行机制
- [错误处理与重试](../explanation/error-retry-timeout.md)
- [可观测性](../explanation/observability.md) — trace_id

**维护者**:全栈架构师
**最近更新**:2026-08-06
