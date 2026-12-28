import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Optional

from dotenv import load_dotenv

# 加载 backend/.env 到 os.environ,确保 lumen_services.storage 等用
# os.getenv 直接读 STORAGE_BACKEND / S3_* / DATABASE_URL 等模块能拿到值
# (Settings(BaseSettings, env_file=".env") 自己 parse .env 但不会 publish
# 到 os.environ;不显式 load_dotenv 的话改 .env 必须手动 export 才能生效)。
# 依赖 uvicorn 启动时 cwd 是 backend/(本仓库 dev 启动惯例)。
load_dotenv()

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from lumen_core.checkpointer import CheckpointerService  # M39 T1.4: LangGraph checkpoint singleton
from lumen_core.config import settings
from lumen_core.dynamic_cors import DynamicCORSMiddleware
from lumen_api.middleware.trace_id import TraceIdMiddleware  # Phase 0 Unit 5 4.2
from lumen_api.middleware.rate_limit import RateLimitMiddleware  # Phase 1 Group A 2.1
from lumen_api.middleware.prometheus import PrometheusMiddleware  # Phase 0 Unit 5 4.3
from lumen_api.deprecation import DeprecationHeadersMiddleware  # 2.1 A.1
from lumen_api.v1 import router as v1_router

# Import all models to ensure they are registered with SQLAlchemy Base before create_tables()
# IMPORTANT: Tenant must be imported first because other models have relationships to it
from lumen_models.tenant import Tenant  # noqa: F401
from lumen_models.agent import Agent, AgentTool, AgentKnowledgeBase  # noqa: F401
from lumen_models.agent_team import AgentTeam, AgentTeamMember, AgentTeamRoute  # noqa: F401  # Multi-agent team
from lumen_models.agent_team_run import AgentRun  # noqa: F401  # M39 T1.5/T1.7: AgentRun Table must register before chat.py so Conversation.last_run_id / Message.run_id FK strings resolve at query compile time. T1.6 used to be a workaround import inside chat.py:9; T1.7 moved it here to match the import-order pattern.
from lumen_models.external_app import ExternalApp, ExternalVisitor  # noqa: F401  # Must come before chat.py so FK refs resolve
from lumen_models.chat import Conversation, Message  # noqa: F401
from lumen_models.content import ContentItem, ContentArtifact  # noqa: F401  # M1: content-object aggregate root
from lumen_models.knowledge import KnowledgeBase, Document, DocumentChunk  # noqa: F401
from lumen_models.knowledge import FAQEntry  # noqa: F401  # M31
from lumen_models.memory import ConversationMemory, GlobalMemory  # noqa: F401  # New memory models
from lumen_models.model_config import ModelConfig  # noqa: F401
from lumen_models.nlp_training import NLPTrainingClassification, NLPAnnotation, NLPQA  # noqa: F401
from lumen_models.settings import SystemSettings as Settings, SecuritySettings  # noqa: F401
from lumen_models.skill import Skill  # noqa: F401
from lumen_models.user import User  # noqa: F401
from lumen_models.vision_training import VisionClassification, VisionImage  # noqa: F401
from lumen_models.workflow import Workflow, WorkflowRun, WorkflowSchedule, WorkflowVersion  # noqa: F401  # M30b 2.0: 版本表注册到 Base.metadata
from lumen_models.workflow_template import WorkflowTemplate  # noqa: F401
from lumen_models.mcp import MCPServer, MCPTool, MCPToolExecution  # noqa: F401  # MCP models
from lumen_models.skill_marketplace import SkillMarketplace, InstalledSkill  # noqa: F401  # Skill marketplace models
from lumen_models.notification import Notification  # noqa: F401  # In-app notification model
from lumen_models.image_generation import GeneratedImage  # noqa: F401  # M22: image generation
from lumen_models.tts import GeneratedAudio  # noqa: F401  # M35: TTS
from lumen_models.subtitle import Subtitle  # noqa: F401  # M35: subtitle
from lumen_models.playbook import Playbook  # noqa: F401  # M35: playbook
from lumen_models.stock_asset import StockAsset  # noqa: F401  # M36.2.1: stock footage library
from lumen_models.stock_music import StockMusic  # noqa: F401  # M36.2.2: stock background music library
from lumen_models.eval_dataset import EvalDataset, EvalDatasetItem  # noqa: F401  # M37.1: RAG 评测集
from lumen_models.eval_run import EvalRun, EvalRunResult  # noqa: F401  # M37.2: 评测运行器
from lumen_models.wx_publisher import (  # M32: 公众号助手
    WxAccount,  # noqa: F401
    WxTemplate,  # noqa: F401
    WxDraft,  # noqa: F401
    WxDraftSection,  # noqa: F401
    WxMaterial,  # noqa: F401
    WxPublishRecord,  # noqa: F401
)
from lumen_models.customer import (  # M33: 客户管理(CRM)
    Customer,  # noqa: F401
    CustomerFollowUp,  # noqa: F401
    CustomerFieldDefinition,  # noqa: F401
)
from lumen_models.text2sql import (  # M33: 智能问数(Text2SQL)
    Text2SqlDataSource,  # noqa: F401
    Text2SqlQuery,  # noqa: F401
)
from lumen_models.system_config import SystemConfig  # noqa: F401  # M34: 平台 KV 配置
from lumen_models.llm_call_log import LLMCallLog  # noqa: F401  # M26: LLM call observability
from lumen_models.embedding_call_log import EmbeddingCallLog  # noqa: F401  # M27: Embedding call observability
from lumen_models.agent_run import AgentRunRecord, AgentStepRecord  # noqa: F401  # P0-2: agent_runs / agent_steps 表注册(单智能体回合记录)
from lumen_services.logging_service import AuditLog, OperationLog, QueryLog  # noqa: F401  # Logging models
from lumen_models.workspace import Workspace, DocumentFolder  # noqa: F401  # M38.2: 注册 workspaces / document_folders 表到 Base.metadata,否则 knowledge_bases.workspace_id 和 documents.folder_id FK 无法解析(M38.2 ship 漏项,2026-08-27 回归补)
from lumen_models.workspace_member_permission import WorkspaceMemberPermission  # noqa: F401  # M38.2.x v2: workspace RBAC grants
from lumen_models.multimodal_embedding_config import MultimodalEmbeddingConfig  # noqa: F401  # M38.4: multimodal embedding configs 表注册
from lumen_models.image_asset import ImageAsset  # noqa: F401  # M38.4: image_assets 表注册
from lumen_models.failed_task import FailedTask  # noqa: F401  # Phase 1 Group A 1.5 (2026-09-03): failed_tasks DLQ 表注册

app = FastAPI(
    title=settings.APP_NAME,
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc"
)

# Phase 1 Group B 2.4.4 (2026-09-04): OpenTelemetry SDK + FastAPI 自动 instrumentation。
# 模块级(不是 lifespan)原因:FastAPIInstrumentor.instrument_app(app) 必须在
# TracerProvider 设置之后才能拿到正确 tracer;两件事绑定在一起最干净。
# setup_tracing() 本身幂等(模块级 _initialized 守门),多次调用无副作用。
# OTEL_EXPORTER=none / off → noop,不污染 dev / pytest 输出。
#
# httpx 自动 instrumentation 也在 setup_tracing() 内部完成(HTTPXClientInstrumentor
# 是模块级 patch,无需 app 引用)。SQLAlchemy / Celery 自动 instrumentation
# 留 Day 2(跟 engine 创建顺序 / Celery worker_init 信号耦合)。
from lumen_core.otel import setup_tracing
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

if setup_tracing(
    service_name=settings.OTEL_SERVICE_NAME,
    deployment_environment=settings.DEPLOYMENT_ENV,
):
    # 只在 setup_tracing 真初始化了 TracerProvider 时才 instrument app;
    # OTEL_EXPORTER=none 时不挂中间件,免得 FastAPIInstrumentor 报"NoOp tracer"
    # warning + 0 收益开销。
    FastAPIInstrumentor.instrument_app(app)
    # Phase 1 Group B 4.4 Day 5 (2026-09-06): atexit 双保险 OTel flush。
    # lifespan shutdown 已 force_flush(见 _shutdown_cleanup),但 SIGKILL
    # (taskkill /F) / OOM 时 lifespan 根本不跑 —— 最后一批 span 必丢。
    # atexit 在 Python 正常 interpreter exit 时触发(SIGTERM 走 graceful
    # shutdown,atexit 仍触发;SIGKILL 跳过 atexit,但那场景任何机制都救不了)。
    # force_flush 再兜底一次,3s timeout(短一点:atexit 阶段进程在退出,
    # 不能阻塞太久)。
    #
    # 跳过 console exporter:console 写 stdout,pytest / uvicorn --reload 关闭
    # 子进程时 sys.stdout 已 close,force_flush 内部 OTel SDK logger.exception
    # 写 stderr 又失败,污染 pytest 退出日志。OTLP exporter 走网络 I/O,
    # 不依赖 stdio,保留 atexit 价值。
    _otel_exporter = (os.getenv("OTEL_EXPORTER") or "console").strip().lower()
    if _otel_exporter not in ("none", "off", "", "noop", "disabled", "console"):
        import atexit as _otel_atexit
        from lumen_core.otel import force_flush as _otel_force_flush

        def _otel_atexit_flush() -> None:
            """atexit 兜底 flush:进程退出前最后 push 一次 OTel buffered span
            + metric + log。

            Phase 1 Group B 4.4 Day 6 (2026-09-06):Day 6 起 ``otel.force_flush``
            内部已串联 metric flush(SpanObserverMetricExporter → MeterProvider
            reader 走同一 flush 路径),这里一次调用同时推 span + metric。

            Phase 1 Group B 4.4 Day 7 (2026-09-06):Day 7 起 ``otel.force_flush``
            又串联 log flush(``lumen_core.otel_logs.force_flush`` 走
            LoggerProvider + BatchLogRecordProcessor 同路径),所以同一次调用
            同时推 span + metric + log。OTel log signal 默认 disabled
            (``OTEL_LOG_EXPORTER`` 空),运维未开时内部 no-op,不影响主路径。

            force_flush 内部已 swallow 异常 + 返 bool,这里不用 try/except 包。
            """
            _otel_force_flush(timeout_millis=3000)

        _otel_atexit.register(_otel_atexit_flush)

# Phase 0 Unit 2 (2026-09-02):启动期标志。
# K8s readiness / startup probe 用,/startup 返 503 表示 uvicorn 进程在
# 跑但 startup_event 还没跑完(40+ ensure_* 迁移 + scheduler 启动),
# 等所有 migration 完成才 flip True。Phase 0 dev 用不上,但跟
# /live / /ready 一起 ship 免得后续 K8s 迁移再补。
_startup_complete: bool = False

# EXTERNAL_JWT_SECRET / SECRET_KEY / WX_PUBLISHER_FERNET_KEY 等
# SECRET/KEY/TOKEN 字段的 dev placeholder 守门统一在
# ``lumen_core.config.Settings._check_secret_hygiene`` (model_validator,
# DEBUG=True 仅 WARN / DEBUG=False 抛 ValueError 拒绝启动)。
# 历史上一段独立的 EXTERNAL_JWT_SECRET 硬编码守门挪走后这里只剩
# celery_app 预加载,见 ``tests/unit/test_external_jwt_secret_validation.py``
# 锁住的 invariant 仍然有效 (默认值以 sentinel 开头 + DEBUG=True)。

# Preload celery_app to break the celery_app <-> document_tasks
# circular import. celery_app.py:31 does
# `from lumen_tasks.document_tasks import process_document_task` at module
# bottom (to register the task), and document_tasks.py:5 does
# `from lumen_tasks.celery_app import celery_app` at module top (to use
# @celery_app.task). Together they form a cycle that only resolves
# when celery_app is loaded FIRST — at that point the partial
# celery_app module already exposes the `celery_app` Celery instance
# (line 5) so document_tasks:5's import succeeds. Without this preload,
# the FIRST endpoint call that lazy-imports `process_document_task`
# after a fresh uvicorn start hits the cycle and returns 500.
# Bug reproduced 2026-06-08 on POST
# /api/v1/knowledge/documents/22/rechunk (knowledge.py:527). The
# same workaround is already applied in tests/unit/conftest.py for
# the test environment.
#
# NOTE: `import lumen_X` REBINDS the local `app` name to the `app`
# package module (verified — this file's `app = FastAPI(...)` would
# get clobbered and the subsequent `app.add_middleware(...)` would
# raise AttributeError). Use `as _celery_preload` (or `from
# app.tasks import celery_app`) to load the submodule WITHOUT
# shadowing the local FastAPI instance bound to `app`.
import lumen_tasks.celery_app as _celery_preload  # noqa: F401,E402

# Dynamic CORS — static origins for the internal dashboard + DB-driven
# origins for the embeddable widget (60s cache; cache.invalidate() on admin
# edit flushes immediately). Replaces the hardcoded CORSMiddleware.
app.add_middleware(
    DynamicCORSMiddleware,
    static_origins=[
        "http://localhost:11334",
        "http://127.0.0.1:11334",
        # 生产前端(11336,next build + next start)—— 浏览器从 :11336 发起的
        # 跨域请求 origin 是 http://localhost:11336,不在白名单里会被
        # middleware 直接放行给 app(无 ACAO 头)→ 浏览器判 CORS 失败。
        "http://localhost:11336",
        "http://127.0.0.1:11336",
    ],
    cache_ttl_seconds=60,
)
# 2.1 A.1 (2026-09-08): RFC 8594 Sunset / Deprecation / Link header
# 中间件 —— 加在 CORS 之后(让 401/403/404/429 等所有 response 都被覆盖),
# 在 TraceId 之前(Sunset header 写入与 trace_id 正交,顺序无关,但放外层
# 让 response 阶段最先拿到 deprecation 信息,便于将来加 Prometheus
# metrics 维度)。
#
# 设计要点:
#   1. middleware 是主要 delivery channel —— FastAPI 在 path function
#      抛 HTTPException 时会丢弃 router-level Depends 的 response
#      headers 注入,只有外层 middleware 能在 final response 上写 header。
#   2. ``DEPRECATED_ENDPOINTS`` registry 是 single source of truth,Phase 6
#      A.3 (2027-01-31 Sunset fire) 改 1 行 date + 删 entry 即完成切换。
#   3. registry 已预登记 5 个 Phase 6 endpoint —— 那些 endpoint 的
#      handler 上线后(不需要改 router)middleware 自动发 Sunset header。
app.add_middleware(DeprecationHeadersMiddleware)
# Phase 0 Unit 5 4.2 (2026-09-02):trace_id 全链路贯通。
# 必须**最外层**(最后 add_middleware,FIFO),让所有下游 middleware / endpoint
# / log / httpx 调用 / DB writer 都能从 contextvar 读到 trace_id。
# 优先级低于 CORS(放 CORS 后) — 因为浏览器 OPTIONS 预检没 trace_id,
# CORS 失败不应该挡 trace_id 注入。
app.add_middleware(
    TraceIdMiddleware,
)
# Phase 1 Group A 2.1 (2026-09-03): 全局限流 middleware。
# 紧贴 TraceId(同 contextvar 上下文),policy dict 覆盖关键高频路径
# (/auth/login, /chat, /knowledge/upload, /videos/compose 等)。
# Redis 挂走 fail-closed 503(Phase 0 行为保留);超限 429 + Retry-After。
# 顺序: TraceId → RateLimit → Prometheus — 限流挡无效流量,但保留 metrics
# 记录 429 / 503(让 Prometheus scrape 看得到限流事件)。
app.add_middleware(RateLimitMiddleware)
# Phase 0 Unit 5 4.3 (2026-09-02):Prometheus HTTP metrics 中间件。
# 紧贴 TraceIdMiddleware(同 contextvar 上下文),记录每个请求的
# counter + duration histogram。/metrics 端点本身**也被**记录(spec 注释
# 明确:不 skip —— 否则 scrape 自身不计入总请求数,debug 时困惑)。
# path label 用 route template(/users/{user_id})而非实际 URL,防
# cardinality 爆炸。
app.add_middleware(
    PrometheusMiddleware,
)

# Create tables on startup
def _should_run_scheduler_for_worker() -> bool:
    """Phase 1 Group A 1.1 (2026-09-03): scheduler 启动守门。

    决策:
    - RUN_SCHEDULER=false → 强制不启
    - RUN_SCHEDULER=true  → 强制启(单 worker 调试用)
    - RUN_SCHEDULER=auto(默认)→ 仅 WORKER_RANK=0 才启

    返回 bool:True = 这个 worker 应该启 scheduler。
    抽成 helper 是为了单测覆盖(整 lifespan 太重 —— 40+ ensure_* + DB 迁移)。
    """
    run_mode = os.getenv("RUN_SCHEDULER", "auto").lower()
    if run_mode == "false":
        return False
    if run_mode == "true":
        return True
    # auto:仅 worker 0 启
    try:
        worker_rank = int(os.getenv("WORKER_RANK", "0"))
    except ValueError:
        worker_rank = 0
    return worker_rank == 0


@dataclass
class LifespanState:
    """lifespan 期间持有的资源句柄 — startup 创建,shutdown 关闭。

    集中 dataclass 替代之前散传的 ``*args``(Phase 1 Group A 1.1
    早期 ``_shutdown_cleanup(started_scheduler, task1, event1, task2, event2)``
    模式)。新增后台 task 时只需在 ``LifespanState`` 加一行 + ``_start_*``
    创建 / ``_shutdown`` 关闭各加一段,``_lifespan`` 顶层不变。

    Why this dataclass exists(nitpick 2026-10-04 F3 / 系统性 4):
    原 lifespan 一个 function 塞 startup + shutdown 全部逻辑,280 行没人
    能一眼看清。新加后台 task 时容易漏写 finally 块清理 → task 在
    Redis 连接 close 后还 tick → ConnectionError 噪音。集中到 dataclass
    后,所有须关闭的资源都列在 LifespanState 字段,review 扫一眼就齐。
    """
    should_run_scheduler: bool
    celery_queue_monitor_task: Optional["asyncio.Task"] = None
    celery_queue_monitor_shutdown: Optional["asyncio.Event"] = None
    slo_budget_calculator_task: Optional["asyncio.Task"] = None
    slo_budget_calculator_shutdown: Optional["asyncio.Event"] = None
    checkpointer_health_task: Optional["asyncio.Task"] = None
    checkpointer_health_shutdown: Optional["asyncio.Event"] = None
    run_reaper_task: Optional["asyncio.Task"] = None
    run_reaper_shutdown: Optional["asyncio.Event"] = None


async def _shutdown(state: LifespanState) -> None:
    """lifespan shutdown 清理逻辑(从 ``_shutdown_cleanup`` 改名而来)。

    原 ``_shutdown_cleanup(started_scheduler, *tasks, *events)`` 模式 2026-09
    起被 ``tests/unit/test_health_endpoints.py:606,624`` 直调 —— 老单测
    不能破,所以保留 ``_shutdown_cleanup`` 作为 shim delegate 到本函数,
    新代码统一走 ``_shutdown(LifespanState(...))``。

    顺序很关键(nitpick 2026-10-04 F3):
      1. scheduler.stop(关 APScheduler 后台 cron job)
      2. celery_queue_monitor Event + wait_for + cancel(优雅退出后台 task)
      3. slo_budget_calculator Event + wait_for + cancel(同上)
      4. OTel force_flush(span + metric + log 一次性推 collector)
      5. CheckpointerService.close(关 LangGraph PG ConnectionPool)
      6. engine.dispose(关 SQLAlchemy 连接池,防 taskkill 留 MySQL MDL 孤儿)
    """
    if state.should_run_scheduler:
        try:
            from lumen_services.workflow_scheduler import get_scheduler_service
            get_scheduler_service().stop()
        except Exception as e:  # noqa: BLE001
            import logging as _shutdown_logger
            _shutdown_logger.getLogger(__name__).warning(
                "scheduler stop failed: %s", e,
            )
    # Phase 1 Group B 2.4.5 (2026-09-04):celery_queue_monitor 优雅退出。
    # set Event 让 loop 退出 wait_for,最多等 5s,超时则 cancel —— 避免
    # 后台 task 在 Redis connection 已 close 后还在 tick 抛 ConnectionError。
    if state.celery_queue_monitor_task is not None and state.celery_queue_monitor_shutdown is not None:
        state.celery_queue_monitor_shutdown.set()
        try:
            await asyncio.wait_for(state.celery_queue_monitor_task, timeout=5.0)
        except asyncio.TimeoutError:
            state.celery_queue_monitor_task.cancel()
            import logging as _shutdown_logger
            _shutdown_logger.getLogger(__name__).warning(
                "celery_queue_monitor didn't exit in 5s; cancelled"
            )
        except Exception as e:  # noqa: BLE001
            import logging as _shutdown_logger
            _shutdown_logger.getLogger(__name__).warning(
                "celery_queue_monitor shutdown error: %s", e,
            )
    # Phase 1 Group B B2b 4.6 (2026-09-04):slo_budget_calculator 优雅退出。
    # 同 celery_queue_monitor 套路 —— Event + wait_for 5s + cancel。
    if state.slo_budget_calculator_task is not None and state.slo_budget_calculator_shutdown is not None:
        state.slo_budget_calculator_shutdown.set()
        try:
            await asyncio.wait_for(state.slo_budget_calculator_task, timeout=5.0)
        except asyncio.TimeoutError:
            state.slo_budget_calculator_task.cancel()
            import logging as _shutdown_logger
            _shutdown_logger.getLogger(__name__).warning(
                "slo_budget_calculator didn't exit in 5s; cancelled"
            )
        except Exception as e:  # noqa: BLE001
            import logging as _shutdown_logger
            _shutdown_logger.getLogger(__name__).warning(
                "slo_budget_calculator shutdown error: %s", e,
            )
    # M39 T1.17 (2026-12-13):checkpointer PG 健康探测循环优雅退出。
    # 同 celery_queue_monitor 套路 —— Event + wait_for 5s + cancel。
    # 必须早于 CheckpointerService.close():循环里还在做 PG round-trip,
    # pool 先关就会刷一串 health check failed warning。
    if state.checkpointer_health_task is not None and state.checkpointer_health_shutdown is not None:
        state.checkpointer_health_shutdown.set()
        try:
            await asyncio.wait_for(state.checkpointer_health_task, timeout=5.0)
        except asyncio.TimeoutError:
            state.checkpointer_health_task.cancel()
            import logging as _shutdown_logger
            _shutdown_logger.getLogger(__name__).warning(
                "checkpointer_health_loop didn't exit in 5s; cancelled"
            )
        except Exception as e:  # noqa: BLE001
            import logging as _shutdown_logger
            _shutdown_logger.getLogger(__name__).warning(
                "checkpointer_health_loop shutdown error: %s", e,
            )
    # M39 P2-6 (2026-12-16):run 兜底 reaper 优雅退出。
    # 同 celery_queue_monitor 套路 —— Event + wait_for 5s + cancel。
    # 必须早于连接池 dispose:reaper 循环里还在开 session 扫 stale run,
    # 池先关就会刷一串连接错误。
    if state.run_reaper_task is not None and state.run_reaper_shutdown is not None:
        state.run_reaper_shutdown.set()
        try:
            await asyncio.wait_for(state.run_reaper_task, timeout=5.0)
        except asyncio.TimeoutError:
            state.run_reaper_task.cancel()
            import logging as _shutdown_logger
            _shutdown_logger.getLogger(__name__).warning(
                "run_reaper_loop didn't exit in 5s; cancelled"
            )
        except Exception as e:  # noqa: BLE001
            import logging as _shutdown_logger
            _shutdown_logger.getLogger(__name__).warning(
                "run_reaper_loop shutdown error: %s", e,
            )
    # Phase 1 Group B 4.4 Day 5 (2026-09-06): OTel BatchSpanProcessor 强制 flush。
    # BatchSpanProcessor 默认 5s flush 间隔 —— uvicorn 收 SIGTERM 立刻退出
    # 会丢最后 ~5s buffered span。OTel 官方推荐:shutdown 时 force_flush 把
    # 所有 buffered spans 一次性推给 collector,避免 trace 链尾端断尾。5s
    # timeout 对齐 OTLP gRPC exporter 默认值。
    #
    # Phase 1 Group B 4.4 Day 6 (2026-09-06):Day 6 起 ``otel.force_flush``
    # 内部已串联 ``otel_metrics.force_flush``(SpanObserverMetricExporter
    # → PeriodicExportingMetricReader → OTLPMetricExporter),所以同一次
    # 调用同时推 buffered span + buffered metric。
    #
    # Phase 1 Group B 4.4 Day 7 (2026-09-06):Day 7 起 ``otel.force_flush``
    # 又串联 ``otel_logs.force_flush``(LoggerProvider +
    # BatchLogRecordProcessor + OTLPLogExporter),所以同一次调用同时推
    # buffered span + buffered metric + buffered log。OTel log signal 默认
    # disabled (``OTEL_LOG_EXPORTER`` 空),运维未开时内部 no-op,不影响主路径。
    #
    # 必须放在 engine.dispose() 之前:虽然本项目 span attribute 不引用 DB
    # session,但保留 flush-then-dispose 顺序作为通用约定,避免后续业务 span
    # 加 DB state 属性时漏改。force_flush 内部 swallow 异常 + 返 False,
    # 这里不需 try/except 包。
    from lumen_core.otel import force_flush

    force_flush(timeout_millis=5000)
    # M39 T1.4 (2026-09-29):关 LangGraph CheckpointerService 的 psycopg
    # ConnectionPool,优雅等 in-flight save 归还连接再 close。`_saver is not None`
    # 守门 —— 防御 startup 失败导致 _saver 仍为 None 的边界场景,close()
    # 内部已 nullify,二次调用幂等。
    if settings.LANGGRAPH_CHECKPOINT_ENABLED and CheckpointerService._saver is not None:
        CheckpointerService.close()
    # 关闭 SQLAlchemy 连接池,避免 taskkill / SIGTERM 后 MySQL 留 Sleep
    # 连接持 MDL 导致下个 uvicorn 启动时 ensure_* ALTER 卡 MDL 等候链
    # (2026-06-08 第 5 次重启时踩到,KILL 孤儿连接后才恢复)。
    # Redis 客户端走 closure-based 模式(rate_limit.build_default_limiter),
    # 未维护全局 registry,Phase 0 不强行关;Phase 1 引入分布式锁后会
    # 跟 dist_lock 一起建全局 registry。
    # S3 (boto3) 不需要显式 close,内部 connection pool 随 GC 释放。
    from lumen_core.database import engine
    engine.dispose()


async def _shutdown_cleanup(
    started_scheduler: bool,
    celery_queue_monitor_task: "asyncio.Task | None" = None,
    celery_queue_monitor_shutdown: "asyncio.Event | None" = None,
    slo_budget_calculator_task: "asyncio.Task | None" = None,
    slo_budget_calculator_shutdown: "asyncio.Event | None" = None,
) -> None:
    """向后兼容 shim(被 ``tests/unit/test_health_endpoints.py:606,624`` 直调)。

    老单测 ``_shutdown_cleanup(started_scheduler=True/False)`` 不能破,本函数
    把旧位置参数打包成 ``LifespanState`` 再 delegate 到 ``_shutdown(state)``。
    新代码请直接 ``_shutdown(LifespanState(...))``。
    """
    state = LifespanState(
        should_run_scheduler=started_scheduler,
        celery_queue_monitor_task=celery_queue_monitor_task,
        celery_queue_monitor_shutdown=celery_queue_monitor_shutdown,
        slo_budget_calculator_task=slo_budget_calculator_task,
        slo_budget_calculator_shutdown=slo_budget_calculator_shutdown,
    )
    await _shutdown(state)


def _run_ensure_migrations() -> None:
    """Run all ``ensure_*`` idempotent column / table migrations + dev seed.

    Why this helper exists(nitpick 2026-10-04 F3):
    原 ``_lifespan`` 内部 inline 60+ ``ensure_*()`` 调用,从 ``create_tables()``
    到 ``seed_dev_external_app()``,整段 ~120 行。新加 M* 迁移时容易混进
    中间,把顺序敏感的 FK chain(例如 M38.4 multimodal configs 表必须先建,
    knowledge_bases.multimodal_config_id FK 才能解析)打断。集中到本函数后:
      - 一眼看清全 60+ ensure 调用 + 顺序约束
      - 新加 M* 迁移只在尾部追加(无需深入 _lifespan 找位置)
      - review 时可独立 review "startup 都跑了什么"
    """
    from lumen_core.database import (
        create_tables,
        ensure_workflow_runs_trigger_source,
        ensure_workflow_indexes,
        ensure_document_chunks_embedding_status,
        ensure_workflow_model_refs_migrated,
        ensure_workflow_v2_migrated,
        ensure_workflow_versions_table,
        ensure_workflow_version_column,
        bootstrap_workflow_versions,
        ensure_documents_created_by,
        ensure_documents_storage_columns,
        ensure_workspaces_table,
        ensure_document_folders_table,
        ensure_knowledge_bases_workspace_column,
        ensure_documents_folder_column,
        ensure_multimodal_embedding_configs_table,
        ensure_image_assets_table,
        ensure_documents_multimodal_columns,
        ensure_document_chunks_multimodal_columns,
        ensure_knowledge_bases_multimodal_columns,
        ensure_agent_team_runs_table,
        ensure_agent_team_runs_archived_at,
        ensure_agent_team_runs_list_index,
        ensure_agent_team_runs_client_run_id,
        ensure_agent_team_runs_exec_owner,
        ensure_conversations_last_run_id,
        ensure_messages_run_id,
        ensure_conversations_deleted_at,
        ensure_conversations_team_id,
        ensure_conversations_user_id_nullable,
        ensure_conversations_external_fks,
        ensure_external_apps_tables,
        ensure_model_configs_purpose_flags,
        ensure_ollama_base_urls_env_driven,
        ensure_embedding_model_config_migrated,
        ensure_global_memories_conversation_id,
        ensure_messages_time_index,
        ensure_marketplace_type_column,
        ensure_agent_kb_retrieval_config,
        ensure_agents_created_by,
        ensure_agents_context_budget_enforced,
        ensure_model_configs_image_flag,
        ensure_model_configs_tts_subtitle_flags,
        ensure_model_configs_video_flag,
        ensure_model_configs_verifier_flag,
        ensure_settings_model_fk_columns,
        ensure_generated_images_table,
        ensure_generated_audios_table,
        ensure_subtitles_table,
        ensure_playbooks_table,
        ensure_generated_videos_table,
        ensure_stock_assets_table,
        ensure_stock_musics_table,
        ensure_llm_call_logs_table,
        ensure_llm_call_logs_context_ledger,
        ensure_embedding_call_logs_table,
        ensure_soft_delete_columns,
        ensure_faq_entries_table,
        ensure_wx_accounts_table,
        ensure_wx_templates_table,
        ensure_wx_drafts_table,
        ensure_wx_draft_sections_table,
        ensure_wx_materials_table,
        ensure_wx_publish_records_table,
        ensure_customers_table,
        ensure_customer_follow_ups_table,
        ensure_customer_field_definitions_table,
        ensure_text2sql_data_sources_table,
        ensure_text2sql_queries_table,
        ensure_system_configs_table,
        ensure_skills_tenant_id,
        ensure_skill_type_column,
        ensure_eval_datasets_table,
        ensure_eval_runs_table,
        ensure_workspace_member_permissions_table,
        ensure_agent_memory_blocks_table,
        ensure_agent_reflections_tables,
        ensure_skill_versions_table,
        ensure_skill_dependencies_table,
        ensure_failed_tasks_table,
        ensure_users_unique_dedup,
        ensure_model_configs_unique_dedup,
        ensure_mec_unique_dedup,
        ensure_external_apps_unique_dedup,
        ensure_wx_accounts_unique_dedup,
        ensure_skills_unique_dedup,
        ensure_customer_field_definitions_unique_dedup,
        # M1: content_items / content_artifacts 表
        ensure_content_items_tables,
    )
    from lumen_core.notification_migration import ensure_notifications_table
    from lumen_scripts.seed_external_app import seed_dev_external_app

    create_tables()
    # Idempotent column migrations for tables that predate their current
    # schema. `Base.metadata.create_all` only creates missing tables, not
    # missing columns on existing tables. No Alembic yet.
    ensure_workflow_runs_trigger_source()
    ensure_workflow_indexes()  # M30a: composite indexes for list pages
    ensure_document_chunks_embedding_status()
    ensure_workflow_model_refs_migrated()
    ensure_workflow_v2_migrated()
    ensure_workflow_versions_table()  # M30b 2.0: workflow_versions 表
    # 2.1 B.1 (2026-09-08): workflows.version 列 + 给老 workflow 补 baseline row。
    # 顺序:列先加(version default=0),再建 version=1 baseline + bump workflow.version。
    ensure_workflow_version_column()
    bootstrap_workflow_versions()
    ensure_notifications_table()
    ensure_documents_created_by()
    ensure_documents_storage_columns()  # M38.1: storage backend abstraction
    # M38.2: Workspace + DocumentFolder navigation layer.
    # Order matters — workspaces / document_folders tables must
    # exist before the FK columns on knowledge_bases / documents
    # are added. All four functions are idempotent so re-running
    # on every uvicorn boot is a no-op.
    ensure_workspaces_table()
    ensure_document_folders_table()
    ensure_knowledge_bases_workspace_column()
    ensure_documents_folder_column()
    # M38.4: multimodal embedding configs + image_assets + documents /
    # document_chunks / knowledge_bases multimodal 列。Order matters:
    # multimodal_embedding_configs 表先建,knowledge_bases.multimodal_config_id
    # FK 才能解析。
    ensure_multimodal_embedding_configs_table()
    ensure_image_assets_table()
    ensure_documents_multimodal_columns()
    ensure_document_chunks_multimodal_columns()
    ensure_knowledge_bases_multimodal_columns()
    # M39 T1.7 (2026-09-29):agent_team_runs 表 + Conversation.last_run_id /
    # Message.run_id FK 列。Order matters:agent_team_runs 表先建,
    # 后两步 ALTER 的 FK 字符串才能解析(target table 已在 Base.metadata)。
    ensure_agent_team_runs_table()
    ensure_conversations_last_run_id()
    ensure_messages_run_id()
    # P2-6:团队 run 表的 retention 软删标记 —— 跟单 agent 的
    # agent_runs.archived_at 同款。必须在软删扫描开始前就有这列,
    # 否则 retention 的 "WHERE created_at < ? AND archived_at IS NULL"
    # 会直接报 Unknown column。
    ensure_agent_team_runs_archived_at()
    # run 列表页的查询形状专用索引(team/tenant/archived 等值 + created_at 排序)
    ensure_agent_team_runs_list_index()
    # 幂等键列 + 唯一索引(同一租户内同一个 Idempotency-Key 只有一条 run)
    ensure_agent_team_runs_client_run_id()
    # 跨进程执行租约列(评审 新发现①)—— MySQL 层的 CAS 闸门,
    # 挡"两个进程同时执行同一个 run"。NULL = 没人执行。
    ensure_agent_team_runs_exec_owner()
    ensure_conversations_deleted_at()
    ensure_conversations_team_id()
    ensure_conversations_user_id_nullable()
    ensure_conversations_external_fks()
    # Must run AFTER ensure_conversations_external_fks: the FK on
    # conversations.external_app_id references external_apps(id), so
    # the parent table must exist before the FK is added.
    # ensure_conversations_external_fks already gates the FK on
    # _table_exists("external_apps"), so the order is robust either
    # way; this ordering keeps the "table → FK" mental model clean.
    ensure_external_apps_tables()
    # M1: content_items / content_artifacts。新库由 create_tables() 建，
    # 这里只补齐 M1 之前初始化过的库。
    ensure_content_items_tables()
    ensure_model_configs_purpose_flags()
    # 2026-12-18: 把 ollama 模型配置里遗留的 seed base_url 归零 ——
    # 地址改由 OLLAMA_API_BASE 决定(host 直连 / 容器内走 docker DNS)。
    # 幂等,见 lumen_core/database.py 的 docstring。
    ensure_ollama_base_urls_env_driven()
    ensure_embedding_model_config_migrated()
    ensure_global_memories_conversation_id()
    ensure_messages_time_index()  # 2.1 C.9: aggregate_service 真算 messages
    ensure_marketplace_type_column()
    ensure_agent_kb_retrieval_config()  # M21: agents.kb_retrieval_config
    # S5 (2026-12-18): agents.context_budget_enforced —— per-agent
    # 上下文预算强制降级开关(NULL = 继承全局)。
    ensure_agents_context_budget_enforced()
    # 2026-12-22 隔离审查: agents.created_by —— 创建者归属标注。
    # 可空;存量行留 NULL(不编造创建者)。
    ensure_agents_created_by()
    ensure_model_configs_image_flag()  # M22: model_configs.is_image_generation
    ensure_model_configs_tts_subtitle_flags()  # M35: model_configs.is_tts + is_subtitle_generation
    ensure_model_configs_video_flag()  # M36: model_configs.is_video
    ensure_model_configs_verifier_flag()  # P1-3: model_configs.is_verifier
    ensure_settings_model_fk_columns()  # M31: system_settings.default_model/embedding_model → INT FK
    ensure_generated_images_table()  # M22: generated_images
    ensure_generated_audios_table()  # M35: TTS
    ensure_subtitles_table()  # M35: subtitle
    ensure_playbooks_table()  # M35: playbook
    ensure_generated_videos_table()  # M36: generated_videos (composition)
    ensure_stock_assets_table()  # M36.2.1: stock_assets (video素材库)
    ensure_stock_musics_table()  # M36.2.2: stock_musics (背景音乐库)
    ensure_llm_call_logs_table()  # M26: llm_call_logs
    # S0 (2026-12-17): 上下文账本列 —— llm_call_logs 上的可空 JSON 列。
    # 必须排在 ensure_llm_call_logs_table() 之后(表得先在)。
    ensure_llm_call_logs_context_ledger()
    ensure_embedding_call_logs_table()  # M27: embedding_call_logs
    ensure_soft_delete_columns()  # M27: archived_at on llm + embedding logs
    ensure_faq_entries_table()  # M31: faq_entries (Q&A entry feature)
    # M32: 公众号助手 6 张新表(每张都靠 model __table_args__ 声明
    # 自己的 UNIQUE/INDEX 约束,create_all 一次性建好;不需额外补
    # _index_exists 守门,见 database.py:1451+)
    ensure_wx_accounts_table()
    ensure_wx_templates_table()
    ensure_wx_drafts_table()
    ensure_wx_draft_sections_table()
    ensure_wx_materials_table()
    ensure_wx_publish_records_table()
    # M33: 客户管理(CRM) 3 张新表(每张都靠 model __table_args__ 声明
    # 自己的 UNIQUE/INDEX 约束,create_all 一次性建好;不需额外补
    # _index_exists 守门,见 M32 wx_publisher 同模式)
    ensure_customers_table()
    ensure_customer_follow_ups_table()
    ensure_customer_field_definitions_table()
    # M33: 智能问数(Text2SQL) 2 张新表(data_sources 必须先建,queries
    # 表有 FK → data_sources.id)
    ensure_text2sql_data_sources_table()
    ensure_text2sql_queries_table()
    # M34: 平台 KV 配置 — system_configs 表 + 默认
    # skill_http_allowed_domains seed(3 个免费 API)。
    # Operator 可手工 UPDATE 该行加/删域名,ensure 只在行缺失时插入,
    # 不覆盖手工修改。
    ensure_system_configs_table()
    # Skill 表租户隔离：tenant_id 列 + 回填已安装自定义技能
    ensure_skills_tenant_id()
    ensure_skill_type_column()
    # M37.1: eval_datasets + eval_dataset_items(RAG 评测集管理)
    ensure_eval_datasets_table()
    # M37.2: eval_runs + eval_run_results(评测运行器 + 单条 item 结果)
    ensure_eval_runs_table()
    # M38.2.x v2: workspace RBAC grants table (workspace_member_permissions)
    ensure_workspace_member_permissions_table()
    # P2-1: 分层记忆块表(agent_memory_blocks)—— scope / block_type /
    # 版本链 / invalidate 不 delete
    ensure_agent_memory_blocks_table()
    # P2-3: 情节记忆表(agent_reflections + agent_reflection_counters)——
    # 教训按**试次计数**过期,不是按墙钟(课程 lesson 03 hard reject)。
    ensure_agent_reflections_tables()
    # P2-4: 技能版本化表(skill_versions + skill_dependencies)——
    # 技能内容变更留历史快照,依赖边可排"依赖先行"的注入顺序。
    ensure_skill_versions_table()
    ensure_skill_dependencies_table()
    # Phase 1 Group A 1.5 (2026-09-03): failed_tasks DLQ 表 — admin
    # 通过 /admin/tasks/failed 查 / 重派 / ack 失败任务
    ensure_failed_tasks_table()
    # Phase 1 Group A 3.4 (2026-09-04): UNIQUE × soft-delete 冲突修复。
    # 9 个 ensure_* 都 idempotent(以 dedup column 已存在为"完成"信号),
    # 后续 boot 是 no-op。
    ensure_users_unique_dedup()
    ensure_model_configs_unique_dedup()
    ensure_mec_unique_dedup()
    ensure_external_apps_unique_dedup()
    ensure_wx_accounts_unique_dedup()
    ensure_skills_unique_dedup()
    ensure_customer_field_definitions_unique_dedup()
    # Seed a demo ExternalApp for local dev (idempotent). Runs after
    # ensure_external_apps_tables() so the parent table is guaranteed
    # to exist, and before scheduler reload so the DB is fresh.
    seed_dev_external_app()


def _start_background_services(state: LifespanState) -> None:
    """启动 scheduler / celery_queue_monitor / slo_budget_calculator。

    全部走 ``state.should_run_scheduler`` 守门 — gunicorn 多 worker 模式下
    只有 rank=0 启,避免多 worker 重复触发 + race 写 DB / Gauge。

    LangGraph checkpointer **不**在这里 —— 它在 ``_lifespan`` 单独走,
    因为 setup 失败要能 flip ``_startup_complete = False`` 让 K8s 不接流量,
    跟其他 background task 的失败容忍度不同。

    Why this helper exists(nitpick 2026-10-04 F3):
    原 ``_lifespan`` 中间塞了 scheduler / monitor / SLO 三段启动 + 错误
    catch + log。新加后台 task 时容易漏写 try/except 让单一 task 失败搞挂
    整个 startup。集中到本函数后每个 task 独立 try/except,失败只 warn,
    不影响 ``_startup_complete = True``。
    """
    if not state.should_run_scheduler:
        import logging as _lifespan_logger
        _lifespan_logger.getLogger(__name__).info(
            "scheduler SKIPPED (WORKER_RANK=%s RUN_SCHEDULER=%s)",
            os.getenv("WORKER_RANK", "0"), os.getenv("RUN_SCHEDULER", "auto"),
        )
        return

    import logging as _lifespan_logger
    # Phase 1 Group A 1.1 (2026-09-03): scheduler 单 worker 守门。
    # gunicorn 多 worker 模式下,每个 worker 都会跑 lifespan startup。
    # scheduler 是单例 + 内存 job store —— 跑在 N 个 worker 会重复触发 +
    # race 写 DB。仅 WORKER_RANK=0 才启(其他 worker 跳过)。
    from lumen_services.workflow_scheduler import get_scheduler_service
    from lumen_core.database import SessionLocal
    scheduler_service = get_scheduler_service()
    scheduler_service.start()
    # Repopulate in-memory job store from the database. The in-memory
    # APScheduler store is wiped on every process restart, so without
    # this hook every active schedule would silently stop firing.
    db = SessionLocal()
    try:
        scheduler_service.reload_schedules(db)
    finally:
        db.close()
    # M27: register retention cron jobs on the SAME scheduler
    # (singleton from workflow_scheduler.get_scheduler()). Runs daily
    # at 02:17 (hard) and 02:27 (soft) per the M27 spec.
    from lumen_services.retention_scheduler import register_retention_jobs
    register_retention_jobs()
    # 2.1 C.1: register chat retention cron job on the SAME scheduler.
    # 30d 窗口 hard-delete soft-deleted conversations,audit_logs /
    # llm_call_logs / embedding_call_logs 的 conversation_id 引用同时
    # NULL out。每 02:37 跑(避开 02:17 retention hard + 02:27 retention soft)。
    from lumen_services.chat_retention_scheduler import register_chat_retention_jobs
    register_chat_retention_jobs()
    _lifespan_logger.getLogger(__name__).info(
        "scheduler started (WORKER_RANK=%s RUN_SCHEDULER=%s)",
        os.getenv("WORKER_RANK", "0"), os.getenv("RUN_SCHEDULER", "auto"),
    )

    # Phase 1 Group B 2.4.5 (2026-09-04):启 Celery 队列深度后台监控。
    # 每 30s 一次 ``redis llen <queue>`` 更新 ``lumen_celery_queue_depth`` Gauge,
    # Grafana Overview 看板 + B2c Alertmanager 告警共用。
    try:
        from lumen_core.celery_queue_monitor import celery_queue_monitor_loop
        redis_url = (
            f"redis://{os.getenv('REDIS_HOST', 'localhost')}"
            f":{os.getenv('REDIS_PORT', '26380')}"
            f"/{os.getenv('REDIS_DB', '0')}"
        )
        state.celery_queue_monitor_shutdown = asyncio.Event()
        state.celery_queue_monitor_task = asyncio.create_task(
            celery_queue_monitor_loop(redis_url, state.celery_queue_monitor_shutdown),
            name="lumen.celery_queue_monitor",
        )
        _lifespan_logger.getLogger(__name__).info(
            "celery_queue_monitor started (redis=%s)", redis_url,
        )
    except Exception as e:  # noqa: BLE001
        _lifespan_logger.getLogger(__name__).warning(
            "celery_queue_monitor start failed (%s); metrics will stay at default 0", e,
        )

    # Phase 1 Group B B2b 4.6 (2026-09-04):启 SLO 错误预算后台计算器。
    # 每 30s 读本地 prometheus_client REGISTRY + slo_definitions.yaml,
    # 算 6 个 SLO 的 budget remaining + burn rate → 写 lumen_slo_* Gauge。
    # Grafana SLO 看板 status bar 直接读这两个 Gauge。
    try:
        from lumen_core.slo_budget_calculator import slo_budget_calculator_loop
        state.slo_budget_calculator_shutdown = asyncio.Event()
        state.slo_budget_calculator_task = asyncio.create_task(
            slo_budget_calculator_loop(state.slo_budget_calculator_shutdown),
            name="lumen.slo_budget_calculator",
        )
        _lifespan_logger.getLogger(__name__).info("slo_budget_calculator started")
    except Exception as e:  # noqa: BLE001
        _lifespan_logger.getLogger(__name__).warning(
            "slo_budget_calculator start failed (%s); SLO gauges will stay at default", e,
        )


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """Phase 1 Group A 1.1 (2026-09-03): lifespan 上下文替代 @app.on_event。

    为什么不用 @app.on_event("startup")/("shutdown"):
    FastAPI 0.93+ 推荐 lifespan,语义更明确(上下文管理器 yield 前 = startup,
    yield 后 = shutdown),而且 gunicorn UvicornWorker 在 fork 后子进程触发
    lifespan startup —— 多 worker 模式下,所有 worker 都会跑一次 lifespan,
    所以 WORKER_RANK 守门是 scheduler 启动的核心。

    WORKER_RANK 守门逻辑:
    - "true":强制启 scheduler(单 worker dev / 调试用)
    - "false":强制不启
    - "auto"(默认):WORKER_RANK=0 才启,gunicorn 0..N-1 编号
    """
    # === startup ===
    # Phase 0 Unit 5 4.1 (2026-09-02):结构化 JSON 日志。
    # 必须在 ensure_* 迁移之前调,让迁移期间的 logger.error 也能 JSON 化。
    # LOG_FORMAT=json (生产 / ELK)  或 dev (中文 string, dev 友好);
    # 通过 LOG_LEVEL 控制全局级别。
    from lumen_core.logging_config import setup_default_logging, setup_json_logging
    fmt = settings.LOG_FORMAT.lower()
    if fmt == "json":
        setup_json_logging(level=settings.LOG_LEVEL)
    elif fmt == "dev":
        setup_default_logging(level=settings.LOG_LEVEL)
    else:
        # 未知值兜底走 json,避免 typo 静默走默认中文
        setup_json_logging(level=settings.LOG_LEVEL)

    # 0. 等数据库就绪 —— 迁移之前必须先确认能连上。
    #
    # 为什么:compose 的 depends_on: service_healthy 只在**容器首次创建**时
    # 生效;Docker Desktop / 宿主重启后所有容器一起起来,不重新遵守依赖
    # 顺序。此时 MySQL 往往还在跑 XA crash recovery(实测 ~100 秒),
    # 后端 lifespan 里的 ensure_* 迁移会直接抛
    # "Can't connect to MySQL server" → worker 进程死掉,而容器里跑的是
    # `uvicorn --reload`(reloader 父进程还活着)→ 容器状态永远 "Up"、
    # 端口不监听,Docker 的 restart 策略也不触发(进程没退出)。
    # 表现就是"后端莫名其妙全没了,只能人工 restart"。
    #
    # 这里改成"等 + 退避重试",数据库就绪后自动恢复,不需要人工介入。
    # 超时(默认 300 秒)才放弃 —— 放弃后 lifespan 抛错,进程退出,
    # 这时 Docker 的 restart: unless-stopped 才会接手重启。
    from lumen_core.database import wait_for_database

    if not wait_for_database(timeout_seconds=settings.DB_WAIT_TIMEOUT_SECONDS):
        raise RuntimeError(
            f"数据库在 {settings.DB_WAIT_TIMEOUT_SECONDS:.0f} 秒内未就绪,放弃启动",
        )

    # 1. 60+ ensure_* 迁移 + dev seed —— 集中到 _run_ensure_migrations()。
    # 顺序约束(M38.4 multimodal configs 表先建 / M39 agent_team_runs 表
    # 先建 / M32 wx_* 6 张表等)集中在本函数内维护,review 一眼看完。
    _run_ensure_migrations()

    # 2. 后台 scheduler / celery_queue_monitor / slo_budget_calculator。
    # state 持有所有须 graceful shutdown 的后台 task 句柄(LifespanState),
    # _lifespan 不需要感知 —— _shutdown(state) 一次性全关。
    state = LifespanState(should_run_scheduler=_should_run_scheduler_for_worker())
    _start_background_services(state)

    # M39 T1.4 (2026-09-29):LangGraph Checkpointer lifespan 集成。
    # 放 startup 末尾 —— 让 scheduler / monitor 任务先启(它们不依赖
    # Checkpointer),CheckpointerService 最后建 ConnectionPool + 建 PG 表,
    # 失败时整体 startup 抛错,_startup_complete 不 flip → /startup 503
    # 提示 K8s 不要派流量进来。setup() 内部 idempotent + 失败时主动
    # close 释放半构造 pool,下次重启是干净的初始化。
    if settings.LANGGRAPH_CHECKPOINT_ENABLED:
        CheckpointerService.setup()
        # M39 T1.17 (2026-12-13):起 PG 健康探测循环,每 30s 更新
        # ``lumen_postgres_health`` Gauge(1=通 / 0=不通)。
        # Alertmanager 规则 ``lumen_postgres_unhealthy`` 靠它告警 ——
        # PG 挂了但没人在 30s 内发现的话,resume 会一路 503。
        from lumen_core.checkpointer import checkpointer_health_loop

        state.checkpointer_health_shutdown = asyncio.Event()
        state.checkpointer_health_task = asyncio.create_task(
            checkpointer_health_loop(state.checkpointer_health_shutdown),
            name="lumen.checkpointer_health",
        )
        import logging as _lifespan_logger

        _lifespan_logger.getLogger(__name__).info(
            "checkpointer_health_loop started (interval=30s)",
        )
    else:
        # 功能未启用 —— Gauge 保持默认 0 会被 ``== 0`` 规则误判成"PG 挂了"。
        # 这里显式置 1:Gauge 语义是"checkpoint 这条路可用",未启用 = 不走
        # 这条路 = 没有故障。
        try:
            from lumen_core.metrics import postgres_health

            postgres_health.set(1)
        except Exception:  # noqa: BLE001
            pass

    # M39 P2-6 (2026-12-16):启 run 兜底 reaper。
    #
    # run 的终态由后台图线程落(``TeamRunner._finalize_run``)。进程被
    # kill / OOM / 重启时那个线程来不及落 → run 永远停在 ``running``,
    # 列表页一直转圈。这个循环定期把「长时间没活动」的 running run
    # 收敛成 failed。
    #
    # 不依赖 PG(checkpointer)—— 只碰 MySQL,所以不受
    # LANGGRAPH_CHECKPOINT_ENABLED 影响。多 worker 部署时每个 worker
    # 都跑:判定完全基于 MySQL 里的 ``updated_at``,重复执行是幂等的。
    if settings.AGENT_TEAM_RUN_REAPER_ENABLED:
        try:
            from lumen_services.agents.run_reaper import run_reaper_loop

            state.run_reaper_shutdown = asyncio.Event()
            state.run_reaper_task = asyncio.create_task(
                run_reaper_loop(
                    state.run_reaper_shutdown,
                    interval=float(settings.AGENT_TEAM_RUN_REAPER_INTERVAL_SECONDS),
                ),
                name="lumen.run_reaper",
            )
            import logging as _lifespan_logger

            _lifespan_logger.getLogger(__name__).info(
                "run_reaper_loop started (interval=%ss stale=%smin)",
                settings.AGENT_TEAM_RUN_REAPER_INTERVAL_SECONDS,
                settings.AGENT_TEAM_RUN_STALE_MINUTES,
            )
        except Exception as e:  # noqa: BLE001
            import logging as _lifespan_logger

            _lifespan_logger.getLogger(__name__).warning(
                "run_reaper_loop start failed (%s); stale runs won't be reaped", e,
            )

    # Phase 0 Unit 2 (2026-09-02):标记 startup 跑完。
    # 必须在所有 ensure_* / scheduler 启动之后才 flip,否则 readiness
    # probe 提前 200 但 DB 还没就绪 → K8s 派流量来挂首请求。
    global _startup_complete
    _startup_complete = True

    try:
        yield
    finally:
        # === shutdown ===
        # _shutdown(state) 集中处理 scheduler.stop / monitor + SLO Event wait /
        # OTel force_flush / Checkpointer close / engine.dispose,顺序见
        # _shutdown docstring。state 在 startup 创建时持有 task 句柄,
        # 这里只需要一次性 delegate。
        await _shutdown(state)


# 注入 lifespan —— 必须在 app 创建后、所有中间件注册前设置(虽然技术上中间件
# 注册在 lifespan 后面也无副作用,但约定 lifespan 第一件事就注册)。FastAPI
# 0.93+ 推荐用 lifespan 参数或 router.lifespan_context 注入上下文管理器。
app.router.lifespan_context = _lifespan


# Include routers
app.include_router(v1_router, prefix="/api/v1")

# Serve the built widget bundle at /static/widget/lumen-chat.js.
#
# widget/dist 是 esbuild 构建产物(gitignored),本机 dev 直接用仓库里的
# widget/dist;容器部署把同一份 dist 挂到 /widget/dist 或 /app/static/widget。
#
# ⚠️ 2026-12-27 修:原路径写成 ``dirname(__file__)/../../widget/dist``,
# **多退了一级** —— ``dirname(__file__)`` 本身已经是 ``<repo>/backend``,
# 再加两个 ``..`` 会跑到 ``<repo>`` 的父目录,永远找不到 → 端点恒返回
# 503 "widget dist not built",外部应用里嵌入的 ``<lumen-chat>`` 组件
# 根本加载不出来(上线阻断级)。
_widget_candidates = (
    os.path.join(os.path.dirname(__file__), "..", "widget", "dist"),  # 仓库布局
    os.path.join(os.path.dirname(__file__), "static", "widget"),     # 容器布局(/app/static/widget)
    "/widget/dist",                                                 # 容器布局(挂载卷)
)
_widget_dir = next((d for d in _widget_candidates if os.path.isdir(d)), None)
if _widget_dir:
    app.mount("/static/widget", StaticFiles(directory=_widget_dir), name="widget")
else:
    @app.get("/static/widget/lumen-chat.js")
    def _widget_missing():
        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=503,
            content={"code": 503, "message": "widget dist not built; run `cd widget && npm run build`"},
        )


@app.get("/")
async def root():
    return {"message": "Lumen AI Platform API", "version": "0.1.0"}


@app.get("/health")
async def health():
    return {"status": "healthy"}


# Phase 0 Unit 2 (2026-09-02):K8s 三态 health probe。
# 跟原 /health(裸 200,前端无引用但兼容旧部署)并存,逐步切到三态模型。
#
# - /live   → 进程活着,只要 uvicorn 在 serve 就 200。K8s livenessProbe
#             用,挂了才需要重启;**不**查依赖,免得 DB 抖动误杀 pod。
# - /ready  → 依赖全可用(MySQL + Redis + Storage + Ollama,ES 走开关)。
#             任一不通返 503。K8s readinessProbe 用,从 service 摘流量。
#             Phase 1 1.4 ship:5 probe 用 asyncio.gather 并行,串行 ~10s
#             降到 max(timeout)≈2s;ES 走 `ES_ENABLED` 开关 — 默认关(项目
#             当前主要用 FAISS,关时 probe 返 skipped=True 不阻塞)。
# - /startup→ uvicorn 进程在跑但 startup_event(40+ ensure_* 迁移 +
#             scheduler reload)还没跑完时返 503;跑完后返 200。
#             K8s startupProbe 用,迁移没完不接 readinessProbe。
#
# 设计参考:roadmap §2 1.4 / Spring Boot Actuator 三态模型。
# Phase 1 计划已 ship,Phase 2 接 K8s 集群(sidecar 探活 + 自动摘流量)。
#
# 注意:不依赖 auth,部署 ingress 上做白名单限制(K8s pod 内网可达即可)。


@app.get("/live", include_in_schema=False)
async def live():
    """Liveness probe: process is alive. Always 200 unless dying."""
    return {"status": "alive"}


# Phase 0 Unit 5 4.3 (2026-09-02):Prometheus scrape 端点。
# Prometheus server 定时 GET /metrics 拉取文本格式指标。
# Content-Type 用 prometheus_client.CONTENT_TYPE_LATEST(= text/plain;
# version=0.0.4; charset=utf-8),不要改 —— Prometheus 解析靠这个。
# include_in_schema=False 不让 /docs 里出现(运维端点,前端不调)。
@app.get("/metrics", include_in_schema=False)
async def metrics():
    """Prometheus scrape endpoint. Render all metrics as text format."""
    from fastapi.responses import Response
    from lumen_core.metrics import render_metrics

    body, content_type = render_metrics()
    return Response(content=body, media_type=content_type)


@app.get("/startup", include_in_schema=False)
async def startup():
    """Startup probe: in-progress while migrations run, 200 when complete."""
    if _startup_complete:
        return {"status": "ready"}
    # 503 让 K8s 知道"还在启动",不要急着 readinessProbe
    from fastapi.responses import JSONResponse
    return JSONResponse(
        status_code=503,
        content={"status": "starting", "migrations_complete": False},
    )


@app.get("/ready", include_in_schema=False)
async def ready():
    """Readiness probe: dependencies available. 200 if all OK, 503 otherwise.

    Phase 1 Group A 1.4 (2026-09-04):扩展到 5 个 probe,asyncio.gather 并行:
      - MySQL(SELECT 1,SQLAlchemy sync 走 to_thread)
      - Redis(PING,redis-py sync 走 to_thread)
      - Storage(走 storage backend 自己的 health_check,Local 检查 rwx、
        S3/MinIO 走 head_bucket,2s timeout)
      - Ollama(GET /api/tags,async httpx)
      - Elasticsearch(cluster.health,尊重 ES_ENABLED 开关 — 关时返
        skipped=True 不阻塞,避免 FAISS-only 部署被 ES 拖死)
      - Postgres(M39 T1.17:LangGraph CheckpointerService round-trip ——
        只在 LANGGRAPH_CHECKPOINT_ENABLED=true 时探,关时 skipped=True)

    任一 probe 返回 {"ok": False} → 整体 degraded → 503。K8s readinessProbe
    据此摘流量。各 probe 内部 try/except,永远不会向上抛异常。
    """
    from fastapi.responses import JSONResponse

    # 未启动完直接 503(让 startupProbe 先决,不要 readinessProbe 提前 200)
    if not _startup_complete:
        return JSONResponse(
            status_code=503,
            content={"status": "starting", "checks": {}},
        )

    # 并行跑 5 个 probe。return_exceptions=True 防御性兜底:即使 probe
    # helper 自己有 bug 抛异常,readiness 也不会让其他 probe 的结果丢掉。
    # 正常路径下各 probe 已 swallow exception,这里其实不会拿到 exception。
    mysql_r, redis_r, storage_r, ollama_r, es_r, pg_r = await asyncio.gather(
        _probe_mysql(),
        _probe_redis(),
        _probe_storage(),
        _probe_ollama(),
        _probe_elasticsearch(),
        _probe_postgres(),
        return_exceptions=True,
    )

    # 极端兜底:helper bug 真的抛了 → 转成 ok:False 让 readiness 503,
    # 否则 debug 时看不到任何线索。
    def _coerce(r):
        if isinstance(r, BaseException):
            return {"ok": False, "error": f"{type(r).__name__}: {r}"[:120]}
        return r

    checks = {
        "mysql": _coerce(mysql_r),
        "redis": _coerce(redis_r),
        "storage": _coerce(storage_r),
        "ollama": _coerce(ollama_r),
        "elasticsearch": _coerce(es_r),
        "postgres": _coerce(pg_r),
    }
    overall_ok = all(c["ok"] for c in checks.values())
    payload = {
        "status": "ready" if overall_ok else "degraded",
        "checks": checks,
    }
    return JSONResponse(
        status_code=200 if overall_ok else 503,
        content=payload,
    )


# ===== Probe helpers (Phase 1 1.4 扩展) =====
#
# 每个 helper 必须:
#   1. swallow 全部 exception,只返 dict(never raises)
#   2. 带 timeout 避免 readiness 卡死
#   3. 2-3s 内返回(否则 readinessProbe 频繁超时)
#
# 同步 client(MySQL/Redis/Storage/ES 的 elasticsearch-py 客户端都是
# blocking)用 asyncio.to_thread 切到默认 ThreadPoolExecutor,不阻塞
# event loop。async 路径(Ollama httpx)直接 await。
#
# 命名风格:probe = 资源名,内部 try/except 包一切,失败也返 ok:False + error。

_PROBE_TIMEOUT_S = 2.5  # 单 probe 超时阈值,readiness 总耗时上限


async def _probe_mysql() -> dict:
    """MySQL probe:SELECT 1,SQLAlchemy engine。

    SELECT 1 是工业标准探活,不动业务数据,InnoDB 共享锁级别最低,不影响
    正常 query。
    """
    def _sync() -> None:
        from sqlalchemy import text
        from lumen_core.database import engine
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    try:
        await asyncio.wait_for(asyncio.to_thread(_sync), timeout=_PROBE_TIMEOUT_S)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


async def _probe_postgres() -> dict:
    """Postgres probe:LangGraph CheckpointerService 的 PG round-trip。

    只在 ``LANGGRAPH_CHECKPOINT_ENABLED=true`` 时探 —— 功能没开就不该
    让 readiness 503(部署形态不同:有的环境故意不开 checkpointer)。
    关时返 ``{"ok": True, "skipped": True}``,与 ES 的 skipped 语义一致。
    """
    from lumen_core.config import settings as _settings

    if not _settings.LANGGRAPH_CHECKPOINT_ENABLED:
        return {"ok": True, "skipped": True}

    def _sync() -> bool:
        from lumen_core.checkpointer import CheckpointerService

        return CheckpointerService.health()

    try:
        await asyncio.wait_for(asyncio.to_thread(_sync), timeout=_PROBE_TIMEOUT_S)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


async def _probe_redis() -> dict:
    """Redis probe:PING,新建临时 client(不抢 rate_limit 的 connection)。

    短超时防止 probe 自己卡 readinessProbe(原 K8s 默认 1s 探活,K8s 1.4+ 可调,
    但 readiness 总耗时我们控制住 < 3s)。
    """
    def _sync() -> None:
        import redis as redis_lib  # local: keep top-level import lean
        from lumen_core.config import settings
        probe_client = redis_lib.Redis(
            host=settings.REDIS_HOST,
            port=settings.REDIS_PORT,
            db=settings.REDIS_DB,
            socket_connect_timeout=1,
            socket_timeout=1,
            decode_responses=True,
        )
        try:
            probe_client.ping()
        finally:
            probe_client.close()
    try:
        await asyncio.wait_for(asyncio.to_thread(_sync), timeout=_PROBE_TIMEOUT_S)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


async def _probe_storage() -> dict:
    """Storage probe:走 backend 自己的 health_check()。

    Local 模式检查 ./data 可读可写,S3/MinIO 模式 head_bucket。backend
    已经统一返 ``{backend, ok, detail, latency_ms}`` 结构 — 我们把 ok 透传,
    整 dict 并入 result,方便运维看到 backend 名 + 延迟。
    """
    def _sync() -> dict:
        from lumen_services.storage import get_storage_backend
        return get_storage_backend().health_check()
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(_sync), timeout=_PROBE_TIMEOUT_S
        )
        return {
            "ok": bool(result.get("ok")),
            "backend": result.get("backend"),
            "latency_ms": result.get("latency_ms"),
            "detail": result.get("detail") if not result.get("ok") else None,
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


async def _probe_ollama() -> dict:
    """Ollama probe:GET /api/tags,Ollama 自身标准探活端点。

    /api/tags 列出本地模型,不需要 auth,Ollama 进程死了就立刻 connection
    refused。**默认端口 11434**(项目配置 OLLAMA_API_BASE,见 config.py)。
    """
    try:
        import httpx  # local: 仅 readiness 路径需要,顶层 import 浪费 startup
        from lumen_core.config import settings
        base_url = settings.OLLAMA_API_BASE.rstrip("/")
        async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT_S) as client:
            resp = await client.get(f"{base_url}/api/tags")
            # 2xx 视为 ok;5xx / 4xx / connection error → 失败
            resp.raise_for_status()
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}


async def _probe_elasticsearch() -> dict:
    """ES probe:cluster.health,尊重 ``ES_ENABLED`` 开关。

    ``ES_ENABLED=False`` 时项目用 FAISS,运维特意关 ES,readiness 不能因此
    阻塞 — 返 ``skipped=True`` 且 ``ok=True``。开了就真探活,要求 status
    in (green, yellow);red 集群返 degraded。
    """
    from lumen_core.config import settings
    if not getattr(settings, "ES_ENABLED", False):
        return {"ok": True, "skipped": True, "reason": "ES_ENABLED=false"}

    def _sync() -> dict:
        from elasticsearch import Elasticsearch
        host = settings.ES_HOST
        port = settings.ES_PORT
        client = Elasticsearch(
            hosts=[{"host": host, "port": port, "scheme": "http"}],
            request_timeout=2,
        )
        return dict(client.cluster.health())  # {status, ...}
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(_sync), timeout=_PROBE_TIMEOUT_S
        )
        status = result.get("status", "unknown")
        return {
            "ok": status in ("green", "yellow"),
            "status": status,
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:120]}
