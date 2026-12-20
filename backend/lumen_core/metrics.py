"""Phase 0 Unit 5 4.3 (2026-09-02):Prometheus 指标定义 + /metrics 端点。
Phase 1 Group B B2b 4.6 (2026-09-04):SLO + 错误预算相关指标。

**指标体系**:

内置(由 prometheus_client 自动注册):
- ``process_cpu_seconds_total`` — CPU 时间累计
- ``process_resident_memory_bytes`` — RSS
- ``python_gc_*`` — GC 计数 / 耗时

HTTP(由 PrometheusMiddleware 自动记录):
- ``http_requests_total{method, path, status}`` — 请求计数
- ``http_request_duration_seconds{method, path}`` — 请求延迟直方图

Lumen 业务指标(各服务主动 .labels(...).inc() / .observe()):
- ``lumen_active_connections{type=mysql|redis|es|s3}`` — 活跃连接数
- ``lumen_rate_limit_rejections_total{endpoint}`` — 限流拒绝计数
- ``lumen_llm_calls_total{model, status}`` — LLM 调用计数(在 chat / agent service 里 .inc())
- ``lumen_llm_tokens_total{model, type=prompt|completion}`` — token 用量
- ``lumen_llm_ttfb_seconds{model}`` — LLM Time-To-First-Byte(chat streaming 首 chunk)
- ``lumen_embedding_calls_total{model, status}`` — embedding 调用计数
- ``lumen_embedding_duration_seconds{model, status}`` — embedding 调用耗时
- ``lumen_doc_processing_duration_seconds{status}`` — 文档处理耗时
- ``lumen_celery_tasks_total{queue, status}`` — celery 任务计数

M39 Team run(T1.17 2026-09-29,TeamRunner.stream 上线后主动 inc/observe):
- ``lumen_team_run_started_total{status}`` — Team run 启动计数(建 run 记录时打一次,status="running")
- ``lumen_team_run_finished_total{status}`` — Team run 终态计数(completed / errored / rejected)
- ``lumen_team_run_duration_seconds{status}`` — Team run 总耗时直方图
- ``lumen_team_run_interrupt_total{phase}`` — HiTL 中断计数(plan / result 阶段)
- ``lumen_team_checkpoint_write_seconds`` — LangGraph checkpoint 写入耗时
- ``lumen_postgres_health`` — PostgresSaver PG 健康(0=unhealthy,1=healthy)

SLO / 错误预算(由 lumen_core.slo_budget_calculator 30s tick 更新):
- ``lumen_slo_budget_remaining{slo}`` — 月度错误预算剩余 ratio(1.0 = 100%, 0 = 用完, 负 = 超支)
- ``lumen_slo_burn_rate_1h{slo}`` — 最近 1h 预算消耗速度(1.0 = 期望速率, >1 = 超速)

**SLO 命名空间**(slo_definitions.yaml 单一定义源):
- ``api_availability`` — API 5xx < 0.5%(99.5% 可用)
- ``api_latency`` — API P95 < 1s
- ``chat_ttfb`` — chat streaming TTFB P95 < 500ms
- ``doc_processing`` — 文档处理 P95 < 30s
- ``embedding_latency`` — embedding P95 < 200ms
- ``celery_success`` — celery 任务成功率 > 99%

**Endpoint**:``GET /metrics`` 返 Prometheus 文本格式(Content-Type:
text/plain; version=0.0.4; charset=utf-8),Prometheus scrape 用。

**Cardinality 防护**:
- path 用 starlette route template(``/users/{user_id}``)而非实际 URL
  (避免 ``/users/1`` / ``/users/2`` ... 无限 label 增长)
- high-cardinality 字段(trace_id / request_id / user_id)绝不进 label
- SLO label 限定 6 个固定值(roadmap 锁定),不会动态增长

**踩坑**:
- prometheus_client 默认 registry 是全局单例;测试时要 reset,避免
  跨测试污染 → 用 ``prometheus_client.REGISTRY`` 直接 clear
- Histogram bucket 选 [5ms, 10ms, 25ms, 50ms, 100ms, 250ms, 500ms, 1s,
  2.5s, 5s, 10s] 覆盖 chat streaming / doc upload / admin 等场景
- SLO Histogram bucket 选在目标 P95 阈值附近密布(embedding 200ms / chat
  TTFB 500ms),让 histogram_quantile() 在阈值附近有足够分辨率
"""
from __future__ import annotations

import logging
from typing import Optional

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

logger = logging.getLogger(__name__)


# ---- HTTP metrics (middleware 自动记录) ----


http_requests_total = Counter(
    "http_requests_total",
    "Total HTTP requests handled by FastAPI.",
    ["method", "path", "status"],
)

http_request_duration_seconds = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration in seconds.",
    ["method", "path"],
    buckets=(
        0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0,
    ),
)


# ---- Lumen 业务 metrics (服务主动 inc/observe) ----


lumen_active_connections = Gauge(
    "lumen_active_connections",
    "Active connections to external systems by type.",
    ["type"],  # mysql / redis / es / s3
)

lumen_rate_limit_rejections_total = Counter(
    "lumen_rate_limit_rejections_total",
    "Total rate limit rejections (HTTP 429 or 503).",
    ["endpoint"],  # 路由模板,不是具体 path
)

lumen_llm_calls_total = Counter(
    "lumen_llm_calls_total",
    "Total LLM model invocations.",
    ["model", "status"],  # status: success / error / timeout
)

# Phase 1 Group B B2b 4.6 (2026-09-04): LLM Time-To-First-Byte。
# chat streaming 第一个 chunk 到达耗时。SLO chat_ttfb:P95 < 500ms。
# bucket 在 500ms 附近密布。
lumen_llm_ttfb_seconds = Histogram(
    "lumen_llm_ttfb_seconds",
    "LLM Time-To-First-Byte for streaming responses (request -> first chunk).",
    ["model"],
    buckets=(0.025, 0.05, 0.1, 0.2, 0.5, 1.0, 2.5, 5.0, 10.0),
)

lumen_llm_tokens_total = Counter(
    "lumen_llm_tokens_total",
    "Total LLM tokens consumed.",
    ["model", "type"],  # type 取值:prompt / completion
)

lumen_embedding_calls_total = Counter(
    "lumen_embedding_calls_total",
    "Total embedding model invocations.",
    ["model", "status"],
)

# Phase 1 Group B B2b 4.6 (2026-09-04): Embedding 调用耗时。
# 用于 SLO embedding_latency:P95 < 200ms。bucket 在 200ms / 500ms 附近密布,
# 让 histogram_quantile() 在阈值附近有足够分辨率。
lumen_embedding_duration_seconds = Histogram(
    "lumen_embedding_duration_seconds",
    "Embedding call duration in seconds (sync embed_query + aembed_query).",
    ["model", "status"],  # success / error
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.5, 1.0, 2.5, 5.0),
)

lumen_doc_processing_duration_seconds = Histogram(
    "lumen_doc_processing_duration_seconds",
    "Document processing duration in seconds (parse + chunk + embed).",
    ["status"],  # success / error
    buckets=(0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0),
)

lumen_celery_tasks_total = Counter(
    "lumen_celery_tasks_total",
    "Total Celery task outcomes.",
    ["queue", "status"],  # status: success / error / retry
)


# Phase 1 Group B 2.4.5 (2026-09-04): Celery 各队列任务堆积深度 Gauge。
# 由 lumen_core.celery_queue_monitor 背景任务每 30s 跑 ``redis llen(queue)``
# 更新 —— Prometheus 不会自己数 Celery 队列长度,得 backend 主动上报。
# Grafana Overview 看板 + B2c Alertmanager ``lumen_celery_queue_depth_high``
# 告警共用。
lumen_celery_queue_depth = Gauge(
    "lumen_celery_queue_depth",
    "Number of pending tasks in a Celery queue (redis llen).",
    ["queue"],  # doc_parse / ppt_gen / eval_run / default
)


# Phase 1 Group A 2.3 (2026-09-03): 熔断器状态 Gauge。
# 每个 (breaker, state) label 对一个 0/1 值,只有当前态 = 1,其他 = 0。
# closed=0 / half_open=1 / open=2 是 state code 常量,在
# lumen_services.circuit_breaker.STATE_* 里定义。
lumen_circuit_breaker_state = Gauge(
    "lumen_circuit_breaker_state",
    "Circuit breaker state by name. closed/half_open/open labels, 1=current, 0=other.",
    ["breaker", "state"],
)


# Phase 1 Group B B2b 4.6 (2026-09-04): SLO 错误预算剩余。
# 月度滚动窗口,1.0 = 100% 预算剩余(完美),0.0 = 用完,负数 = 超支。
# 由 lumen_core.slo_budget_calculator 30s tick 更新(读本地
# prometheus_client REGISTRY + slo_definitions.yaml 算 6 个 SLO)。
#
# slo label 限定 6 个固定值:
# api_availability / api_latency / chat_ttfb /
# doc_processing / embedding_latency / celery_success
lumen_slo_budget_remaining = Gauge(
    "lumen_slo_budget_remaining",
    "Monthly SLO error budget remaining (1.0=full, 0=exhausted, negative=overspent).",
    ["slo"],
)

# Phase 1 Group B B2b 4.6 (2026-09-04): SLO 预算消耗速度(最近 1h)。
# 1.0 = 按预期速率消耗;> 1.0 = 超速(需要警觉);> 14.4 = 按 Google SRE
# workbook 经验,2h 内会用完月度预算,触发 P2 alert 的典型阈值。
lumen_slo_burn_rate_1h = Gauge(
    "lumen_slo_burn_rate_1h",
    "SLO error budget burn rate over last 1h (1.0=expected, >1=overpacing).",
    ["slo"],
)


# ---- M39 Team run metrics (T1.17 2026-09-29) ----


# M39 T1.17 (2026-09-29): Team run 启动计数。
#
# 2026-12-18 修语义(Backend Architect 评审 低-1):这个 counter 原来
# **只在终态打点** —— 名字叫 "started",实际数的是"跑到终态的 run"。
# 于是:还在跑的 run、还没被 stream 的 run 一个都不计,
# ``sum(lumen_team_run_started_total)`` 等于"终态数"而不是"启动数",
# 仪表盘上的 "started" 跟名字完全对不上。
#
# 现在拆成两个指标,各说各的:
#   - ``team_run_started_total{status="running"}`` —— run 记录建出来时打一次
#   - ``team_run_finished_total{status=<终态>}`` —— 到终态时打一次
#
# 终态 label 覆盖:completed / errored / rejected(未来加 cancelled 也只
# 多一行 label —— counter 不破坏历史时序,Prometheus sum/rate 查询依然
# 正确)。
team_run_started_total = Counter(
    "lumen_team_run_started_total",
    "Team runs started (incremented once, when the run record is created)",
    ["status"],
)

# 终态计数 —— 与上面的 started 配套。2026-12-18 新增(评审 低-1)。
team_run_finished_total = Counter(
    "lumen_team_run_finished_total",
    "Team runs that reached a terminal state, labeled by terminal status",
    ["status"],
)

# M39 T1.17 (2026-09-29): Team run 总耗时。bucket 在 30s / 60s / 120s
# 附近密布,符合 HiTL 中断 + 多 worker 并发典型耗时(30s~5min)。
# P95 用 histogram_quantile() 在大 bucket 段分辨率足够。
team_run_duration_seconds = Histogram(
    "lumen_team_run_duration_seconds",
    "Team run total duration in seconds",
    ["status"],
    buckets=(0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0),
)

# M39 T1.17 (2026-09-29): HiTL 中断计数。phase label 区分 plan vs
# result 阶段。Grafana 看板分阶段统计中断率,识别"用户在 plan 阶段
# 经常 reject"或"result 阶段经常 modify"等 UX 痛点。
team_run_interrupt_total = Counter(
    "lumen_team_run_interrupt_total",
    "Team run HiTL interrupts, labeled by phase",
    ["phase"],
)

# M39 T1.17 (2026-09-29): LangGraph checkpoint 写入耗时。
# PostgresSaver 内部多 INSERT(写 3 张表),单次 save 一般 5~50ms,
# bucket 在 100ms / 500ms 附近密布,异常尖刺(>2s)通常意味 PG 慢或
# ConnectionPool 耗尽 —— 触发 P1 alert。
team_checkpoint_write_seconds = Histogram(
    "lumen_team_checkpoint_write_seconds",
    "LangGraph checkpoint write latency",
    buckets=(0.01, 0.05, 0.1, 0.5, 1.0, 2.0, 5.0),
)

# M39 T1.17 (2026-09-29): PG 健康状态 Gauge。lumen_main lifespan
# 30s tick 更新(读 CheckpointerService.health() 结果)。
# Prometheus 抓的是 last value,值不变 = 上一帧 healthy。
# 0 → /ready 标 degraded,Alertmanager lumen_postgres_unhealthy 告警。
postgres_health = Gauge(
    "lumen_postgres_health",
    "1 = PG container healthy, 0 = unhealthy",
)

# ---- S0 上下文账本(2026-12-17 虚拟上下文方案) ----
#
# 「这一轮 prompt 到底被谁占满了」—— 之前完全看不到。
#
# 用 Histogram 而不是 Gauge:账本是**每次请求**的快照,Gauge 只能存
# "最后一次"的值,请求一多就丢历史;Histogram 能按段给出分位数,
# 才能回答"history 这段在 p95 里占多少"。
#
# label 只有 ``section``(固定 12 个取值 + "total")—— **不带 tenant_id**:
# 段名是低基数枚举,租户不是;把租户塞进 label 会让 series 数随租户数
# 线性膨胀,这是 Prometheus 指标的头号踩坑方式。租户维度靠
# ``llm_call_logs.context_ledger`` 落库后按 SQL 聚合。
lumen_context_tokens_approx = Histogram(
    "lumen_context_tokens_approx",
    "Approximate prompt tokens per LLM request, by context section "
    '(section="total" = the whole assembled prompt)',
    ["section"],
    buckets=(256, 512, 1024, 2048, 4096, 8192, 16384, 32768, 65536, 131072),
)
lumen_context_over_budget_total = Counter(
    "lumen_context_over_budget_total",
    "LLM requests whose assembled prompt exceeded the configured context budget",
)


# ---- S2 记忆写入护栏(2026-12-17 虚拟上下文方案) ----
#
# 「写进记忆的东西有没有毒」—— 之前完全看不到。
#
# label 全部是低基数枚举,不带 tenant_id(同 S0 的理由)。
# ``outcome`` ∈ allowed / warned / blocked;``reason`` 是命中的规则名。
lumen_memory_write_guard_total = Counter(
    "lumen_memory_write_guard_total",
    "Memory writes inspected by the write-side guardrail, by outcome "
    "(allowed / warned / blocked)",
    ["outcome"],
)
lumen_memory_write_blocked_total = Counter(
    "lumen_memory_write_blocked_total",
    "Memory writes refused by the write-side guardrail, by matched rule "
    "and writer identity",
    ["reason", "source"],
)


# ---- S3 记忆健康(2026-12-17 虚拟上下文方案) ----
#
# 「记忆还新鲜吗?还自相矛盾吗?召回得动吗?」—— 之前完全看不到。
#
# **全是计数器,不含比例** —— 比例用 PromQL 从计数器现算:
#   recall_hit_rate = rate(lumen_memory_recall_hits_total[5m])
#                    / rate(lumen_memory_recall_requests_total[5m])
#   rot_ratio       = rate(lumen_memory_stale_hits_total[5m])
#                    / rate(lumen_memory_recall_hits_total[5m])
#   conflict_rate   = rate(lumen_memory_conflict_slots_total[5m])
#                    / rate(lumen_memory_core_slots_total[5m])
#
# 为什么不直接暴露 ratio 指标:比率是**时间窗口**的量,而 Python 侧只能
# 看到"最近一次"的快照 —— 用 Gauge 存比率等于把一段时间的比率伪装成
# 一个瞬时值。计数器 + PromQL 是唯一诚实的口径。
#
# label 只有 ``block_type`` 一个低基数枚举,不带 tenant_id(同 S0/S2)。
lumen_memory_recall_requests_total = Counter(
    "lumen_memory_recall_requests_total",
    "Memory recall attempts (one per context assembly that searched at "
    "least one scope)",
)
# 知识库检索结果分布(2026-12-19 事故后加)。
#
# label ``outcome``:
#   - ``ok``     —— 检索到至少一个片段(每轮一次);
#   - ``empty``  —— 检索正常但没命中(每轮一次);
#   - ``failed`` —— 一个片段都没拿到,且有 KB 失败(每轮一次);
#   - ``timeout`` —— 单个 KB 超时(每个超时的 KB 一次);
#   - ``error``   —— 单个 KB 异常(每个出错的 KB 一次)。
#
# ``timeout`` / ``error`` 是**按 KB** 计,其余按**每轮**计 —— 一个
# 口径混用会算错比例,看板要用 ``sum(rate(...{outcome=~"timeout|error"}))
# / rate(...{outcome=~"ok|empty|failed"})``。
lumen_kb_retrieval_total = Counter(
    "lumen_kb_retrieval_total",
    "Agent KB retrieval outcomes (outcome=ok|empty|failed|timeout|error)",
    ["outcome"],
)
lumen_memory_recall_hits_total = Counter(
    "lumen_memory_recall_hits_total",
    "Memory blocks recalled and injected into the prompt",
)
lumen_memory_recall_hit_count = Histogram(
    "lumen_memory_recall_hit_count",
    "Recalled memory blocks per recall attempt",
    buckets=(0, 1, 2, 3, 5, 8, 13, 21),
)
lumen_memory_core_slots_total = Counter(
    "lumen_memory_core_slots_total",
    "Active core memory slots observed (one increment per slot per "
    "assembly)",
)
lumen_memory_conflict_slots_total = Counter(
    "lumen_memory_conflict_slots_total",
    "Active core memory slots whose value was rewritten at least once "
    "(version > 1)",
)
lumen_memory_stale_hits_total = Counter(
    "lumen_memory_stale_hits_total",
    "Recalled memory blocks older than the staleness threshold, by block type",
    ["block_type"],
)


# ---- S5 上下文预算强制降级(2026-12-18 虚拟上下文方案) ----
#
# 「超预算之后到底降了什么」—— 降级执行了才知道有没有用。
#
# label 是两个低基数枚举:
#   ``section`` —— 被降的段(history / recalled_memory / kb / lessons / ...);
#   ``action``  —— 动作(summarize / drop_tail / reduce_top_k / collapse /
#                  drop_all)。
# **不带 tenant_id**(同 S0/S2/S3 的理由:租户维度靠 llm_call_logs 落库聚合)。
lumen_context_degradation_total = Counter(
    "lumen_context_degradation_total",
    "Context degradation steps actually applied, by section and action",
    ["section", "action"],
)
lumen_context_degraded_tokens = Histogram(
    "lumen_context_degraded_tokens",
    "Approximate prompt tokens reclaimed by context degradation, per request",
    buckets=(0, 64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384),
)


# ---- /metrics 端点 helper ----


def render_metrics() -> tuple[bytes, str]:
    """返 Prometheus text format 文本 + Content-Type。

    用法:
        @app.get("/metrics", include_in_schema=False)
        async def metrics():
            body, content_type = render_metrics()
            return Response(content=body, media_type=content_type)
    """
    return generate_latest(), CONTENT_TYPE_LATEST


def get_metric_value(
    metric_name: str,
    labels: Optional[dict] = None,
) -> Optional[float]:
    """查询某个 counter / gauge / histogram 的当前值(测试 / debug 用)。

    Args:
        metric_name: e.g. ``http_requests_total``
        labels: e.g. ``{"method": "GET", "path": "/health", "status": "200"}``

    Returns:
        float 值。无匹配返 None(不是 0 — 0 表示真的为 0,None 表示 metric 不存在)。
    """
    from prometheus_client import REGISTRY

    labels = labels or {}
    try:
        for fam in REGISTRY.collect():
            for sample in fam.samples:
                if sample.name == metric_name:
                    sample_labels = sample.labels
                    if all(sample_labels.get(k) == v for k, v in labels.items()):
                        return sample.value
    except Exception as e:  # noqa: BLE001
        logger.warning("get_metric_value(%s) failed: %s", metric_name, e)
    return None


# ---- 测试 helpers ----


def reset_metrics_for_test() -> None:
    """重置所有 lumen 自定义 metric 的 sample 数据(测试间隔离用)。

    实现:遍历本模块定义的 Counter / Gauge / Histogram,清空它们内部
    ``_metrics`` dict —— 即所有 (label_values → sample) 映射,但保留
    metric 在 REGISTRY 中的注册。下次 ``.labels(...).inc()`` 重新创建 sample。

    **为什么不清空 platform / process / gc collector**:那些是
    prometheus_client 自动注册的内置 metric,跟 lumen 业务无关,留着
    不影响测试断言(测试只查 lumen 命名空间的 metric)。

    pytest fixture 推荐:
        @pytest.fixture(autouse=True)
        def _reset_metrics():
            yield
            reset_metrics_for_test()
    """
    # 本模块所有 metric instance(模块加载时已 register 到全局 REGISTRY)
    _LUMEN_METRICS = (
        http_requests_total,
        http_request_duration_seconds,
        lumen_active_connections,
        lumen_rate_limit_rejections_total,
        lumen_llm_calls_total,
        lumen_llm_tokens_total,
        lumen_llm_ttfb_seconds,
        lumen_embedding_calls_total,
        lumen_embedding_duration_seconds,
        lumen_doc_processing_duration_seconds,
        lumen_celery_tasks_total,
        lumen_circuit_breaker_state,
        lumen_celery_queue_depth,
        lumen_slo_budget_remaining,
        lumen_slo_burn_rate_1h,
        # M39 T1.17 (2026-09-29): Team run 监控 5 件套,测试间
        # 隔离也走同一个 reset 路径,避免 sample 串。
        team_run_started_total,
        team_run_finished_total,
        team_run_duration_seconds,
        team_run_interrupt_total,
        team_checkpoint_write_seconds,
        postgres_health,
        # S0 上下文账本(2026-12-17)
        lumen_context_tokens_approx,
        lumen_context_over_budget_total,
        # S2 记忆写入护栏(2026-12-17)
        lumen_memory_write_guard_total,
        lumen_memory_write_blocked_total,
        # S3 记忆健康(2026-12-17)
        lumen_memory_recall_requests_total,
        lumen_kb_retrieval_total,
        lumen_memory_recall_hits_total,
        lumen_memory_recall_hit_count,
        lumen_memory_core_slots_total,
        lumen_memory_conflict_slots_total,
        lumen_memory_stale_hits_total,
        # S5 上下文预算强制降级(2026-12-18)
        lumen_context_degradation_total,
        lumen_context_degraded_tokens,
    )
    for metric in _LUMEN_METRICS:
        try:
            # Counter / Gauge / Histogram 都继承 MetricWrapperBase,
            # 内部 _metrics dict 存 label_values → 子 metric 实例。
            # 清空它等价于"丢掉所有 sample,保留 metric 声明"。
            metric._metrics.clear()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


__all__ = [
    "http_requests_total",
    "http_request_duration_seconds",
    "lumen_active_connections",
    "lumen_rate_limit_rejections_total",
    "lumen_llm_calls_total",
    "lumen_llm_tokens_total",
    "lumen_llm_ttfb_seconds",
    "lumen_embedding_calls_total",
    "lumen_embedding_duration_seconds",
    "lumen_doc_processing_duration_seconds",
    "lumen_celery_tasks_total",
    "lumen_circuit_breaker_state",
    "lumen_celery_queue_depth",
    "lumen_slo_budget_remaining",
    "lumen_slo_burn_rate_1h",
    # M39 T1.17 (2026-09-29)
    "team_run_started_total",
    "team_run_finished_total",
    "team_run_duration_seconds",
    "team_run_interrupt_total",
    "team_checkpoint_write_seconds",
    "postgres_health",
    # S0 上下文账本(2026-12-17)
    "lumen_context_tokens_approx",
    "lumen_context_over_budget_total",
    # S2 记忆写入护栏(2026-12-17)
    "lumen_memory_write_guard_total",
    "lumen_memory_write_blocked_total",
    # S3 记忆健康(2026-12-17)
    "lumen_memory_recall_requests_total",
    "lumen_kb_retrieval_total",
    "lumen_memory_recall_hits_total",
    "lumen_memory_recall_hit_count",
    "lumen_memory_core_slots_total",
    "lumen_memory_conflict_slots_total",
    "lumen_memory_stale_hits_total",
    "lumen_context_degradation_total",
    "lumen_context_degraded_tokens",
    "render_metrics",
    "get_metric_value",
    "reset_metrics_for_test",
]