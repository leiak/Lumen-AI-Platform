# 工具调用(Tool Calling)

> Agent 怎么"调用工具"的?5 轮 tool loop 是怎么跑的?
> 文档解释 Lumen AI Platform 的工具调用机制,适合工程师扩展 / 排查。

---

## 1. 什么是 Tool Calling

LLM 不只能"聊天",还能"决定调用哪个函数"。这就是 **Tool Calling**(也叫 Function Calling):

```
用户: "今天北京天气怎么样?"
   │
   ▼
LLM: "我需要调 get_weather('北京')"
   │
   ▼
后端: 调 get_weather → "晴, 25°C"
   │
   ▼
LLM: "今天北京天气晴, 25°C"
```

LLM 不会真的"调函数",它返回结构化 `tool_calls` 列表,后端执行后把结果喂回 LLM。

---

## 2. Lumen 的工具注册

### 2.1 Tool 来源
Lumen 中"工具"有 3 种来源:

1. **内置工具**(代码定义)
   - `KnowledgeRetrievalTool` — 知识库 RAG
   - `HTTPRequestTool` — HTTP 请求
   - `CodeExecutionTool` — 跑 Python

2. **MCP 工具**(外部 server)
   - 通过 MCP 协议发现 + 调用
   - 见 [modules/mcp.md](../modules/mcp.md)

3. **技能 Tool**(租户注册)
   - 见 [modules/skill-market.md](../modules/skill-market.md)

### 2.2 工具 schema
每个工具暴露 OpenAI 兼容的 JSON Schema:

```json
{
  "type": "function",
  "function": {
    "name": "get_weather",
    "description": "查询指定城市的天气",
    "parameters": {
      "type": "object",
      "properties": {
        "city": {"type": "string", "description": "城市名"}
      },
      "required": ["city"]
    }
  }
}
```

### 2.3 关键代码
- 工具基类: `backend/lumen_services/skill_executors/base.py::BaseSkillExecutor`(`BaseTool` 来自 `langchain_core.tools`)
- LangChain 适配: `backend/lumen_services/skill_executors/`(各 Executor 的 `to_langchain_tool`)
- 工具注册表: `backend/lumen_services/skill_executors/registry.py`(`EXECUTOR_REGISTRY`);MCP 工具注册见 `backend/lumen_services/mcp_service.py::register_tool`

---

## 3. Tool Loop(默认 5 轮,可配)

### 3.1 流程图
```
messages = [user_msg]
   │
   ▼
for attempt in 1..AGENT_MAX_TOOL_ROUNDS:   # 默认 5
   │
   ▼
  LLM_call(messages, tools)
   │
   ▼
  response = LLM(messages, tools)
   │
   ▼
  if response.tool_calls:
     for tool_call in response.tool_calls:
        try:
           result = invoke_tool(tool_call)
           messages.append(tool_message(result))
        except Exception as e:
           messages.append(tool_message(error=str(e)))
     # 继续下一轮
  else:
     # 没 tool_call,完成
     return response.content
   │
   ▼
# 预算用完还没拿到 content → 优雅降级收尾(见 §3.3)
```

### 3.2 关键代码

> ⚠️ **别照着旧版文档另写一套循环**。工具循环只有一份,在
> `backend/lumen_services/chat_service.py` 里(`ChatService` 的工具分支,
> `if tools:` 那一段)。要改行为改那里,不要在 `agent_service.py` 里
> 再造一个。

```python
# lumen_services/chat_service.py(工具分支,示意)
if tools:
    chat_model = self.chat_model.bind_tools(tools)
    # 轮次预算 + 无进展检测 → 每种退出都带 stop_reason
    policy = stop_policy or StopPolicy.from_settings()
    controller = StopController(policy=policy)
    current_messages = list(messages)
    pve_validator = PveValidator() if settings.AGENT_PVE_ENABLED else None
    verifier = tool_verifier if tool_verifier is not None else self._build_verifier()
    ...
    while not controller.should_stop(...):
        response = chat_model.invoke(current_messages)
        if not response.tool_calls:
            return response.content
        messages.append(response)
        for tool_call in response.tool_calls:
            # 副作用工具先过 PVE(注入形状校验),高风险工具跑完再过
            # CRITIC(接地校验),不合格就不给模型看工具结果。
            result = self._execute_tool_call(...)
            messages.append(ToolMessage(content=tag_content(result, SOURCE_TOOL_OUTPUT),
                                       tool_call_id=tool_call.id))
```

两条**管线**别搞混:

| 管线 | 入口 | 有 tool loop? |
|------|------|---------------|
| **A** | `lumen_services/agent_service.py::AgentService.chat`<br>(`/agents/{id}/chat`、**团队图的 worker**) | ❌ 没有 —— 只做一次 `llm.invoke(messages)`。`tool_choice` 只解析出子集并打日志,不绑给模型 |
| **B** | `lumen_services/chat_service.py::ChatService`<br>(`/chat/stream`、widget) | ✅ 有 —— 上面那段循环 |

> 团队 run 的 worker 走管线 A,因此**目前不会真的调工具**。

### 3.3 轮次预算为什么是 5
- **够用**: 大多数真实场景 1~3 轮就够
- **不爆**: 5 轮 = 5 × LLM 成本,再高不可控
- **可配**: `settings.AGENT_MAX_TOOL_ROUNDS`(默认 5),
  另有 `settings.AGENT_NO_PROGRESS_ROUNDS`(默认 3)做"连续几轮工具调用
  完全一样就判空转"的提前收尾。
- **优雅降级**: 预算用满时不是硬截断 —— 再给模型一次机会(仍绑着工具)
  用已有信息收尾;模型只要工具不给文字时,再用未绑工具的模型兜一次。
  停止原因落在 `stop_reason`(`tool_budget_exhausted` / `no_progress` /
  `wants_more` / ...)。

> 旧文档写的 `Agent.tool_choice_max_iterations` **不存在** —— 轮次预算
> 是全局 setting,不是 per-agent 字段。

### 3.4 工具选择策略
- `auto`(默认):LLM 决定调不调
- `required`:必须调至少一个
- `none`:禁止调工具
- `specific`:必须调指定工具

---

## 4. 工具执行细节

### 4.1 输入
- LLM 返回 `tool_calls: [{name, args, id}]`
- `args` 是 JSON 字符串,Pydantic 校验

### 4.2 执行
- 后端从注册表找 `tool(name)`
- 调 `tool.ainvoke(args)`
- 返回 string(可被 LLM 读)

### 4.3 输出
- `ToolMessage(content=result, tool_call_id=tool_call.id)`
- 追加到 messages

### 4.4 异常处理
- 单个 tool 失败 → 错误信息作 tool message,继续
- 全部失败 → 5 轮后返回错误信息(LLM 决定怎么表达)

### 4.5 5 模块插桩
- 工具执行本身也走 LLMCallLog 包装(若工具内部调 LLM)
- 工具耗时 / 成功 / 失败都记录

---

## 5. 工具分类

### 5.1 知识库 RAG 工具
- 名称: `knowledge_retrieval`
- 参数: `{ kb_ids: [int], query: str, top_k: int }`
- 返回: `[{content, score, metadata}]`
- 用途: 让 Agent 自动选 KB 检索

### 5.2 HTTP 工具
- 名称: `http_request`
- 参数: `{ url, method, headers, body }`
- 返回: 响应 body
- 用途: 接 ERP / 业务 API

### 5.3 Code 执行工具
- 名称: `code_execution`
- 参数: `{ code: str, language: "python" }`
- 返回: stdout / 错误
- 用途: 跑计算 / 数据处理
- 安全: 沙箱(暂未实现,生产慎用)

### 5.4 MCP 工具
- 名称: `<mcp_server>__<tool_name>`
- 来源: 外部 MCP server
- 调用: 走 JSON-RPC

### 5.5 技能 Tool
- 名称: `<skill_name>`
- 来源: 租户注册的技能
- 调用: 走技能 adapter

---

## 6. 上下文管理

### 6.1 工具结果塞进 messages
```python
messages = [
    HumanMessage("今天北京天气?"),
    AIMessage(tool_calls=[{name: "get_weather", args: {city: "北京"}, id: "1"}]),
    ToolMessage(content="晴, 25°C", tool_call_id="1"),
    AIMessage("今天北京天气晴, 25°C"),
]
```

### 6.2 上下文爆炸风险
- 5 轮 × 3 tool = 15 个 tool message
- 每个 tool message 1~5 KB
- 上下文可能膨胀到 100+ KB → LLM 拒绝

### 6.3 现状:**没有总量预算**

> ⚠️ 这一节描述的是**待办**,不是现状。别照着"解决"三条去写代码。

当前**没有任何一处**按模型 context window 给整条 prompt 分配预算:

- 各段各有各的局部上限(召回记忆 4000 字符 / 单条 500 字符、
  core 块 2000 字符、KB top-3),但**没有把它们加起来**的总量约束。
- 管线 B 的历史消息是**全量**加载的(`lumen_api/v1/chat.py` 里
  `db.query(MessageModel)...all()`),没有任何截断 —— 长会话必然膨胀。
- 管线 A 有历史裁剪(`lumen_services/agents/memory.py::apply_memory_policy`),
  但裁的只是历史,其余各段仍然无预算。

补齐这条路:上下文账本(分段计量 + 降级计划)→ 按预算强制降级。
详见 [记忆系统](../modules/memory.md)。

---

## 7. 同一轮多个 tool

### 7.1 现状:**串行执行**

同一轮里 LLM 返回 N 个 tool_calls 时,当前是**逐个执行**的
(`chat_service.py` 里 `for tool_call in tool_calls:`),不是并发。

- 好处:顺序确定,日志 / SSE 事件 / `tool_step_index` 的编号都好对齐。
- 代价:N 个慢工具会串行累加延迟。

> 旧文档写的 `asyncio.gather` 并发执行**没有实现**。要改成并发,记得
> 同一轮的 SSE 事件顺序与 `tool_step_index` 编号规则。

### 7.2 关键代码
```python
for tool_call in tool_calls:
    tool_result, step = self._execute_tool_call(
        tool=tool, tool_name=tool_call.name, tool_args=tool_call.args,
        tool_call_id=tool_call.id,
        pve_validator=pve_validator, untrusted=untrusted,
    )
    messages.append(
        ToolMessage(content=tag_content(tool_result, SOURCE_TOOL_OUTPUT),
                    tool_call_id=tool_call.id)
    )
```

---

## 8. 调试与排错

### 8.1 看 LLM 决定调什么
- 路径: `frontend/app/dashboard/logs/llm-call-detail.tsx`
- 字段: `tool_calls` (JSON)
- 字段: `tool result` (返回)

### 8.2 工具失败
- LLMCallLog `success=False, error=...`
- 通知: 关键工具失败推送到通知中心

### 8.3 常见错误

| 症状 | 原因 | 修法 |
|------|------|------|
| LLM 不调工具 | tool_choice=none / 描述不清 | 改 tool_choice + 写好 description |
| LLM 反复调同一工具 | 结果不能解决 | 改 description 提示何时停止 |
| 工具超时 | 工具本身慢 | 调超时或加缓存 |
| 工具返回空 | 参数错 | 看 trace 里 LLM 的 args |
| 5 轮跑完没结果 | 工具链错 / LLM 不会用 | 看 prompt 模板 + tool description |

---

## 9. 扩展:新增工具

### 9.1 步骤
1. 在 `backend/lumen_services/skill_executors/` 下实现一个
   `BaseSkillExecutor` 子类(现有:`http.py` / `script.py` / `text2sql.py` /
   `knowledge_retrieval.py` / `prompt.py` / `tool.py`)
2. 在 `backend/lumen_services/skill_executors/registry.py` 注册到 `EXECUTOR_REGISTRY`
3. (可选) 在 executor 上声明 `metadata["side_effecting"]`(决定要不要过
   PVE 校验)与 `metadata["verifier_required"]`(决定要不要过 CRITIC 接地校验)
4. 写测试

> 旧文档写的 `lumen_tools/<your_tool>.py` + `lumen_tools/base.py::BaseTool`
> **不存在** —— `lumen_tools/` 里只有向量库 / rerank 相关的东西
> (`vector_store*.py` / `es_vector_store.py` / `rerank.py`)。
> 工具都在 `lumen_services/skill_executors/`。

### 9.2 示例
```python
# backend/lumen_services/skill_executors/my_tool.py
from pydantic import BaseModel, Field
from lumen_services.skill_executors.base import BaseSkillExecutor

class MyToolInput(BaseModel):
    query: str = Field(..., description="搜索关键词")

class MyToolExecutor(BaseSkillExecutor):
    # 声明破坏面:副作用工具会在执行前过 PVE 注入校验
    metadata = {"side_effecting": False}

    async def execute(self, query: str) -> str:
        # 你的逻辑
        result = await call_my_api(query)
        return json.dumps(result, ensure_ascii=False)
```

### 9.3 在 Agent 中使用
- 编辑 Agent → "允许使用的工具" → 勾选 "my_search"
- LLM 自动能用

---

## 10. 工具 vs 工作流节点

### 10.1 工具
- **轻量**: 1 次 LLM 调用
- **灵活**: LLM 决定调不调、调几次
- **适合**: 不确定的场景

### 10.2 工作流节点
- **重**: 显式编排
- **固定**: 设计时定好调用顺序
- **适合**: 确定的业务流程

### 10.3 怎么选
- "LLM 自己看着办" → 工具
- "我设计好流程" → 工作流
- 混用:工作流里有 Agent 节点,Agent 用工具

---

**维护者**:全栈架构师
**最近更新**:2026-12-17
