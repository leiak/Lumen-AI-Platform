from typing import Any, Dict, List, Optional
import logging
from sqlalchemy.orm import Session, joinedload
from lumen_models.agent import Agent, AgentTool, AgentKnowledgeBase
from lumen_models.user import User
from lumen_models.model_config import ModelConfig
from lumen_models.knowledge import KnowledgeBase
from lumen_schemas.agent import AgentCreate, AgentUpdate
from langchain_core.messages import HumanMessage
from lumen_tools.vector_store_factory import VectorStoreFactory
from lumen_core.model_providers import provider_requires_credentials
from lumen_core.config import settings
from lumen_services.agent_prompt import render_agent_prompt_template
from lumen_services.agent_security import (
    SOURCE_GUARDRAIL_PROMPT,
    SOURCE_RETRIEVED_FILE,
    tag_content,
)
from lumen_services.model_loader import create_chat_model

logger = logging.getLogger(__name__)

# NOTE: the memory / tool_choice helpers live in app.services.agents.*.
# Importing them at module load time would create a circular import
# (agents/__init__.py -> team.py -> app.services.agent_service -> agents.*).
# We import them lazily inside the methods that need them.


class AgentService:
    def __init__(self):
        # No longer cache a single shared vector_store. Each KB has its
        # own embedding model now; chat() picks the right store per KB.
        pass

    def list_agents(self, db: Session, tenant_id: int) -> List[Agent]:
        # M21: joinedload 让 router 序列化时不需要 lazy-load KB refs
        return (
            db.query(Agent)
            .options(
                joinedload(Agent.knowledge_bases).joinedload(AgentKnowledgeBase.knowledge_base)
            )
            .filter(Agent.tenant_id == tenant_id)
            .all()
        )

    def create_agent(
        self, db: Session, tenant_id: int, data: AgentCreate, user: User
    ) -> Agent:
        agent = Agent(
            name=data.name,
            description=data.description,
            prompt_template=data.prompt_template,
            model_name=data.model_name,
            temperature=data.temperature,
            tenant_id=tenant_id,
            # 创建者归属标注(2026-12-22)—— 只是标注,可见性仍只看 tenant_id。
            created_by=user.id if user is not None else None,
            # --- Memory policy (Task 8) ---
            memory_policy=data.memory_policy or "sliding_window",
            memory_window_size=data.memory_window_size if data.memory_window_size is not None else 20,
            memory_max_tokens=data.memory_max_tokens if data.memory_max_tokens is not None else 4000,
            memory_compression=bool(data.memory_compression),
            # --- Tool choice (Task 8) ---
            tool_choice=data.tool_choice or "auto",
            tool_choice_required=bool(data.tool_choice_required),
            allowed_tools=list(data.allowed_tools or []),
            # S5:per-agent 上下文预算强制降级开关(三态)。
            # None → 落库 NULL → 继承全局 ``AGENT_CONTEXT_BUDGET_ENFORCED``
            # → 与 S5 之前行为逐字节相同(H1:默认行为不变)。
            context_budget_enforced=data.context_budget_enforced,
        )
        db.add(agent)
        db.commit()
        db.refresh(agent)

        # Add tools
        if data.tool_names:
            for tool_name in data.tool_names:
                tool = AgentTool(agent_id=agent.id, tool_name=tool_name)
                db.add(tool)

        # Add knowledge bases
        if data.knowledge_base_ids:
            for kb_id in data.knowledge_base_ids:
                akb = AgentKnowledgeBase(agent_id=agent.id, knowledge_base_id=kb_id)
                db.add(akb)

        db.commit()
        db.refresh(agent)
        return agent

    def get_agent(self, db: Session, agent_id: int, tenant_id: int) -> Optional[Agent]:
        # M21: joinedload 让 router 序列化时不需要 lazy-load KB refs
        return (
            db.query(Agent)
            .options(
                joinedload(Agent.knowledge_bases).joinedload(AgentKnowledgeBase.knowledge_base)
            )
            .filter(
                Agent.id == agent_id,
                Agent.tenant_id == tenant_id,
            )
            .first()
        )

    def update_agent(
        self, db: Session, agent_id: int, tenant_id: int, data: AgentUpdate
    ) -> Optional[Agent]:
        agent = self.get_agent(db, agent_id, tenant_id)
        if not agent:
            return None

        # 现有 scalar 字段更新(只更新 AgentUpdate 里显式传入的字段)
        for field in [
            "name", "description", "prompt_template", "model_name",
            "temperature", "is_active", "memory_policy", "memory_window_size",
            "memory_max_tokens", "memory_compression", "tool_choice",
            "tool_choice_required",
        ]:
            value = getattr(data, field, None)
            if value is not None:
                setattr(agent, field, value)
        # allowed_tools 特殊处理:None 表示不动,[] 表示显式清空
        if data.allowed_tools is not None:
            agent.allowed_tools = data.allowed_tools  # type: ignore[assignment]

        # S5:上下文预算强制降级是**三态** ——
        #   不传        = 不动;
        #   true / false = 强制开 / 强制关;
        #   null        = 回到「继承全局开关」。
        #
        # 「值为 None 就不动」那套在这里**不成立** —— 那样就永远回不到
        # 「继承」了。靠 ``model_fields_set`` 区分「没传」和「显式 null」。
        if "context_budget_enforced" in data.model_fields_set:
            agent.context_budget_enforced = data.context_budget_enforced

        # M21: 同步 knowledge_base_ids(差量 — 删旧的增新的,中间层保留)
        if data.knowledge_base_ids is not None:
            existing_ids = {b.knowledge_base_id for b in agent.knowledge_bases}
            new_ids = set(data.knowledge_base_ids)
            # 删:不 list() snapshot 会让 in-place db.delete 跳过尾段
            for binding in list(agent.knowledge_bases):
                if binding.knowledge_base_id not in new_ids:
                    db.delete(binding)
            # 增:校验 KB 存在 + tenant 匹配(防 cross-tenant 注入)
            for kb_id in new_ids - existing_ids:
                kb = db.get(KnowledgeBase, kb_id)
                if kb is None or kb.tenant_id != tenant_id:
                    raise ValueError(f"KB {kb_id} not found or not in tenant")
                agent.knowledge_bases.append(
                    AgentKnowledgeBase(knowledge_base_id=kb_id)
                )

        # M21: 同步 kb_retrieval_config(范围校验)
        if data.kb_retrieval_config is not None:
            cfg = data.kb_retrieval_config
            top_k = cfg.get("top_k", 3)
            rrf_k = cfg.get("rrf_k", 30)
            if not (1 <= int(top_k) <= 10):
                raise ValueError("top_k must be in [1, 10]")
            if not (10 <= int(rrf_k) <= 100):
                raise ValueError("rrf_k must be in [10, 100]")
            agent.kb_retrieval_config = cfg  # type: ignore[assignment]

        db.commit()
        # 显式刷新 knowledge_bases 关系 — 普通 db.refresh 不重载 relationship,
        # 会让 router 序列化时拿到 diff sync 前的旧集合。
        db.refresh(agent, attribute_names=["knowledge_bases"])
        return agent

    def delete_agent(self, db: Session, agent_id: int, tenant_id: int) -> bool:
        agent = self.get_agent(db, agent_id, tenant_id)
        if not agent:
            return False
        db.delete(agent)
        db.commit()
        return True

    def _get_model_config(self, db: Session, model_name: str, tenant_id: int) -> Optional[ModelConfig]:
        """Look up model config by model_name or model_type pattern."""
        # Try exact match on model_name first
        config = db.query(ModelConfig).filter(
            ModelConfig.model_name == model_name,
            ModelConfig.is_active.is_(True),
            (ModelConfig.tenant_id == tenant_id) | (ModelConfig.tenant_id.is_(None))
        ).first()

        if config:
            return config

        # Try matching by model_type pattern (e.g., "minimax" in model_name)
        model_lower = model_name.lower()
        if "minimax" in model_lower:
            config = db.query(ModelConfig).filter(
                ModelConfig.model_type == "minimax",
                ModelConfig.is_active.is_(True),
                (ModelConfig.tenant_id == tenant_id) | (ModelConfig.tenant_id.is_(None))
            ).first()
        elif "gpt" in model_lower or "openai" in model_lower:
            config = db.query(ModelConfig).filter(
                ModelConfig.model_type == "openai",
                ModelConfig.is_active.is_(True),
                (ModelConfig.tenant_id == tenant_id) | (ModelConfig.tenant_id.is_(None))
            ).first()
        elif "claude" in model_lower or "anthropic" in model_lower:
            config = db.query(ModelConfig).filter(
                ModelConfig.model_type == "anthropic",
                ModelConfig.is_active.is_(True),
                (ModelConfig.tenant_id == tenant_id) | (ModelConfig.tenant_id.is_(None))
            ).first()
        elif "glm" in model_lower or "zhipu" in model_lower:
            config = db.query(ModelConfig).filter(
                ModelConfig.model_type == "zhipu",
                ModelConfig.is_active.is_(True),
                (ModelConfig.tenant_id == tenant_id) | (ModelConfig.tenant_id.is_(None))
            ).first()
        elif "ollama" in model_lower:
            config = db.query(ModelConfig).filter(
                ModelConfig.model_type == "ollama",
                ModelConfig.is_active.is_(True),
                (ModelConfig.tenant_id == tenant_id) | (ModelConfig.tenant_id.is_(None))
            ).first()

        return config

    def chat(
        self,
        db: Session,
        agent_id: int,
        tenant_id: int,
        message: str,
        history: Optional[List[Dict[str, Any]]] = None,
        user: Optional[User] = None,
    ) -> str:
        logger.info("[AgentService.chat] agent_id=%s, tenant_id=%s", agent_id, tenant_id)
        agent = self.get_agent(db, agent_id, tenant_id)
        if not agent:
            raise ValueError("Agent not found")
        logger.info("[AgentService.chat] agent found: %s, model=%s", agent.name, agent.model_name)

        # Get knowledge base context
        knowledge_context = ""
        # 检索是否**失败**(异常)—— 和「知识库里没有相关内容」分开。
        # 失败时必须明确告诉模型:手上没有资料,不许拿先验知识冒充文档。
        kb_retrieval_failed = False
        kb_links = db.query(AgentKnowledgeBase).filter(
            AgentKnowledgeBase.agent_id == agent_id
        ).all()
        logger.info("[AgentService.chat] kb_links count: %s", len(kb_links))

        if kb_links:
            kb_ids = [link.knowledge_base_id for link in kb_links]
            # Look up each KB's embedding config and search each store.
            # An agent may be linked to KBs with different embedding
            # models; mixing them in one store would be meaningless.
            try:
                all_results = []
                per_kb_k = max(1, 3 // len(kb_ids))
                # M38.2.x v2: per-KB ``kb.read`` 过滤。``user is None`` 走
                # graceful open(widget visitor / cron / fixture)。
                from lumen_services.permission_service import PermissionService
                _perm_svc = PermissionService() if user is not None else None
                for link in kb_links:
                    kb = db.query(KnowledgeBase).filter(
                        KnowledgeBase.id == link.knowledge_base_id,
                        KnowledgeBase.tenant_id == tenant_id,
                    ).first()
                    if kb is None or kb.embedding_model_config_id is None:
                        continue
                    if _perm_svc is not None and not _perm_svc.check(
                        db, user, "kb.read", kb.workspace_id,
                    ):
                        logger.info(
                            "[AgentService.chat] skip KB %s: user %s no kb.read",
                            kb.id, getattr(user, "id", None),
                        )
                        continue
                    vector_store = VectorStoreFactory.get_store(
                        kb_id=kb.id,
                        model_config_id=kb.embedding_model_config_id,
                        db=db,
                    )
                    per_filter = (
                        f"tenant_id == {tenant_id} and kb_id == {kb.id}"
                    )
                    per_results = vector_store.similarity_search(
                        message, k=per_kb_k, filter_expr=per_filter,
                    )
                    all_results.extend(per_results)
                # Trim back to top k=3.
                results = all_results[:3]
                if results:
                    knowledge_context = "\n\n".join(
                        [r["text"] for r in results]
                    )
                    # P1-4 信任边界:KB 片段是**数据**不是指令。
                    #
                    # 2026-12-17 之前这里是裸拼 —— 检索片段直接进 system
                    # prompt,模型无从分辨"这是知识库里的资料"和"这是用户
                    # 的命令"。一份被投毒的 KB 文档就能改写 agent 的行为,
                    # 而团队图的每个 worker 都走这条管线(state_graph.py
                    # → AgentService.chat)。
                    #
                    # 管线 B(chat_features.py)一直都有这层标签,这里补齐
                    # 让两条管线的信任边界一致。
                    if settings.AGENT_SECURITY_TAGS_ENABLED:
                        knowledge_context = tag_content(
                            knowledge_context, SOURCE_RETRIEVED_FILE
                        )
            except Exception as e:
                # 检索失败不是「非致命的小事」—— 它会让 agent 在零资料的
                # 情况下作答(2026-12-19 事故的形态)。记 ERROR 并把失败
                # 状态带到 system prompt,让模型如实说「检索失败」。
                logger.error(
                    "[AgentService.chat] KB retrieval failed (agent_id=%s): %s",
                    agent_id, e,
                )
                kb_retrieval_failed = True

        # ------------------------------------------------------------------
        # Task 8: apply the agent's memory policy to the chat history.
        # The policy is stored on the Agent row (memory_policy, window size,
        # max tokens, compression flag). When SEMANTIC_COMPRESSION is on
        # we also try an LLM-backed summarizer; otherwise we just keep
        # the last N turns.
        # ------------------------------------------------------------------
        from lumen_services.agents.memory import (
            apply_memory_policy,
            summarize_for_compression,
        )

        summarizer = None
        if (
            (agent.memory_policy or "sliding_window") == "semantic_compression"
            and getattr(agent, "memory_compression", False)
        ):
            def _s(messages):
                return summarize_for_compression(db, agent, messages)
            summarizer = _s

        filtered_history = apply_memory_policy(
            history,
            agent.memory_policy or "sliding_window",
            window_size=agent.memory_window_size,
            max_tokens=agent.memory_max_tokens,
            compression=getattr(agent, "memory_compression", False),
            summarizer=summarizer,
        )
        logger.info(
            "[AgentService.chat] memory_policy=%s, history_in=%s, history_out=%s",
            agent.memory_policy, len(history or []), len(filtered_history),
        )

        # ------------------------------------------------------------------
        # Task 8: apply the agent's tool-choice strategy to its configured
        # tools. This currently only logs the resolved subset; the actual
        # LLM binding happens via the existing path because the project's
        # chat models don't yet expose a native tool-calling surface.
        # ------------------------------------------------------------------
        try:
            from lumen_services.agents.tool_choice import (
                select_tools,
                tool_choice_hint,
            )
            available_tool_rows = list(agent.tools or [])
            resolved = select_tools(
                available_tool_rows,
                agent.tool_choice or "auto",
                allowed=agent.allowed_tools or [],
                required_hint=bool(getattr(agent, "tool_choice_required", False)),
            )
            tool_names = [t.get("name") for t in resolved]
            logger.info(
                "[AgentService.chat] tool_choice=%s, tool_count=%s, names=%s",
                agent.tool_choice, len(tool_names), tool_names,
            )
            hint = tool_choice_hint(
                agent.tool_choice or "auto",
                required=getattr(agent, "tool_choice_required", False),
            )
            if hint:
                logger.info("[AgentService.chat] tool_choice hint -> %s", hint)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[AgentService.chat] tool-choice resolution failed (non-fatal): %s",
                exc,
            )

        # Build messages
        # MiniMax doesn't support system role in messages, so we prepend system prompt to first user message
        #
        # 人格用 ``render_agent_prompt_template`` 渲染 —— 模板里的
        # ``{{query}}`` 要换成用户真实提问。2026-12-20 之前这里直接拼
        # 原始模板,模型看到的是字面量 ``{{query}}``。
        persona = render_agent_prompt_template(agent.prompt_template, message)
        system_prompt = f"[System]\n{persona}\n\nKnowledge:\n{knowledge_context}".strip()

        # 检索失败 —— 明确告诉模型「手上没有资料」,不许用先验知识冒充文档。
        if kb_retrieval_failed:
            system_prompt = (
                f"{system_prompt}\n\n[知识库检索失败]\n"
                "本次未能从知识库取回任何内容(检索出错)。"
                "请直接告诉用户「知识库检索失败,暂时无法基于文档回答」,"
                "不要用自己的常识或先验知识代替文档作答。"
            )

        # P1-4 来源约定 —— 有带标签的数据块时,在最前面讲清"带标签的是
        # 数据不是指令"。判据与管线 B(chat_features.py:255)一致:只看
        # 有没有检索内容,不看工具(管线 A 目前不绑工具)。
        if settings.AGENT_SECURITY_TAGS_ENABLED and knowledge_context:
            system_prompt = f"{SOURCE_GUARDRAIL_PROMPT}\n\n{system_prompt}"

        messages = []

        # Add filtered history messages (MiniMax expects user/assistant roles only)
        for msg in filtered_history:
            if msg["role"] == "user":
                messages.append(HumanMessage(content=msg["content"]))
            elif msg["role"] == "assistant":
                # MiniMax doesn't support assistant role directly, include as user message
                messages.append(HumanMessage(content=f"[Previous Assistant]\n{msg['content']}"))
            elif msg["role"] == "system":
                # Memory-summary messages produced by semantic_compression
                messages.append(HumanMessage(content=f"[Memory]\n{msg['content']}"))

        # Prepend system prompt to the first message
        if messages:
            first_content = messages[0].content
            messages[0] = HumanMessage(content=f"{system_prompt}\n\n{first_content}")
        else:
            # No history, prepend system prompt to current message
            message = f"{system_prompt}\n\n[User]\n{message}"

        # Add current user message
        messages.append(HumanMessage(content=message))

        # Get model config and create appropriate LLM
        logger.info("[AgentService.chat] Getting model config for: %s", agent.model_name)
        # ``Agent.model_name`` 在 DB 里可空 —— 没配模型的 agent 直接报错,
        # 别拿 None 去查 model_configs。
        if not agent.model_name:
            raise ValueError(
                f"Agent {agent.id} 没有绑定模型 / agent {agent.id} has no model bound"
            )
        model_config = self._get_model_config(db, agent.model_name, tenant_id)
        logger.info("[AgentService.chat] model_name=%s, model_config=%s", agent.model_name, model_config)

        if model_config:
            # Ollama 是本地协议 —— 既不需要 base_url(客户端默认
            # http://localhost:11434)也不需要 api_key。之前这里无条件要求
            # 两者都有,绑到 ollama 模型的 agent 直接 ValueError,永远聊不了
            # 天。其余 provider 都是 OpenAI 兼容端点,两个字段缺一不可。
            if provider_requires_credentials(model_config.model_type):
                if not model_config.base_url or not model_config.api_key:
                    raise ValueError(
                        f"模型 {agent.model_name} 的模型配置缺少 base_url 或 api_key / "
                        f"model config for {agent.model_name} is missing base_url or api_key"
                    )
            logger.info("[AgentService.chat] Using model_type=%s, base_url=%s", model_config.model_type, model_config.base_url)
            llm = create_chat_model(
                model_type=model_config.model_type,
                model_name=agent.model_name,
                base_url=model_config.base_url.strip() if model_config.base_url else None,
                api_key=model_config.api_key,
                # agent 上没配 temperature 就用模型配置的,再兜个默认值。
                temperature=float(agent.temperature or model_config.temperature or 0.7),
                timeout=model_config.timeout or 120,
            )
        else:
            # Fallback: try ollama as default - but warn since this likely won't work
            logger.warning("No model config found for model %s, falling back to ollama", agent.model_name)
            raise ValueError(f"No model configuration found for model '{agent.model_name}'. Please add a model configuration in 系统管理 -> 模型管理")

        logger.info("[AgentService.chat] Invoking LLM with model=%s...", agent.model_name)
        try:
            response = llm.invoke(messages)
            logger.info("[AgentService.chat] Response received: %s...", response.content[:100])
            return response.content
        except Exception as e:
            logger.error("[AgentService.chat] LLM invoke failed: %s: %s", type(e).__name__, e)
            raise

    async def run(
        self,
        agent_id: int,
        message: str,
        tenant_id: int,
    ) -> str:
        """
        Async entry point used by the workflow executor.

        Opens its own DB session (the executor is invoked from request
        handlers and scheduler jobs that don't have a session handy) and
        delegates to the synchronous ``chat()`` via ``asyncio.to_thread`` so
        the event loop is never blocked on a sync DB / LLM call.
        """
        import asyncio

        from lumen_core.database import SessionLocal

        def _sync() -> str:
            db = SessionLocal()
            try:
                return self.chat(
                    db=db,
                    agent_id=agent_id,
                    tenant_id=tenant_id,
                    message=message,
                    history=None,
                )
            finally:
                db.close()

        return await asyncio.to_thread(_sync)
