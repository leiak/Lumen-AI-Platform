import os
import uuid
import tempfile
import json
import asyncio
import logging
from dataclasses import asdict
from datetime import datetime

# P0-2(2026-12-12):单智能体回合的运行 / 步骤落库
from lumen_services.agent_trace import AgentTraceWriter, load_steps_payload
from lumen_models.agent_run import AgentRunState
# P0-3(2026-12-12):agent 透明度 SSE 事件的载荷构造器
from lumen_services.agent_events import (
    build_step_event,
    build_tool_call_event,
    build_tool_result_event,
)

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile, File
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from lumen_core.database import get_db
from lumen_core.llm_call_context import (
    LLMCallContext,
    set_call_context,
    reset_call_context,
    patch_call_context,
)
from lumen_core.embedding_call_context import (
    EmbeddingCallContext,
    set_embedding_context,
    reset_embedding_context,
    patch_embedding_context,
)
from lumen_api.v1.auth import get_current_user
from lumen_models.user import User
from lumen_schemas.chat import (
    Message, ConversationCreate, ConversationResponse, ChatRequest,
    ConversationUpdate, UploadResult,
    RecommendSkillsRequest,
    SkillRecommendationItem,
)
from lumen_services.chat_service import ChatService
from lumen_services.agent_service import AgentService
from lumen_services.memory_service import memory_service
from lumen_api.v1.memory import verify_conversation
from lumen_api.sse import SSE_HEADERS
from lumen_services.document_parser import DocumentParser
from lumen_services.chat_features import ChatFeatureService
from lumen_services.skill_recommender import SkillRecommender
# S0(2026-12-17 上下文账本):只观测 —— 把拼好的 prompt 按段计量。
from lumen_services.context_ledger import (
    apply_ledger_to_span,
    build_ledger_from_chars,
    observe_ledger,
)
# S3(2026-12-17 记忆健康):只观测 —— 召回命中率 / 腐化率 / 冲突率。
from lumen_services.memory_health import apply_memory_health_to_span
from lumen_core.config import settings
from lumen_models.chat import Conversation, Message as MessageModel
from lumen_schemas.common import SingleResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chat", tags=["chat"])


def _serialize_conversation(conv: Conversation, agent_name: Optional[str]) -> ConversationResponse:
    """Build a ConversationResponse for one row.

    ``agent_name`` is a *joined* column (LEFT JOIN agents) and does not
    exist on the Conversation ORM model, so Pydantic's
    ``from_attributes=True`` cannot see it — passing the ORM row
    directly would silently leave ``agent_name=None`` in the response.
    Endpoints MUST pass the joined name explicitly. Pass ``None`` when
    the conv has no agent or the agent row was deleted.
    """
    return ConversationResponse(
        id=conv.id,
        title=conv.title,
        agent_id=conv.agent_id,
        agent_name=agent_name,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
    )


def _build_assistant_meta(ctx, request: ChatRequest, answer: str = "") -> dict:
    """Build the JSON-serializable metadata dict for an assistant message.

    The frontend reads this off `message.metadata` to render citations
    and the web-search-failure notice. SearchResult is a dataclass and
    must be converted via `asdict` before json.dumps.

    P2-2:``answer`` 是本轮模型回答的正文 —— 从里面解析出**实际出现过**
    的引用标记(``[记忆#12]`` / ``[知识#3]`` / ``[网页#2]``),前端只给
    这些加可点角标。解析是确定性正则,不调 LLM(lesson 38)。
    """
    from lumen_schemas.citations import extract_markers

    meta: dict = {}
    if request.enable_web_search:
        meta["search_status"] = ctx.search_status
    if ctx.sources:
        meta["sources"] = [asdict(s) for s in ctx.sources]
    if ctx.skill_names:
        meta["skills"] = ctx.skill_names
    # P2-1b:记忆引用(引用契约)—— 模型回答里的 [记忆#<block_id>] 对应这里
    # 的一条,前端据此溯源到具体记忆块。
    if getattr(ctx, "memory_citations", None):
        meta["memory_citations"] = ctx.memory_citations
    # P2-2:统一引用清单(记忆 / 知识库 / 联网搜索)—— 前端按 citation_id
    # 把正文里的角标和这里对上。旧的 sources / memory_citations 保留,
    # 老前端不受影响。
    if getattr(ctx, "citations", None):
        meta["citations"] = ctx.citations
    markers = extract_markers(answer or "")
    if markers:
        meta["citation_markers"] = markers
    return meta


def _build_done_event(
    assistant_meta: dict,
    conversation_id: int,
    stop_info: Optional[Dict[str, Any]] = None,
) -> dict:
    """The final SSE event of /chat/stream.

    Carries the assistant metadata so the frontend can patch its
    local message state with `search_status`, `sources`, and `skills`
    immediately after the stream ends, without needing a DB re-fetch.
    The MessageBubble component reads these off `message.metadata`.

    P0-4: also carries `stop_reason` / `truncated` when the agent loop
    reported why it stopped (budget exhausted / no progress).
    """
    payload: dict = {
        "type": "done",
        "content": "",
        "done": True,
        "conversation_id": conversation_id,
    }
    if assistant_meta.get("search_status") is not None:
        payload["search_status"] = assistant_meta["search_status"]
    if assistant_meta.get("sources"):
        payload["sources"] = assistant_meta["sources"]
    if assistant_meta.get("skills"):
        payload["skills"] = assistant_meta["skills"]
    if assistant_meta.get("memory_citations"):
        payload["memory_citations"] = assistant_meta["memory_citations"]
    # P2-2:统一引用清单 + 正文里实际出现过的引用标记。
    #
    # 标记是**正文解析**出来的(确定性正则,不调 LLM)—— 前端只给
    # "确实出现过 + 清单里有对应条目"的标记加角标;模型编出来的
    # 引用号(幻觉)会落在清单之外,前端就当普通文本。
    if assistant_meta.get("citations"):
        payload["citations"] = assistant_meta["citations"]
    if assistant_meta.get("citation_markers"):
        payload["citation_markers"] = assistant_meta["citation_markers"]
    if stop_info:
        payload["stop_reason"] = stop_info.get("stop_reason")
        payload["truncated"] = bool(stop_info.get("truncated"))
    return payload


@router.post("/recommend-skills", response_model=SingleResponse[List[SkillRecommendationItem]])
async def recommend_skills(
    body: RecommendSkillsRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """推荐适合当前消息的已安装技能（关键词匹配 + LLM 语义判断）。

    返回最多 5 个推荐技能，按置信度从高到低排序。
    前端在用户点击发送后调用此接口，有推荐则弹确认框。
    """
    recommender = SkillRecommender(db=db, user=current_user)
    results = recommender.recommend(body.message, top_k=5)
    return SingleResponse(data=[
        SkillRecommendationItem(
            skill_id=r.skill_id,
            marketplace_skill_id=r.marketplace_skill_id,
            name=r.name,
            description=r.description,
            reason=r.reason,
            confidence=r.confidence,
            match_type=r.match_type,
        )
        for r in results
    ])


@router.get("/conversations", response_model=SingleResponse[List[ConversationResponse]])
async def list_conversations(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # SQL outer join pulls agents.name in one round-trip; avoids N+1 from
    # Python-side joins and doesn't require adding a `relationship` to the
    # Conversation model (keeps blast radius minimal).
    from lumen_models.agent import Agent
    rows = (
        db.query(Conversation, Agent.name)
        .outerjoin(Agent, Conversation.agent_id == Agent.id)
        .filter(
            Conversation.tenant_id == current_user.tenant_id,
            Conversation.user_id == current_user.id,
            Conversation.deleted_at.is_(None),
        )
        .order_by(Conversation.updated_at.desc())
        .all()
    )
    out = [
        _serialize_conversation(c, agent_name)  # agent_name is None on LEFT JOIN miss
        for (c, agent_name) in rows
    ]
    return SingleResponse(data=out)

@router.post("/conversations", response_model=SingleResponse[ConversationResponse])
async def create_conversation(
    data: ConversationCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    conv = Conversation(
        title=data.title or "新对话",
        agent_id=data.agent_id,
        user_id=current_user.id,
        tenant_id=current_user.tenant_id
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)

    # Fetch the joined agent_name explicitly. The Conversation ORM has
    # no `agent_name` column, so Pydantic's from_attributes would
    # silently leave it None on the response (silent data loss — see
    # MEMORY.md "Pydantic 静默丢弃未知字段"). A scalar() lookup is
    # cheaper than an outerjoin for a single row.
    agent_name: Optional[str] = None
    if conv.agent_id is not None:
        from lumen_models.agent import Agent
        agent_name = (
            db.query(Agent.name)
            .filter(Agent.id == conv.agent_id)
            .scalar()
        )

    return SingleResponse(data=_serialize_conversation(conv, agent_name))

@router.get("/conversations/{conv_id}/messages", response_model=SingleResponse[List[Message]])
async def get_messages(
    conv_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # Check conversation belongs to user
    conv = db.query(Conversation).filter(
        Conversation.id == conv_id,
        Conversation.user_id == current_user.id,
        Conversation.tenant_id == current_user.tenant_id
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")

    msgs = db.query(MessageModel).filter(
        MessageModel.conversation_id == conv_id
    ).order_by(MessageModel.created_at.asc()).all()
    return SingleResponse(data=msgs)

@router.post("/stream")
async def chat_stream(
    request: ChatRequest,
    fastapi_request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    # M26 trace_id is established INSIDE the generator below — the
    # generator runs after this function returns (StreamingResponse
    # iterates the generator in a later step), so any context set at
    # the function level would be cleared by the outer try/finally
    # before the LLM call happens. We capture the trace_id here so
    # the generator can re-attach the same context.
    trace_id = str(uuid.uuid4())
    request_ip = (fastapi_request.client.host if fastapi_request.client else None)
    user_agent = fastapi_request.headers.get("user-agent")

    async def generate():
        # M26: re-establish the per-request LLMCallContext inside the
        # generator so the LoggingChatModel wrapper in model_loader
        # writes one row per LLM call. The context is reset at the end
        # of the generator (try/finally) so the token doesn't leak.
        ctx_token = set_call_context(LLMCallContext(
            call_id=trace_id,  # root call_id == trace_id for the dashboard chat path
            trace_id=trace_id,
            parent_call_id=None,
            call_type="chat",
            call_index=0,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            username=current_user.username,
            client_app="dashboard",
            request_ip=request_ip,
            user_agent=user_agent,
        ))
        # M27: parallel embedding context so KB retrieval calls inside
        # ``feats.prepare()`` (step 4 = KB RAG) write embedding rows that
        # share this trace_id with the LLM rows for trace timeline UI.
        # Generate a separate call_id so the embedding row is distinct
        # from the LLM row.
        emb_ctx_token = set_embedding_context(EmbeddingCallContext(
            call_id=str(uuid.uuid4()),
            trace_id=trace_id,  # SAME trace as LLM
            parent_call_id=trace_id,  # nested under the chat trace root
            call_type="kb_retrieval",
            call_index=0,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            username=current_user.username,
            client_app="dashboard",
            request_ip=request_ip,
            user_agent=user_agent,
        ))
        # Phase 1 Group B 4.4 Day 3 (2026-09-05): chat.endpoint root span。
        # 在 generator 内(非 endpoint 层)起 — Phase 0 已 ship 注释解释了
        # 为什么不在 endpoint 层(StreamingResponse 后 outer try/finally 会在
        # LLM 调用前清掉 context)。span 作为 chat.stream / llm.chat 的 parent。
        from opentelemetry import trace as _otel_trace

        _endpoint_span = _otel_trace.get_tracer("lumen.manual").start_span(
            "chat.endpoint",
            attributes={
                "chat.endpoint": "/chat/stream",
                "chat.user_id": current_user.id,
                "chat.tenant_id": current_user.tenant_id,
                "chat.conversation_id": (
                    int(request.conversation_id) if request.conversation_id else -1
                ),
                "chat.agent_id": (
                    int(request.agent_id) if request.agent_id else -1
                ),
                "chat.status": "running",
                # --- gen_ai.* 语义约定(P0-1,2026-12-12) ---
                # /chat/stream 是一次完整的 agent 回合。
                # 注意:项目自己的 chat.* attribute 用 -1 表示"没有",
                # gen_ai.* 是开放属性,后端按存在性过滤,所以这里只在
                # 真的有值时才写,不写 -1 这种假值。
                "gen_ai.operation.name": "invoke_agent",
                **(
                    {"gen_ai.conversation.id": str(int(request.conversation_id))}
                    if request.conversation_id
                    else {}
                ),
                **(
                    {"gen_ai.agent.id": str(int(request.agent_id))}
                    if request.agent_id
                    else {}
                ),
            },
        )
        # 把 OTel trace_id 同步到 contextvar,让老 LLMCallLog.trace_id
        # 跟 OTel span trace_id 对齐(back-compat)
        try:
            from lumen_core.tracing_decorator import _set_contextvar_from_span
            _set_contextvar_from_span(_endpoint_span)
        except Exception:  # noqa: BLE001
            pass
        # 把 endpoint 自己的 trace_id(32-hex)写到 contextvar,这样后续
        # 嵌套的 chat.stream / llm.chat / retrieval.search / embedding.generate
        # span 都用同一个 trace_id,contextvar 优先保证 LLMCallLog.trace_id 一致
        from lumen_core.tracing import set_trace_id as _set_tid
        try:
            sc = _endpoint_span.get_span_context()
            if sc.is_valid:
                _set_tid(format(sc.trace_id, "032x"))
        except Exception:  # noqa: BLE001
            pass

        import time as _time
        _endpoint_t0 = _time.monotonic()
        _endpoint_status = "completed"
        # P0-2(2026-12-12):本回合的落库器。建在 feature 预处理之后
        # (那时才知道挂了哪些工具),收尾在 finally 里。
        agent_writer: Optional[AgentTraceWriter] = None
        # 模型失败的原始报错 —— 收尾时写进 agent_runs 的 error_type /
        # error_message,便于评测时归因。定义在 try 外面,保证 finally
        # 里一定拿得到。
        _llm_error: Optional[str] = None
        # P0-4(2026-12-12):agent 循环的停止原因(model_done /
        # budget_exhausted / no_progress)。收尾时写进 agent_runs.extra,
        # 也随 done 事件带给前端。None = 这一轮还没拿到停止信号。
        _stop_info: Optional[Dict[str, Any]] = None
        # P2-3(2026-12-13):本回合的失败痕迹收集器 —— 收尾时总结成一条
        # 教训写进情节记忆。只收集事实,判断交给 reflection_buffer。
        #
        # 局部 import + 兜底:这个 import 万一失败,聊天照常跑,
        # 只是没有情节记忆(它是增强,不是前提)。
        _failure_collector = None
        try:
            from lumen_services.reflection_buffer import RunFailureCollector

            _failure_collector = RunFailureCollector()
        except Exception:  # noqa: BLE001
            logger.debug("情节记忆收集器初始化失败; ignored", exc_info=True)

        # P2-3c:聊天服务(收尾时用来构造 LLM 自反思器)。定义在 try 外面,
        # 保证 finally 里一定拿得到 —— 哪怕构造本身失败了。
        service: Optional[Any] = None
        # conv_id 要等会话创建/解析完才知道 —— 而 LLMCallContext 是在
        # generator 开头就装上的(那时 conversation_id 还不存在)。
        # LLMCallContext / EmbeddingCallContext 都是 NamedTuple(不可变),
        # 只能整体替换一次:这里记下 patch 的 token,收尾时先 reset 它
        # 再 reset 原 token(逆序 reset 才不会把旧值留下来)。
        _ctx_patch_token: Optional[Any] = None
        _emb_patch_token: Optional[Any] = None
        # S0(2026-12-17 上下文账本):账本 patch 的 token —— 同样要逆序 reset。
        _ledger_patch_token: Optional[Any] = None

        try:
            service = ChatService()
            agent_service = AgentService()

            # 鲁棒性补丁:request.agent_id 为空时,从 conversation_id 自动加载
            # conv.agent_id。前端漏发也能正确工作。Pydantic BaseModel 默认 mutable,
            # 改 request.agent_id 之后 line 130 的 if request.agent_id 分支自然走对。
            if not request.agent_id and request.conversation_id:
                existing_conv = (
                    db.query(Conversation)
                    .filter(
                        Conversation.id == request.conversation_id,
                        Conversation.tenant_id == current_user.tenant_id,
                        # ⚠️ 必须带 user_id —— 只按 tenant 过滤等于同租户任意
                        # 用户都能拿到别人的会话(2026-12-22 隔离审查发现)。
                        # 团队路径的等价过滤见 ``lumen_services/agents/team.py``
                        # ``resolve_team_conversation``(那里还额外卡 team_id)。
                        Conversation.user_id == current_user.id,
                    )
                    .first()
                )
                if existing_conv and existing_conv.agent_id:
                    logger.info(
                        "[chat/stream] auto-resolved agent_id=%s from conv %s",
                        existing_conv.agent_id, request.conversation_id,
                    )
                    request.agent_id = existing_conv.agent_id

            # Load agent model config if agent_id is provided
            model_type = "ollama"
            model_name = "qwen2.5:7b"
            base_url = None
            api_key = None
            temperature = 0.7
            # S5:agent 对象 —— per-agent 的上下文预算开关
            # (``agents.context_budget_enforced`` 三态)要从它身上读。
            agent = None

            if request.agent_id:
                from lumen_models.agent import Agent
                agent = db.query(Agent).filter(
                    Agent.id == request.agent_id,
                    Agent.tenant_id == current_user.tenant_id
                ).first()
                if not agent:
                    logger.warning(
                        "Agent %s not found for tenant %s, falling back to defaults",
                        request.agent_id, current_user.tenant_id,
                    )
                else:
                    model_name = agent.model_name or "qwen2.5:7b"
                    # Agent.temperature is Integer, ensure proper type handling for float
                    temperature = float(agent.temperature) if agent.temperature is not None else 0.7

                    # Get model config from database instead of hardcoded values
                    model_config = agent_service._get_model_config(db, model_name, current_user.tenant_id)
                    if model_config:
                        model_type = model_config.model_type or model_type
                        base_url = model_config.base_url
                        api_key = model_config.api_key
                        # Use model_config temperature as fallback if agent temperature not set
                        if agent.temperature is None and model_config.temperature is not None:
                            temperature = float(model_config.temperature)

                    # Set the model on service
                    service.set_model(
                        model_type=model_type,
                        model_name=model_name,
                        base_url=base_url,
                        api_key=api_key,
                        temperature=temperature,
                    )
            else:
                # No agent selected: fall back to the tenant's default model config
                # (the one with is_default=1 in model_configs). Without this we'd
                # use the hardcoded ChatOllama default and fail to connect to a
                # possibly-missing local Ollama.
                from lumen_models.model_config import ModelConfig
                default_cfg = db.query(ModelConfig).filter(
                    ModelConfig.tenant_id == current_user.tenant_id,
                    ModelConfig.is_default.is_(True),
                    ModelConfig.is_active.is_(True),
                ).first()
                if default_cfg:
                    service.set_model(
                        model_type=default_cfg.model_type,
                        model_name=default_cfg.model_name,
                        base_url=default_cfg.base_url,
                        api_key=default_cfg.api_key,
                        temperature=default_cfg.temperature or 0.7,
                    )
                    # P0-2:本地变量也要跟着更新 —— agent_runs 记录的是
                    # "这一回合实际用的模型",不能还是那个写死的默认值。
                    model_type = default_cfg.model_type or model_type
                    model_name = default_cfg.model_name or model_name

            # P1-3(2026-12-15):裁判(critic)模型可以单独配 —— 更便宜 / 更冷。
            # 管理员在「模型配置」里勾了「用作校验器模型」才会命中;没勾就
            # 保持旧行为(校验器用 agent 的模型,温度 0)。裁判没配不该让
            # 聊天挂掉,所以整段包 try。
            try:
                from lumen_services.model_roles import apply_verifier_model
                apply_verifier_model(
                    service, db, tenant_id=current_user.tenant_id,
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "解析校验器模型失败,退回 agent 模型", exc_info=True
                )

            try:
                # Get or create conversation
                conv_id = request.conversation_id
                if not conv_id:
                    conv = Conversation(
                        title=request.message[:50],
                        user_id=current_user.id,
                        tenant_id=current_user.tenant_id,
                        agent_id=request.agent_id
                    )
                    db.add(conv)
                    db.commit()
                    db.refresh(conv)
                    conv_id = conv.id
                else:
                    # Reuse existing conv. If it still has the placeholder title
                    # (set by POST /chat/conversations when the user clicked
                    # "新建对话"), upgrade it to the first message so the sidebar
                    # shows something meaningful instead of "新对话" forever.
                    existing = db.query(Conversation).filter(
                        Conversation.id == conv_id,
                        Conversation.tenant_id == current_user.tenant_id,
                        # ⚠️ 同上:必须卡 user_id。否则同租户的用户 B 传 A 的
                        # conversation_id 就能 —— 往 A 的会话里写消息(写穿透)、
                        # 把 A 的全部历史当成 LLM history 注入 prompt(读穿透,
                        # 模型可能把 A 的私密内容复述给 B)、还会覆盖 A 的标题。
                        Conversation.user_id == current_user.id,
                    ).first()
                    if existing is None:
                        # ⚠️ 查不到就必须**停下来**,不能继续用请求里的
                        # conversation_id。查不到有三种情况:不属于本租户、
                        # 不属于当前用户、会话根本不存在 —— 三种都不该
                        # 让请求带着这个 id 往下走(否则等于按客户端传参
                        # 往别人的会话里写消息 / 读别人的历史)。
                        # 统一按 404 回,不区分「不存在」和「不是你的」——
                        # 防枚举。
                        logger.warning(
                            "[chat/stream] 会话 %s 不存在或不属于当前用户(tenant=%s user=%s),拒绝复用",
                            conv_id, current_user.tenant_id, current_user.id,
                        )
                        yield (
                            "data: "
                            + json.dumps(
                                {
                                    "type": "error",
                                    "content": "对话不存在或无权访问 / Conversation not found or not accessible",
                                    "done": True,
                                },
                                ensure_ascii=False,
                            )
                            + "\n\n"
                        )
                        return
                    if not existing.title or existing.title == "新对话":
                        existing.title = request.message[:50]
                        db.commit()

                # 会话 id 到这一步才确定 —— 把它补进已装好的 LLM / embedding
                # context,否则 llm_call_logs.conversation_id 全是 NULL,
                # 事后没法把一次 LLM 调用跟会话对上(2026-12-15 修)。
                _ctx_patch_token = patch_call_context(
                    conversation_id=conv_id,
                    agent_id=request.agent_id,
                )
                _emb_patch_token = patch_embedding_context(
                    conversation_id=conv_id,
                    agent_id=request.agent_id,
                )

                # Save user message
                user_msg = MessageModel(
                    conversation_id=conv_id,
                    role="user",
                    content=request.message
                )
                db.add(user_msg)
                db.commit()

                # Add to memory
                memory_service.add_message(conv_id, "user", request.message, current_user.tenant_id, db=db)

                # Get history
                history_msgs = db.query(MessageModel).filter(
                    MessageModel.conversation_id == conv_id
                ).order_by(MessageModel.created_at.asc()).all()
                history = [{"role": m.role, "content": m.content} for m in history_msgs[:-1]]
            except Exception as e:
                _endpoint_status = "error"
                yield f"data: {json.dumps({'type': 'error', 'content': f'Database error: {str(e)}', 'done': True})}\n\n"
                return

            # —— Feature preprocessing pipeline ——
            try:
                # M38.2.x v2: 透传 user 让 KB RAG 做 per-KB ``kb.read`` 过滤
                feats = ChatFeatureService(db, current_user.tenant_id, user=current_user)
                # M21: pass agent_id so step 4 (KB RAG context) runs.
                # ``request.agent_id`` was auto-resolved from the conversation
                # at the top of this function (see M14 logic) — passing it
                # through here is the single switch for /chat/stream KB
                # injection. None is also fine (no agent bound -> no KB).
                ctx = feats.prepare(
                    history,
                    request,
                    agent_id=request.agent_id,
                    # P2-1b:会话作用域的记忆靠 conversation_id 定位 ——
                    # 少了它,session scope 的记忆永远读不到。
                    conversation_id=conv_id,
                    # S5:per-agent 的上下文预算开关要从 agent 身上读
                    # (三态:NULL 继承全局 / True 强制开 / False 强制关)。
                    agent=agent,
                )

                # Persist attachment metadata (name/size/mime only — NOT content_text)
                if request.attachments:
                    user_msg_meta = {
                        "attachments": [
                            {"name": a.name, "size": a.size, "mime_type": a.mime_type}
                            for a in request.attachments
                        ]
                    }
                    user_msg.msg_metadata = json.dumps(user_msg_meta, ensure_ascii=False)
                    db.commit()

                # S0(2026-12-17 上下文账本):整条 prompt 拼好了,现在才算得出
                # 它有多大、被谁占满了。分段是**装配期**打的标
                # (``chat_features.prepare()`` 里的 ``section_map``),
                # 不是事后拿正则猜的。
                #
                # **只观测**:不动 prompt、不动模型输入、不动输出。账本会
                # 落进 ``llm_call_logs.context_ledger``,并打到 Prometheus。
                # 装配/上报失败只告警 —— 观测不该把对话带崩(H5)。
                if settings.AGENT_CONTEXT_LEDGER_ENABLED:
                    try:
                        _ledger = build_ledger_from_chars(
                            ctx.section_map,
                            tools=ctx.tools,
                            budget_tokens=settings.AGENT_CONTEXT_BUDGET_TOKENS,
                        )
                        _ledger_patch_token = observe_ledger(_ledger)
                        apply_ledger_to_span(_ledger, _endpoint_span)
                    except Exception:  # noqa: BLE001
                        logger.debug("上下文账本装配失败; ignored", exc_info=True)

                # S3(2026-12-17 记忆健康):本轮记忆有多新、多冲突、召回得
                # 动不动 —— 挂到 span 上,便于在 trace 里看"模型是不是引用
                # 了一条过期记忆"。
                #
                # **只观测**:不改 prompt、不改输出。Prometheus 那边已经在
                # ``build_memory_context`` 里上报过了,这里只补 span 属性。
                if settings.AGENT_MEMORY_HEALTH_ENABLED and ctx.memory_health:
                    try:
                        apply_memory_health_to_span(
                            ctx.memory_health, _endpoint_span
                        )
                    except Exception:  # noqa: BLE001
                        logger.debug("记忆健康写入 span 失败; ignored", exc_info=True)
            except Exception as e:
                _endpoint_status = "error"
                yield f"data: {json.dumps({'type': 'error', 'content': f'Feature prep error: {str(e)}', 'done': True})}\n\n"
                return

            # P2-1c:raw write —— 把这一轮写进 recall 层(session 作用域),
            # 之后即使上下文被截断,agent 还能召回"用户之前说过什么"。
            # 不调 LLM(lesson 08:主 agent 只做原始写,总结一律后置)。
            #
            # 放在 prepare() **之后**是有意的:本轮的用户消息已经在 prompt 里
            # 当 HumanMessage 了,再召回一遍既浪费 token 又会让模型给当前
            # 这句话挂一个莫名其妙的引用号。
            #
            # 局部 import:本文件的顶层 import 段在 logger 定义之后(整段
            # 都被 ruff 记成 E402),再加一行只会让 lint 错误变多 —— 这里
            # 跟文件里其它局部 import(如 ``from lumen_models.agent import
            # Agent``)保持一致。
            from lumen_services.memory_context import record_turn

            record_turn(
                db,
                tenant_id=current_user.tenant_id,
                conversation_id=conv_id,
                turn_id=getattr(user_msg, "id", None),
                role="user",
                content=request.message,
            )

            # Stream response
            full_response = ""
            try:
                # P0-2(2026-12-12):落库这一回合的运行记录 + 步骤明细。
                # run_id 用 trace_id —— 和 llm_call_logs.trace_id 同源,
                # 后面按 trace 就能把"模型调用"和"agent 步骤"join 起来。
                # 写失败只告警(AgentTraceWriter 内部兜底),观测数据不阻塞聊天。
                agent_writer = AgentTraceWriter(
                    run_id=trace_id,
                    tenant_id=current_user.tenant_id,
                    user_id=current_user.id,
                    conversation_id=conv_id,
                    agent_id=request.agent_id,
                    message_id=getattr(user_msg, "id", None),
                    trigger="chat",
                    model_name=model_name,
                    model_type=model_type,
                    tool_count=len(ctx.tools or []),
                )
                agent_writer.start()

                # P0-3(2026-12-12):agent 透明度事件走一条独立队列。
                #
                # 为什么不让 service 直接 yield 事件?service 的产出是纯文本
                # chunk,改成 yield dict 会波及所有调用方(widget / team /
                # 既有单测)。而"在回调里 yield"在 Python 里做不到 ——
                # 生成器的 yield 只能出现在生成器函数体内。
                #
                # 所以:service 跑在一个 producer task 里,回调把事件塞进
                # asyncio.Queue;主生成器消费队列并把事件转成 SSE。
                # 这样顺序是真的 —— 工具还在跑的时候,"tool_call" 事件
                # 已经推给浏览器了,而不是等工具跑完才一起倒出来。
                _queue: asyncio.Queue = asyncio.Queue()

                def _emit(kind: str, payload: Any) -> None:
                    _queue.put_nowait((kind, payload))

                def _on_llm_step(step: Dict[str, Any]) -> None:
                    # 模型这一轮失败 → 整个回合算失败。
                    #
                    # 为什么要在回调里改 _endpoint_status:chat_service
                    # 内部把模型异常吞掉并以 "Error: ..." 正文返回,端点
                    # 看不到异常,只会以为这一轮成功了 —— 之前 401 的失败
                    # 在 agent_runs 里就记成了 success。
                    #
                    # 工具失败**不**降级:模型可能自己纠正过来,那一轮
                    # LLM 仍然是好的。
                    nonlocal _endpoint_status, _llm_error
                    if step.get("ok") is False:
                        _endpoint_status = "error"
                        _llm_error = step.get("error") or "llm call failed"
                    # 落库 + 推前端,两件事互不牵连
                    try:
                        agent_writer.record_llm_step(step)
                    except Exception:  # noqa: BLE001
                        logger.debug("agent_steps 写入失败; ignored", exc_info=True)
                    _emit("step", build_step_event(step))

                def _on_tool_call(call: Dict[str, Any]) -> None:
                    _emit("tool_call", build_tool_call_event(call))

                def _on_tool_step(step: Dict[str, Any]) -> None:
                    try:
                        agent_writer.record_tool_step(step)
                    except Exception:  # noqa: BLE001
                        logger.debug("agent_steps 写入失败; ignored", exc_info=True)
                    # P2-3:记下失败痕迹 —— 收尾时总结成一条教训。
                    #
                    # 工具报错 ≠ 回合失败:模型可能自己纠正过来了。
                    # 这里只**记录**,不判定 —— 判定留给 reflection_buffer
                    # (优先挑校验不通过 / 工具报错这类根因)。
                    _failure_collector.record_tool_step(step)
                    _emit("tool_result", build_tool_result_event(step))

                def _on_stop(signal: Any) -> None:
                    # P0-4:记录这一轮为什么停 —— 自然结束 / 撞了轮次预算 /
                    # 工具在空转。评测基线要靠它区分"跑完了"和"被掐了"。
                    nonlocal _stop_info
                    try:
                        raw = signal.to_dict()
                    except Exception:  # noqa: BLE001
                        raw = {"reason": str(signal)}
                    _stop_info = {
                        "stop_reason": raw.get("reason"),
                        "truncated": bool(raw.get("truncated")),
                        "tool_rounds": raw.get("tool_rounds"),
                        "detail": raw.get("detail"),
                    }
                    logger.debug(
                        "agent 停止原因=%s truncated=%s",
                        _stop_info.get("stop_reason"),
                        _stop_info.get("truncated"),
                    )

                async def _produce() -> None:
                    try:
                        # M16: pass tools from PreparedContext to chat_service
                        # for function calling (script / http skills).
                        async for chunk in service.stream_chat_messages(
                            ctx.messages, tools=ctx.tools,
                            on_llm_step=_on_llm_step,
                            on_tool_step=_on_tool_step,
                            on_tool_call=_on_tool_call,
                            on_stop=_on_stop,
                        ):
                            _emit("content", chunk)
                    except Exception as e:  # noqa: BLE001
                        _emit("error", e)
                    finally:
                        _emit("end", None)

                _producer = asyncio.create_task(_produce())
                try:
                    while True:
                        kind, payload = await _queue.get()
                        if kind == "end":
                            break
                        if kind == "content":
                            full_response += payload
                            yield (
                                "data: "
                                + json.dumps(
                                    {"type": "content", "content": payload, "done": False}
                                )
                                + "\n\n"
                            )
                        elif kind == "tool_call":
                            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                        elif kind == "tool_result":
                            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                        elif kind == "step":
                            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                        elif kind == "error":
                            _endpoint_status = "error"
                            yield (
                                "data: "
                                + json.dumps(
                                    {"type": "error", "content": f"LLM error: {str(payload)}", "done": True}
                                )
                                + "\n\n"
                            )
                            return
                finally:
                    # 客户端中途断开时 producer 可能还在跑 —— 收掉,别泄漏 task
                    if not _producer.done():
                        _producer.cancel()
                    else:
                        try:
                            _producer.exception()
                        except Exception:  # noqa: BLE001
                            pass
            except Exception as e:
                _endpoint_status = "error"
                yield f"data: {json.dumps({'type': 'error', 'content': f'LLM error: {str(e)}', 'done': True})}\n\n"
                return

            # Phase 1 Group B 4.4 Day 3 (2026-09-05): chat.endpoint span 上写
            # completion_chars + model。content 不写(PII 安全)。
            try:
                _endpoint_span.set_attribute("chat.completion_chars", len(full_response or ""))
                _endpoint_span.set_attribute(
                    "chat.model",
                    getattr(getattr(service, "chat_model", None), "model", None)
                    or getattr(getattr(service, "chat_model", None), "model_name", None)
                    or "unknown",
                )
            except Exception:  # noqa: BLE001
                pass

            # Save assistant message
            try:
                assistant_meta = _build_assistant_meta(ctx, request, full_response or "")
                # P0-3 收尾:把这一回合的 agent 步骤也写进 msg_metadata ——
                # 页面刷新后没有实时 SSE 事件可依,前端只能靠这份落库数据
                # 重画「执行过程」面板(前端读 metadata.agent_steps)。
                if agent_writer is not None:
                    _steps = load_steps_payload(trace_id)
                    if _steps:
                        assistant_meta["agent_steps"] = _steps
                assistant_msg = MessageModel(
                    conversation_id=conv_id,
                    role="assistant",
                    content=full_response,
                    msg_metadata=json.dumps(assistant_meta, ensure_ascii=False) if assistant_meta else None,
                )
                db.add(assistant_msg)
                db.commit()

                # Add to memory
                memory_service.add_message(conv_id, "assistant", full_response, current_user.tenant_id, db=db)

                # P2-1c:助手这一轮同样进 recall 层 —— raw write,不调 LLM。
                record_turn(
                    db,
                    tenant_id=current_user.tenant_id,
                    conversation_id=conv_id,
                    turn_id=getattr(assistant_msg, "id", None),
                    role="assistant",
                    content=full_response,
                )

                # Broadcast chat message completion to Electron clients
                conv_title = db.query(Conversation).filter(
                    Conversation.id == conv_id,
                    Conversation.tenant_id == current_user.tenant_id,
                    Conversation.user_id == current_user.id,
                ).first()
                conv_title_str = conv_title.title if conv_title else "对话"
                try:
                    from lumen_services.electron_service import electron_service
                    await electron_service.broadcast_event_async(
                        "chat_message_received",
                        {
                            "conversation_id": conv_id,
                            "conversation_title": conv_title_str,
                            "preview": full_response[:100] if full_response else "(空回复)",
                            "tenant_id": current_user.tenant_id,
                        },
                    )
                except Exception as broadcast_err:
                    import logging
                    logging.getLogger(__name__).warning(
                        f"Failed to broadcast chat_message_received: {broadcast_err}"
                    )
            except Exception as e:
                logger.error("Failed to save assistant message: %s", e)

            # Final event carries search_status + sources so the frontend
            # can patch the live assistant message without a DB re-fetch.
            done_event = _build_done_event(assistant_meta, conv_id, _stop_info)
            yield f"data: {json.dumps(done_event, ensure_ascii=False)}\n\n"
        finally:
            # P0-2(2026-12-12):收尾 —— 把状态 / 计数 / 用量写回 agent_runs。
            if agent_writer is not None:
                try:
                    agent_writer.finish(
                        status=(
                            AgentRunState.SUCCESS
                            if _endpoint_status == "completed"
                            else AgentRunState.ERROR
                        ),
                        error_type="llm_error" if _llm_error else None,
                        error_message=_llm_error,
                        duration_ms=int((_time.monotonic() - _endpoint_t0) * 1000),
                        # P0-4:把停止原因写进 extra —— 评测基线靠它区分
                        # "跑完了"和"被预算/空转掐断了"。
                        extra=_stop_info,
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("agent_runs 收尾失败; ignored", exc_info=True)

            # P2-3(2026-12-13):把这一回合的结局变成一条教训 ——
            # 同类任务下次开始前,这条教训会拼进 prompt。
            #
            # 只有 agent 真的跑起来才记(agent_writer 非 None)—— 前面
            # 就挂了的请求不算一次试次。
            #
            # 整个块包在 try 里:情节记忆是增强,绝不能因为它把聊天搞挂。
            if agent_writer is not None and _failure_collector is not None:
                try:
                    from lumen_services.reflection_buffer import record_run_reflection

                    # P2-3c:可选的 LLM 自反思器(默认关)。它只是把
                    # "生成正文"这一步换成模型 —— 质量门不变,不合格照样
                    # 回退到确定性模板。
                    _reflector = None
                    try:
                        from lumen_services.reflection_llm import build_reflector

                        _reflector = build_reflector(service)
                    except Exception:  # noqa: BLE001
                        logger.debug("LLM 自反思器构造失败; 用确定性模板", exc_info=True)

                    _stop = _stop_info or {}
                    _reflection_result = record_run_reflection(
                        db,
                        tenant_id=current_user.tenant_id,
                        agent_id=request.agent_id,
                        user_id=current_user.id,
                        task_class=getattr(request, "task_class", None),
                        trial_id=trace_id,
                        outcome=_failure_collector.build_outcome(
                            stop_reason=_stop.get("stop_reason"),
                            tool_rounds=_stop.get("tool_rounds"),
                            llm_error=_llm_error,
                        ),
                        reflector=(
                            _reflector.reflect if _reflector is not None else None
                        ),
                    )
                    if _reflection_result is not None and not _reflection_result.accepted:
                        logger.debug(
                            "本回合未产生教训: reason=%s", _reflection_result.reason
                        )
                except Exception:  # noqa: BLE001
                    logger.debug("情节记忆捕获失败; ignored", exc_info=True)

            # 逆序 reset:先 reset patch token(回到原始 context),再 reset
            # 原始 token(回到 None)。顺序反了会把中间态留在 ContextVar 里。
            if _emb_patch_token is not None:
                try:
                    reset_embedding_context(_emb_patch_token)
                except Exception:  # noqa: BLE001
                    logger.debug("embedding context patch token reset failed; ignored")
            # S0:账本 patch 是最后 set 的,最先 reset(逆序)。
            if _ledger_patch_token is not None:
                try:
                    reset_call_context(_ledger_patch_token)
                except Exception:  # noqa: BLE001
                    logger.debug("context ledger patch token reset failed; ignored")
            if _ctx_patch_token is not None:
                try:
                    reset_call_context(_ctx_patch_token)
                except Exception:  # noqa: BLE001
                    logger.debug("llm context patch token reset failed; ignored")
            reset_call_context(ctx_token)
            reset_embedding_context(emb_ctx_token)
            # Phase 1 Group B 4.4 Day 3 (2026-09-05): chat.endpoint root span 收尾
            try:
                _endpoint_span.set_attribute("chat.status", _endpoint_status)
                _endpoint_span.set_attribute(
                    "chat.duration_ms",
                    int((_time.monotonic() - _endpoint_t0) * 1000),
                )
                if _endpoint_status == "error":
                    from opentelemetry.trace import Status as _St, StatusCode as _Sc
                    _endpoint_span.set_status(_St(_Sc.ERROR, "chat endpoint error"))
            except Exception:  # noqa: BLE001
                logger.debug("chat.endpoint span attr write failed; ignored", exc_info=True)
            finally:
                try:
                    _endpoint_span.end()
                except Exception:  # noqa: BLE001
                    pass

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


ALLOWED_EXTENSIONS = {".txt", ".md", ".pdf", ".docx", ".pptx", ".xlsx"}
MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_CONTENT_TEXT_BYTES = 5 * 1024 * 1024  # 5 MB of extracted text


@router.post("/upload", response_model=SingleResponse[UploadResult])
async def upload_attachment(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """Parse an uploaded file to plain text and return it for the frontend
    to keep in component state. Content is NOT persisted server-side in V1.
    """
    filename = file.filename or "upload"
    ext = ("." + filename.rsplit(".", 1)[-1]).lower() if "." in filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=415,
            detail=f"不支持的文件格式:{ext}。支持:{sorted(ALLOWED_EXTENSIONS)}",
        )

    raw = await file.read()
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"文件过大({len(raw)} bytes),上限 {MAX_UPLOAD_BYTES} bytes",
        )

    # Reuse existing document parser via temp file (it expects a path)
    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
        tmp.write(raw)
        tmp_path = tmp.name
    try:
        parser = DocumentParser()
        result = await asyncio.to_thread(parser.parse, tmp_path)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    content_text = ""
    if isinstance(result, dict):
        content_text = result.get("content") or result.get("text") or ""
        if not content_text and "chunks" in result:
            content_text = "\n\n".join(
                c.get("content", "") for c in result["chunks"] if c.get("content")
            )
    elif isinstance(result, str):
        content_text = result

    if not content_text:
        raise HTTPException(status_code=422, detail="文件解析失败:未提取到文本")

    # Cap in-memory payload at 5MB of text
    if len(content_text.encode("utf-8")) > MAX_CONTENT_TEXT_BYTES:
        raise HTTPException(status_code=413, detail="解析后文本过大(>5MB)")

    return SingleResponse(data=UploadResult(
        file_id=str(uuid.uuid4()),
        name=filename,
        size=len(raw),
        mime_type=file.content_type or "application/octet-stream",
        content_text=content_text,
    ))


@router.patch("/conversations/{conv_id}", response_model=SingleResponse[ConversationResponse])
async def update_conversation(
    conv_id: int,
    data: ConversationUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Change the bound agent of a conversation. Pass agent_id=null to
    unbind (revert to tenant default model config)."""
    conv = verify_conversation(conv_id, current_user, db)

    # M30 P1-5 (per spec §6 risk #3): conversations are bound to EITHER
    # an agent OR a team, never both. PATCH /conversations/{id} only
    # mutates agent_id — if the conv is already team-bound, refuse
    # rather than silently creating a mixed-mode row that nothing
    # else in the system knows how to render. Operators who need to
    # unbind the team should hit the team endpoints, not this one.
    if data.agent_id is not None and conv.team_id is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                "Conversation is bound to an agent team; unbind the team "
                "via the team endpoints before setting agent_id."
            ),
        )

    target_name: Optional[str] = None
    if data.agent_id is not None:
        from lumen_models.agent import Agent
        target = (
            db.query(Agent)
            .filter(
                Agent.id == data.agent_id,
                Agent.tenant_id == current_user.tenant_id,
                Agent.is_active.is_(True),
            )
            .first()
        )
        if not target:
            raise HTTPException(
                status_code=404, detail="Agent not found or inactive",
            )
        target_name = target.name

    conv.agent_id = data.agent_id
    db.commit()
    db.refresh(conv)

    # `target_name` is already None when `data.agent_id` is None (the
    # branch above only sets it on a successful agent lookup), so it
    # can be passed directly to the serializer.
    return SingleResponse(
        data=_serialize_conversation(conv, target_name)
    )


@router.delete("/conversations/{conv_id}", response_model=SingleResponse[None])
async def delete_conversation(
    conv_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Soft-delete a conversation. Sets deleted_at; row preserved for future restore.

    2.1 C.1: hard-delete 由 ``lumen_services.chat_retention.purge_old_chat_conversations``
    cron job 每天 02:37 跑,30d 窗口。audit_logs / llm_call_logs /
    embedding_call_logs 的 conversation_id 引用同时 NULL out(避免 orphan reference)。
    TODO(future): consider clearing MemoryService entries for this conv (out of scope here)
    """
    conv = verify_conversation(conv_id, current_user, db)
    conv.deleted_at = datetime.utcnow()
    db.commit()
    return SingleResponse(message="Deleted successfully")
