# 错误处理基础设施

> Lumen AI Platform 工作流节点的**统一错误处理 / 重试 / 超时**机制。
> M9 ship 的共享基础设施,所有 22 节点默认支持。

---

## 1. 三大配置

每个工作流节点都有 3 个错误相关配置:

| 字段 | 类型 | 默认值 | 含义 |
|------|------|--------|------|
| `error_strategy` | enum | `fail_branch` | 失败时怎么办 |
| `retry_config` | object | `{max_retries: 0, retry_interval: 1.0}` | 重试策略 |
| `timeout` | int | 60 | 单次执行超时 |

### 1.1 `error_strategy` 取值
- **`fail_branch`** (默认):失败抛 `NodeRunError`,当前分支终止
- **`default_value`**:失败用 `config.default_value` 回填输出,继续后续
- **`ignore`**:失败返回空输出,继续后续

### 1.2 `retry_config`
```json
{
  "max_retries": 3,              // 额外重试次数(不含首次;上限 10)
  "retry_interval": 1.0          // 基础间隔(秒),第 n 次重试等待 retry_interval * 2^n
}
```

### 1.3 `timeout`
- 单次执行(包括重试的每次)超时,默认 60 秒(`DEFAULT_TIMEOUT_SECONDS`)
- 节点 `config.timeout` 可覆盖
- 超时抛 `asyncio.TimeoutError`,计入失败并触发重试

---

## 2. 节点级 vs 工作流级

### 2.1 节点级
- 在节点的 `config` JSON 里设
- 例:LLM 节点 `error_strategy="ignore"` + `retry_config={max_retries: 3}`

### 2.2 工作流级(默认值)
- `workflows` 表没有错误处理默认字段(只有 `definition`)
- 所有错误参数都在节点 `config` 里

### 2.3 优先级
- 无工作流级默认,因此不存在"节点配置 > 工作流默认"的合并

---

## 3. 执行流程

```
节点 start
  │
  ▼
run_node_with_handling(instance, attempt=0)
  │   timeout = cfg.timeout or 60
  ▼
try:
  output = await asyncio.wait_for(instance._run(), timeout)
  return output
  │
  ├─ TimeoutError / Exception:
  │   if attempt < max_retries:
  │     sleep(retry_interval * 2^attempt)
  │     recurse(attempt + 1)
  │   else:
  │     handle_final_error(err)
```

### 3.1 `handle_final_error`
```python
def handle_final_error(instance, err):
    strategy = instance._data.error_strategy
    if strategy is None or strategy == "fail_branch":
        raise NodeRunError(err)
    if strategy == "default_value":
        return NodeRunResult(node_id=instance.node_id,
                             output_values=instance._data.default_value or {},
                             error=err)
    if strategy == "ignore":
        return NodeRunResult(node_id=instance.node_id,
                             output_values={}, error=err)
```

---

## 4. 退避算法

### 4.1 公式
- `delay = retry_interval * 2^attempt`(attempt 从 0 开始)
- 只支持这一种退避方式,没有 `none` / `fixed` 模式

### 4.2 示例
- `retry_interval=1`:
  - 第 1 次重试: 1 秒
  - 第 2 次重试: 2 秒
  - 第 3 次重试: 4 秒
  - 第 4 次重试: 8 秒

### 4.3 封顶
- 实现里没有 `max_delay` 字段
- 要限制总时长,调小 `max_retries`(上限 10)或调小 `timeout`

### 4.4 抖动
- 实现里没有随机抖动

---

## 5. UI 实现

### 5.1 配置面板
- 文件: `frontend/components/workflow/_base/error/{ErrorStrategyPicker,RetryConfigForm,TimeoutInput,AdvancedOptions}.tsx`
- 在每个节点的属性面板里展开"高级选项"

### 5.2 截图(伪 UI)
```
┌─ 错误处理 ─────────────────────┐
│ 错误策略:  [失败终止 ▼]        │
│                                │
│ 最大重试次数: [3]               │
│ 重试间隔:    [1] 秒             │
│                                │
│ 超时:        [60] 秒           │
└────────────────────────────────┘
```

### 5.3 测试
- 文件: `frontend/__tests__/workflow/_base/error/{ErrorStrategyPicker,RetryConfigForm,TimeoutInput}.test.tsx`
- 覆盖:默认值、修改、边界

---

## 6. 业务场景配置示例

### 6.1 LLM 节点(可重试)
```json
{
  "error_strategy": "ignore",
  "retry_config": {
    "max_retries": 3,
    "retry_interval": 1
  },
  "timeout": 60
}
```
理由:LLM 偶发超时,重试能恢复;失败不致命,继续后续

### 6.2 HTTP 节点(可 default_value)
```json
{
  "error_strategy": "default_value",
  "default_value": {"status": "down", "data": null},
  "retry_config": {"max_retries": 2, "retry_interval": 2},
  "timeout": 10
}
```
理由:HTTP 外部服务可能挂,失败用默认数据兜底

### 6.3 Code 节点(快速失败)
```json
{
  "error_strategy": "fail_branch",
  "retry_config": {"max_retries": 0},
  "timeout": 5
}
```
理由:代码错就错,不应重试浪费资源

### 6.4 KB 检索节点(容错)
```json
{
  "error_strategy": "ignore",
  "retry_config": {"max_retries": 2, "retry_interval": 1},
  "timeout": 15
}
```
理由:KB 失败不致命(只是没引用),重试 1 次

---

## 7. 错误传播

### 7.1 节点失败 vs 工作流失败
- 节点失败但 `error_strategy=default_value` / `ignore` → 工作流继续
- 节点失败且 `error_strategy=fail_branch` → 该分支终止,Run 标 `failed`

### 7.2 工作流 Run 状态
- `pending` → 已创建未跑
- `running` → 跑中
- `completed` → 全部节点完成(含 `default_value` / `ignore` 兜底)
- `failed` → 至少一个 `fail_branch` 失败
- `cancelled` → 用户取消

### 7.3 通知
- 工作流 Run 完成 → 通知
- 关键节点失败 → 通知(默认 LLM / HTTP 节点)

---

## 8. 与 Celery 重试的区别

### 8.1 Celery 重试
- 任务级重试
- 用于异步任务(process_document_task / image_generate / 等)
- 配置: `task.apply_async(retry=True, retry_policy={...})`

### 8.2 工作流节点重试
- 节点级重试
- 用于工作流内部
- 实时跑(非异步任务)

### 8.3 关系
- 工作流 Run 自己跑(同步),不依赖 Celery
- 节点内部可能调 Celery 任务(如 HTTP 触发异步任务),那 Celery 任务失败不直接触发节点重试
- 若要"等 Celery 任务完成 + 失败重试",用 `lumen_tasks` 的 `apply_async` + 轮询结果

---

## 9. 监控

### 9.1 关键指标
- 节点成功率(per type)
- 节点平均重试次数
- 节点平均耗时(P50 / P95)
- 工作流 Run 状态分布

### 9.2 看板
- 当前: `frontend/app/dashboard/logs` + 节点 BFS 日志
- 计划: 工作流统计页面

### 9.3 告警
- 节点失败率 > 10% → 通知
- 工作流 Run 长期 running(> 1 小时) → 通知

---

## 10. 测试

### 10.1 单元测试
- 文件: `backend/tests/unit/test_workflow_node_p2.py`(超时 / `error_strategy`);重试与退避覆盖见 `backend/tests/unit/test_retry.py`
- 覆盖:
  - 重试正确性
  - 退避算法
  - 各种 error_strategy
  - 超时

### 10.2 集成测试
- 该集成测试不存在(无法定位);错误场景的集成覆盖缺失,现有 `backend/tests/integration/test_workflow_run_e2e.py` 仅覆盖正常 Run 流程
- 因此"跑实际工作流执行器,模拟各种错误"目前无对应实现

### 10.3 前端测试
- 文件: `frontend/__tests__/workflow/_base/error/*.test.tsx`
- 覆盖 UI 交互

---

## 11. 排错

| 症状 | 原因 | 修法 |
|------|------|------|
| 节点一直重试不退出 | max_retries 设太大 | 改小 |
| 节点不重试 | retry_config.max_retries=0 | 改大 |
| 工作流挂死 | 节点 timeout 太大 + max_retries 大 | 调小 |
| 节点失败但工作流继续 | error_strategy=ignore / default_value | 按业务改 fail_branch |
| 节点 default_value 输出不对 | default_value 没设 | 配 JSON |
| 通知太多 | 所有节点都"通知失败" | 关键节点才通知 |

---

**维护者**:全栈架构师
**最近更新**:2026-08-06
