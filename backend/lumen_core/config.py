import logging as _logging_secret_validator
from pathlib import Path

from pydantic import model_validator
from pydantic_settings import BaseSettings
from typing import Optional


# Boot-time sentinel prefixes — placeholder strings shipped in-tree as
# defaults that must NEVER reach a production deploy. The
# ``_check_secret_hygiene`` ``model_validator`` below refuses to boot
# (``DEBUG=False``) or warns loudly (``DEBUG=True``) when any field
# whose name carries ``*_SECRET`` / ``*_KEY`` / ``*_TOKEN`` still holds
# a string beginning with one of these prefixes. Mirrors the historical
# ``EXTERNAL_JWT_SECRET`` guard in ``app.main`` (see M14 / external
# chat widget spec § 5) — this centralises the policy across every
# key-shaped field so future config additions get the same treatment
# for free. Empty / ``None`` values are NOT considered placeholders
# because several keys (``S3_SECRET_KEY`` / ``BROADCAST_INTERNAL_SECRET``
# / ``MINIMAX_API_KEY`` / ``OAUTH2_CLIENT_SECRET``) default to empty
# or ``None`` to represent "feature not configured" — refusing to
# boot in that case would block legitimate dev setups.
_SECRET_PLACEHOLDER_PREFIXES: tuple[str, ...] = (
    "your-secret-key-",
    "dev-secret-key-",
    "dev-only-",
    "external-dev-only-",
    "change-in-production-",
)

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # backend/
DEFAULT_STORAGE_DIR = BACKEND_ROOT / "storage"


class Settings(BaseSettings):
    # App
    APP_NAME: str = "Lumen AI Platform"
    DEBUG: bool = True

    # --- Phase 0 Unit 5 (2026-09-02) Logging ---
    # LOG_FORMAT: "json" (default — single-line JSON for ELK / Loki) or
    # "dev" (中文 string, dev 期 tail 直读友好)。
    LOG_FORMAT: str = "json"
    # LOG_LEVEL: Python logging level(DEBUG / INFO / WARNING / ERROR)。
    # dev 默认 INFO;prod 可升 WARNING 减噪。
    LOG_LEVEL: str = "INFO"

    # --- Phase 1 Group B 2.4.4 (2026-09-04) OpenTelemetry ---
    # OTEL_EXPORTER: "console"(dev 默认 — span 打到 stdout)/ "otlp"(OTLP
    # gRPC)/ "otlp_http"(OTLP HTTP/protobuf)/ "none"(完全关闭)。
    # dev 设 "none" 或 "none" 让 uvicorn 启动不报 OTel warning。
    OTEL_EXPORTER: str = "console"
    # OTEL_ENDPOINT: exporter URL。gRPC 默认 localhost:4317,HTTP 默认
    # localhost:4318/v1/traces(Day 4 docker-compose 加 jaeger / otel-
    # collector 后改成容器 DNS,例如 http://lumen-platform-otel-collector:4317)。
    OTEL_ENDPOINT: str = "http://localhost:4317"
    # OTEL_SERVICE_NAME: 覆盖默认 "lumen-backend"。生产可设环境特定名。
    OTEL_SERVICE_NAME: str = "lumen-backend"
    # --- Phase 1 Group B 4.4 Day 4 (2026-09-05) 采样率 ---
    # OTEL_SAMPLE_RATIO: 0.0~1.0,root span 采样比例。0.0 = 不采(等价
    # ALWAYS_OFF),1.0 = 全采(等价 ALWAYS_ON),中间值用 ParentBased
    # TraceIdRatioBased(ratio)。dev 默认 1.0 保留全量 trace 给调试;
    # prod 高流量场景降到 0.05~0.1 减 collector 压力。
    # 注意:0.0/1.0 边界走 ALWAYS_OFF/ALWAYS_ON sampler 而不是
    # TraceIdRatioBased(0/1) —— 后者在部分 SDK 版本会因 ratio arg 报错。
    OTEL_SAMPLE_RATIO: float = 1.0
    # DEPLOYMENT_ENV: "dev" / "staging" / "prod"。影响 OTel resource
    # deployment.environment label + 后续 SLO / 告警路由。
    DEPLOYMENT_ENV: str = "dev"

    # Database
    DATABASE_URL: str = "mysql+pymysql://ai_user:ai_password@localhost:3306/ai_platform"

    # 启动时等待数据库就绪的最长秒数。
    #
    # 背景:compose 的 depends_on: service_healthy 只在容器首次创建时生效;
    # Docker Desktop / 宿主重启后所有容器一起起来,MySQL 还在跑 XA crash
    # recovery(实测 ~100 秒)而后端已经跑了 → 迁移抛连接错误 → worker 死,
    # 而 `uvicorn --reload` 的父进程还活着 → 容器 "Up" 但端口不监听。
    # 应用启动前先等数据库(退避重试),超时才放弃。
    DB_WAIT_TIMEOUT_SECONDS: float = 300.0

    # Ollama (for embeddings and chat)
    OLLAMA_API_BASE: str = "http://localhost:11434"
    OLLAMA_EMBEDDING_MODEL: str = "nomic-embed-text"
    OLLAMA_CHAT_MODEL: str = "qwen2.5:7b"

    # FAISS Vector Store
    FAISS_INDEX_PATH: str = "./data/faiss/knowledge_base"

    # Elasticsearch Vector Store
    ES_HOST: str = "localhost"
    ES_PORT: int = 9200
    ES_INDEX_PREFIX: str = "knowledge"
    ES_ENABLED: bool = False  # Default off, use FAISS unless explicitly enabled

    # Redis (for async task queue)
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0
    ASYNC_ENABLED: bool = False  # Default off, sync processing unless explicitly enabled

    # JWT
    SECRET_KEY: str = "your-secret-key-change-in-production"
    # ALGORITHM 在 M39 nitpick 2026-10-04 C4 修复中删掉:decode 处
    # 改成硬编码 ``algorithms=["HS256"]``,防止运维误把 ``ALGORITHM`` 配成
    # ``none`` / 弱算法 → token 可被伪造 (alg confusion attack)。Encode
    # 一并硬编码以保持对称。历史 dev 用户如果 .env 里有 ALGORITHM=xxx 仍
    # 可被 pydantic 容忍读取,但本字段已不再 consult;保留 doc 注释:
    #   ALGORITHM = "HS256"  # historical — see lumen_core/security.py
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30

    # External (widget) JWT — independent secret so a leaked user-JWT
    # secret cannot forge widget tokens. The boot-time guard in
    # ``app.main`` refuses to start when this is still the dev
    # placeholder AND ``DEBUG`` is False (see M14 / external chat
    # widget spec § 5).
    EXTERNAL_JWT_SECRET: str = "external-dev-only-change-in-production-please"
    EXTERNAL_TOKEN_TTL_SECONDS: int = 1800  # 30 min — short-lived on purpose

    # Shared secret required for cross-process broadcasts to honor
    # target_user_id on /api/v1/electron/broadcast. When unset, the
    # route will refuse to filter — broadcasts always fan out to all
    # clients (Electron-compatible default).
    BROADCAST_INTERNAL_SECRET: str = ""

    # OAuth2
    OAUTH2_CLIENT_ID: Optional[str] = None
    OAUTH2_CLIENT_SECRET: Optional[str] = None

    # MiniMax API (optional)
    MINIMAX_BASE_URL: Optional[str] = "https://api.minimax.chat/v1"
    MINIMAX_API_KEY: Optional[str] = None

    # --- Hybrid retrieval + rerank (Task 3) ---
    # Weights for the RRF combiner. Both must be >= 0; their relative
    # magnitude controls the balance between semantic and lexical match.
    RETRIEVAL_VECTOR_WEIGHT: float = 0.5
    RETRIEVAL_BM25_WEIGHT: float = 0.5
    # Master switch for the rerank stage. When False, the pipeline stops
    # after RRF fusion and returns the top-K hybrid results directly.
    RERANK_ENABLED: bool = True
    # Rerank backend: "auto" (jina -> llm fallback), "jina", "llm", "noop".
    RERANK_TYPE: str = "auto"
    # Rerank model name. For jina: e.g. "jina-reranker-v2-base-multilingual".
    # For llm: the chat model name to use; falls back to OLLAMA_CHAT_MODEL.
    RERANK_MODEL: Optional[str] = None
    # Number of candidates to fetch from hybrid before reranking.
    RERANK_TOP_N: int = 20
    # Whether to use jieba for Chinese tokenisation in the BM25 index.
    BM25_USE_JIEBA: bool = True

    # --- Image generation storage (M22 / T3) ---
    # Empty → use STORAGE_DIR/generated_images. Override via env var
    # IMAGE_STORAGE_DIR=/some/absolute/path when the storage volume lives
    # outside the backend checkout (e.g. mounted disk in production).
    IMAGE_STORAGE_DIR: str = ""

    # --- M38.1 Storage backend abstraction ---
    # Selects the backend used by ``lumen_services.storage``. Default
    # ``local`` keeps the pre-M38.1 behaviour of writing under
    # ``backend/storage/``. Switch to ``s3`` to route through boto3
    # against any S3-compatible service (MinIO / AWS S3 / Aliyun OSS).
    STORAGE_BACKEND: str = "local"
    # Override the LocalBackend root (default: ./storage). Useful when
    # uvicorn / celery runs in a different working directory from the
    # backend checkout, or when the volume is bind-mounted from a
    # different path inside the Docker container.
    STORAGE_LOCAL_ROOT: str = ""
    # --- S3 backend (only consulted when STORAGE_BACKEND=s3) ---
    # Endpoint URL for S3-compatible services (MinIO defaults to
    # http://localhost:9000). Leave empty for AWS S3.
    S3_ENDPOINT: str = ""
    S3_REGION: str = "us-east-1"
    S3_BUCKET: str = ""
    S3_ACCESS_KEY: str = ""
    S3_SECRET_KEY: str = ""
    # Use HTTPS for the endpoint. MinIO local dev wants this off;
    # AWS / production wants it on.
    S3_USE_SSL: bool = True
    # Path-style addressing (``http://host/bucket/key``) is required by
    # MinIO; AWS uses virtual-hosted (``bucket.host/key``) by default.
    S3_PATH_STYLE: bool = False
    # How long presigned URLs remain valid (seconds).
    S3_PRESIGNED_URL_EXPIRY: int = 3600

    @property
    def STORAGE_DIR(self) -> Path:
        root = DEFAULT_STORAGE_DIR
        root.mkdir(parents=True, exist_ok=True)
        return root

    @property
    def GENERATED_IMAGES_DIR(self) -> Path:
        if self.IMAGE_STORAGE_DIR:
            d = Path(self.IMAGE_STORAGE_DIR)
        else:
            d = self.STORAGE_DIR / "generated_images"
        d.mkdir(parents=True, exist_ok=True)
        return d

    # --- WeChat publisher (M32) ---
    # Whether to use the real WeChat Open Platform API client. Default
    # False (dev safety — never auto-fire real posts). Flip on per-env
    # via WX_PUBLISHER_REAL_CLIENT_ENABLED=true.
    WX_PUBLISHER_REAL_CLIENT_ENABLED: bool = False
    # Fernet key for encrypting ``wx_accounts.app_secret_encrypted``.
    # MUST be overridden in production via env var. The default is a
    # 32-byte url-safe base64 sentinel — keep it that way for dev so
    # the first uvicorn boot doesn't crash on missing config.
    WX_PUBLISHER_FERNET_KEY: str = (
        "dev-only-fernet-key-do-not-use-in-prod-32b"
    )
    # Where wx_publisher assets (draft render artefacts, manual
    # material uploads) live. Empty → use STORAGE_DIR/wx_publisher.
    WX_PUBLISHER_STORAGE_DIR: str = ""

    @property
    def WX_PUBLISHER_DIR(self) -> Path:
        if self.WX_PUBLISHER_STORAGE_DIR:
            d = Path(self.WX_PUBLISHER_STORAGE_DIR)
        else:
            d = self.STORAGE_DIR / "wx_publisher"
        d.mkdir(parents=True, exist_ok=True)
        return d

    # --- Phase 1 Group B 2.4.7 / B2c (2026-09-04) Alertmanager webhook ---
    # 关掉后 /api/v1/alerts/webhook 返 503(让 AM 重试,不走静默丢)。
    # dev 默认开;生产可关用于演练。
    ALERTS_WEBHOOK_ENABLED: bool = True

    @property
    def ALERTS_DIR(self) -> Path:
        """Phase 1 Group B 2.4.7 / B2c (2026-09-04):Alertmanager webhook 落盘目录。

        每个 firing alert 一个 JSON 文件,文件名 = fingerprint(同名覆盖,便于
        外部脚本聚合)。默认在 ``backend/storage/alerts/`` 下。
        """
        d = self.STORAGE_DIR / "alerts"
        d.mkdir(parents=True, exist_ok=True)
        return d

    # --- Phase 1 Group A 2.1 (2026-09-03) Rate-limit middleware ---
    # 关闭后 RateLimitMiddleware 跳过所有路径,等价于"无限流"。
    # dev 默认开(Phase 0 已 ship fail-closed 限流);生产环境
    # 关掉需要在 startup 注入 RATE_LIMIT_ENABLED=false 关闭保护。
    RATE_LIMIT_ENABLED: bool = True

    # --- M39 LangGraph Checkpoint (2026-09-29) ---
    # POSTGRES_URL: PostgresSaver 连接串,空串代表未配置(unittest 可
    # 在不依赖 PG 的情况下构造 Settings)。lifespan startup 检查
    # LANGGRAPH_CHECKPOINT_ENABLED 为真时才会真连;Service 自身 get()
    # 也会再次防御性检查,空串 → RuntimeError,避免 PostgresSaver
    # 内部静默 AttributeError。
    # dev: postgresql://lumen:lumenpw@localhost:15432/lumen_checkpoints
    POSTGRES_URL: str = ""
    # LANGGRAPH_CHECKPOINT_ENABLED: 主开关。False 时 lifespan 完全跳过
    # CheckpointerService.setup() / close();TeamRunner 走 in-memory
    # saver(后续 T1.13+ 实现)。dev 默认 False,显式开才能用 PG 持久化。
    LANGGRAPH_CHECKPOINT_ENABLED: bool = False
    # LangGraph Checkpointer pool sizing(M39 T1.3 v2 fix):min_size 控制
    # 启动预热连接数,max_size 控制并发上限。dev 默认 2/20 满足单测 + 小
    # 流量;prod 视 QPS 调到 5/50 之类。改完无需重启 pool,需重启
    # uvicorn / celery 才生效(lifespan close + new init)。
    CHECKPOINTER_POOL_MIN_SIZE: int = 2
    CHECKPOINTER_POOL_MAX_SIZE: int = 20
    # AGENT_TEAM_RUN_LOCK_TIMEOUT:同一个 run 的第二个 ``/stream`` 订阅者
    # 等执行锁的最长秒数。超时 → 409(该 run 正在执行中)。0 = 不等(试一次
    # 拿不到就 409)。之前是无限等,一个卡死的 run 能把后续所有订阅请求
    # 一起挂住。
    AGENT_TEAM_RUN_LOCK_TIMEOUT: int = 60
    # AGENT_TEAM_RUN_REAPER_ENABLED:兜底 reaper 总开关。reaper 定期把
    # 卡在 ``running`` 的 run 收敛成 ``failed``(进程崩了/被杀,没人再
    # 落终态)。关掉之后那类 run 会永远停在 running。
    AGENT_TEAM_RUN_REAPER_ENABLED: bool = True
    # AGENT_TEAM_RUN_REAPER_INTERVAL_SECONDS:reaper 的扫描间隔(秒)。
    AGENT_TEAM_RUN_REAPER_INTERVAL_SECONDS: int = 300
    # AGENT_TEAM_RUN_STALE_MINUTES:run 多久没活动(``updated_at`` 没被
    # 推进)就判定为卡死并回收。图每跑完一个节点会心跳一次,所以正常
    # 执行的 run 不会命中。0 = 关掉回收(只留心跳)。
    AGENT_TEAM_RUN_STALE_MINUTES: int = 30

    # --- P0-4 agent 停止条件(2026-12-12) ---
    # AGENT_MAX_TOOL_ROUNDS: 一个 agent 回合最多执行几轮工具调用。
    # 之前是 chat_service 里硬编码的 ``max_tool_rounds = 5``,改额度要
    # 改代码 + 重新部署。触发额度后模型会再被调用一次做收尾总结
    # (优雅降级),并把 stop_reason 记进 agent_runs.extra。
    AGENT_MAX_TOOL_ROUNDS: int = 5
    # AGENT_NO_PROGRESS_ROUNDS: 连续几轮"工具 + 参数 + 返回结果"完全
    # 一样就判定模型在空转,提前收尾。0 = 关闭该检测(只靠轮次预算
    # 兜底)。注意:合法的轮询(查状态直到变化)也可能命中,需要时调大
    # 或关掉。
    AGENT_NO_PROGRESS_ROUNDS: int = 3
    # AGENT_PVE_ENABLED: 是否在**副作用工具**执行前跑 PVE 校验器
    # (Prompt-Validator-Executor,见 lumen_services/agent_security.py)。
    # 校验不过就不执行,把拒绝理由回给模型让它改用只读方式回答。
    # 默认开 —— 误报只影响副作用工具(脚本执行 / http 写操作 / text2sql /
    # MCP),读操作不受影响;关掉就等于放弃了间接注入防护。
    AGENT_PVE_ENABLED: bool = True
    # AGENT_SECURITY_TAGS_ENABLED: 是否给**检索类内容**打来源标签
    # (``<lumen-source source="...">``),并在有标签内容时于 system prompt
    # 最前面插入"内容来源约定"。
    #
    # 这条覆盖**管线 A**(lumen_services/agent_service.py —— 单 agent 对话
    # 与团队图的 worker 都走这条)。管线 B(chat_features.py)本来就一直
    # 打标签。2026-12-17 之前管线 A 是裸拼:KB 片段直接 ``"\n\n".join()``
    # 进 system prompt,既没有标签也没有来源约定 —— 团队 run 的 worker
    # 因此完全裸奔在间接注入面下。
    #
    # 默认开。关掉 = 回到 2026-12-17 之前的行为(仅用于回退排查)。
    AGENT_SECURITY_TAGS_ENABLED: bool = True
    # AGENT_CONTEXT_LEDGER_ENABLED: 是否给每次 LLM 请求装配「上下文账本」
    # (见 ``lumen_services/context_ledger.py``)—— 把拼出来的 prompt 按段
    # 计量,落库到 ``llm_call_logs.context_ledger``,并打到 Prometheus。
    #
    # **只观测,不改行为**:账本是旁路统计,不动 prompt、不动模型输入、
    # 不动输出。默认开 —— 关掉只是看不到账本,其它一切照旧。
    AGENT_CONTEXT_LEDGER_ENABLED: bool = True
    # AGENT_CONTEXT_BUDGET_TOKENS: 上下文预算(近似 token,「4 字符 ≈ 1 token」)。
    # 0 = 不设预算 —— 既不判定超预算,也不出降级计划(不猜预算)。
    #
    # 这条**目前只是观测口径**:超预算会被计数上报,但上下文**不会被裁剪**。
    # 真正的强制降级是 S5(默认关,按 agent 逐个开启),不在本条生效。
    AGENT_CONTEXT_BUDGET_TOKENS: int = 0
    # AGENT_CONTEXT_BUDGET_ENFORCED: 是否**真正执行**上下文降级
    # (见 ``lumen_services/context_budget.py``)——
    #   False = 只算账、只上报,上下文**一个字符都不动**(默认);
    #   True  = 超预算时按降级序列裁上下文。
    #
    # **默认关**(H1:默认行为不变)。开启方式是 per-agent 的:
    # ``agents.context_budget_enforced`` 三态 ——
    #   NULL = 继承本开关;True = 该 agent 强制开;False = 该 agent 强制关。
    #
    # 降级**永不碰** core_memory / guardrail / current_message / tools ——
    # 那四段是承重墙,砍了等于改变 agent 的人格或能力。
    AGENT_CONTEXT_BUDGET_ENFORCED: bool = False
    # AGENT_KB_RETRIEVAL_TIMEOUT_SECONDS: 单个知识库的向量检索超时(秒)。
    #
    # 2026-12-19 事故:这个值原来硬编码 30s,而 Ollama 的 embedding 模型
    # 空闲 5 分钟就会被卸载(``OLLAMA_KEEP_ALIVE=5m``),下次调用要重新
    # 加载 —— 本机实测冷加载 **33~43 秒**(热的时候 0.8~2 秒)。于是
    # 「容器刚重启后的第一个提问」必然踩线超时,KB 上下文被静默丢成空,
    # 模型拿不到任何资料就用自己的先验知识胡编(见 agent_rag.py)。
    #
    # 默认 60s —— 覆盖冷加载上界(43s)并留余量。改成 30 以下必然复现
    # 那个事故。
    AGENT_KB_RETRIEVAL_TIMEOUT_SECONDS: int = 60
    # OLLAMA_EMBED_KEEP_ALIVE: embedding 模型在 Ollama 里的保活时长。
    #
    # Ollama 默认 5 分钟就把模型卸出显存,下次 embed 要重新加载 ——
    # 在本机(WSL2 + Vulkan)这一下就是 30~40 秒。拉长保活时间让模型
    # 常驻,消除冷加载。格式跟 Ollama 的 ``keep_alive`` 一致
    # (``30m`` / ``2h`` / ``-1`` = 永不卸载)。
    #
    # 注意:这只影响 **embedding** 模型;chat 模型(ChatOllama)走自己的
    # keep_alive,不在这里配。
    OLLAMA_EMBED_KEEP_ALIVE: str = "30m"
    # AGENT_CONTEXT_BUDGET_LLM_SUMMARY: 历史摘要用不用**模型**。
    #
    #   False = 确定性摘要(每条取前 120 字预览拼成一条)—— 默认。
    #   True  = 调 agent 自己的模型把更早的对话压成一段话。
    #
    # 默认 False 的理由:降级发生在**请求关键路径**上,再插一次 LLM
    # 调用会把延迟、成本、失败率都翻倍。确定性摘要已经能把历史压掉
    # 90%,而「脉络还在」这个目标它满足得了。
    AGENT_CONTEXT_BUDGET_LLM_SUMMARY: bool = False
    # AGENT_MEMORY_GUARD_MODE: 记忆**写入侧**护栏的模式
    # (见 ``lumen_services/memory_hygiene.py``)——
    #   off   = 完全不扫描(排查用);
    #   warn  = 扫描 + 记日志 + 上报指标,写入照常放行(默认);
    #   block = 扫描 + 命中 block 级结论(密钥 / core 层的指令形状)就拒绝写入。
    #
    # 默认 warn —— **不改变任何现有行为**(写进去的内容一字不改),只把
    # "写了脏东西"这件事变得可见。block 档建议先在 warn 档观察一段时间
    # 再切(误报会直接让写入失败)。
    AGENT_MEMORY_GUARD_MODE: str = "warn"
    # AGENT_MEMORY_HEALTH_ENABLED: 是否给每轮记忆装配算一份「记忆健康快照」
    # (见 ``lumen_services/memory_health.py``)—— 召回命中率、记忆腐化率
    # (rot)、常驻槽位冲突率。
    #
    # **只观测,不改行为**:不裁剪、不重写、不拦截任何记忆,也不动 prompt。
    # 默认开 —— 关掉只是看不到这三个口径,其它一切照旧。
    AGENT_MEMORY_HEALTH_ENABLED: bool = True
    # AGENT_MEMORY_STALENESS_DAYS: 记忆「陈旧」的判定阈值(天)——
    # 召回结果的创建时间超过这个天数就算陈旧。
    #
    # 默认 90,跟 retention 的软删阈值(``DEFAULT_DAYS_SOFT``)对齐:到了
    # 这个年纪记忆大概率已经过期,但**仍然保留** —— 这条只统计,不清理。
    # 0 = 不判定陈旧(不猜阈值)。
    AGENT_MEMORY_STALENESS_DAYS: int = 90
    # AGENT_VERIFIER_ENABLED: 是否在**高风险工具**执行后跑接地校验器
    # (CRITIC,见 lumen_services/agent_verifier.py)。当前覆盖 http 写操作
    # + text2sql —— 有副作用、且结果直接影响答案正确性。
    # 关掉就等于放弃了"工具结果没人核对"。
    AGENT_VERIFIER_ENABLED: bool = True
    # AGENT_VERIFIER_MAX_ROUNDS: 同一个工具最多校验几轮 —— 校验不过就把
    # critique 回给模型让它改参数重试,轮数用满就放行。默认 4(课程建议
    # 1-3 轮,4 是硬上限;再高就该重新设计生成 prompt 了)。
    AGENT_VERIFIER_MAX_ROUNDS: int = 4

    # --- P2-3 情节记忆(反思缓冲区,2026-12-13) ---
    # AGENT_REFLECTION_ENABLED: 是否启用"失败 → 教训 → 下次避开"的
    # 闭环。读路径(把同类任务此前的教训拼进 prompt)和写路径(回合失败
    # 时总结一条教训)都由它控制。关掉就完全回到无情节记忆的状态。
    AGENT_REFLECTION_ENABLED: bool = True
    # AGENT_REFLECTION_TTL_TRIALS: 一条教训能活多少次试次。
    #
    # 课程(phase 14 lesson 03)硬要求:**按试次计数,不按墙钟** ——
    # 按时间过期没法离线重放,评测基线就不可复现了。默认 10。
    AGENT_REFLECTION_TTL_TRIALS: int = 10
    # AGENT_REFLECTION_PROMPT_ITEMS: 注入 prompt 时最多展开几条教训。
    # 课程建议上限 6 —— 再多模型会被"陈年旧账"淹没。超出的折叠成
    # 一条摘要项。
    AGENT_REFLECTION_PROMPT_ITEMS: int = 6

    # --- P2-3c LLM 自反思器(可选,2026-12-13) ---
    # AGENT_REFLECTION_LLM_ENABLED: 是否用**模型**把一次失败翻译成一条
    # 教训(课程 phase 14 lesson 03 的 Self-Reflector)。
    #
    # 默认**关**:确定性模板已经满足课程要求的形状("failed to do X
    # because Y; next time, Z"),零延迟、零成本、行为可复现。LLM 版本
    # 多一次调用,而且输出有随机性 —— 反思会直接拼进后续 prompt,
    # 不确定性会被持续放大。
    AGENT_REFLECTION_LLM_ENABLED: bool = False
    # AGENT_REFLECTION_LLM_MODEL: 自反思器用的模型名;留空就沿用
    # agent 的模型(另起一个 temperature=0 的实例)。
    AGENT_REFLECTION_LLM_MODEL: str = ""
    # AGENT_REFLECTION_LLM_TEMPERATURE: 自反思温度。反思要**可复现**,
    # 所以压到 0。
    AGENT_REFLECTION_LLM_TEMPERATURE: float = 0.0
    # AGENT_REFLECTION_LLM_TIMEOUT_S: 单次自反思调用的超时(秒)——
    # 自反思跑在收尾路径上,不能拖住用户的流式响应。
    AGENT_REFLECTION_LLM_TIMEOUT_S: float = 15.0
    # AGENT_REFLECTION_LLM_MAX_CHARS: 自反思输出的字符上限。
    AGENT_REFLECTION_LLM_MAX_CHARS: int = 500

    class Config:
        env_file = ".env"
        # M39 nitpick 2026-10-04 C4 follow-up: 删除 ``ALGORITHM`` 字段后,
        # 如果 .env 里残留 ``ALGORITHM=xxx``,pydantic v2 默认 forbid 会
        # 拒绝启动。改 ``ignore`` 容忍这种 dev 残留 — secret 字段仍走
        # model_validator 守门,死字段的存在与否不影响安全。生产 .env 应
        # 清理掉死字段,但 dev 期不要求。
        extra = "ignore"

    @model_validator(mode="after")
    def _check_secret_hygiene(self) -> "Settings":
        """Refuse to boot if SECRET / KEY / TOKEN fields still hold dev placeholders.

        Centralises the historical ``EXTERNAL_JWT_SECRET`` guard that
        used to live in ``app.main`` (M14 spec § 5) so every
        ``*_SECRET`` / ``*_KEY`` / ``*_TOKEN`` field on ``Settings`` is
        enforced with the same policy. ``DEBUG=True`` only emits a
        WARNING so the pytest suite can still boot; ``DEBUG=False``
        raises ``ValueError`` to halt the process before it accepts
        traffic — deploying with a guessable JWT signing key or a
        hard-coded WX app_secret cipher is a P0 exposure (see
        ``docs/reviews/2026-10-04-nitpick.md`` C1 + C2).
        """
        # Scan all declared fields. Only string-typed key-shaped names
        # are inspected; ``Optional[str] = None`` keys (e.g. OAuth
        # client secret) and ``str = ""`` defaults representing
        # "feature disabled" are deliberately skipped via the
        # ``not value`` short-circuit.
        bad: list[tuple[str, str]] = []
        for name in type(self).model_fields:
            uname = name.upper()
            if not (
                "_SECRET" in uname
                or uname.endswith("_KEY")
                or "_KEY_" in uname
                or "_TOKEN" in uname
                or uname.endswith("_TOKEN")
            ):
                continue
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                continue
            if any(value.startswith(p) for p in _SECRET_PLACEHOLDER_PREFIXES):
                preview = value[:24] + ("..." if len(value) > 24 else "")
                bad.append((name, preview))
        if not bad:
            return self
        summary = ", ".join(f"{n}={v}" for n, v in bad)
        if self.DEBUG:
            _logging_secret_validator.getLogger("lumen_core.config").warning(
                "SECRET/KEY/TOKEN 字段仍为 dev placeholder (%s); "
                "DEBUG=True 仅 WARN,生产 (DEBUG=False) 会拒绝启动。",
                summary,
            )
        else:
            raise ValueError(
                "SECRET/KEY/TOKEN 字段仍为 dev placeholder,生产环境拒绝启动: "
                f"{summary}; 请通过环境变量覆盖 (例 SECRET_KEY=...)"
            )
        return self


settings = Settings()
