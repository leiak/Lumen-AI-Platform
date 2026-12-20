"""Chat feature preprocessing pipeline.

Sits in front of ChatService.stream_chat_messages. Layers optional
system prompts onto the messages list before the LLM sees it:

    1. Skills (if any)             — installed per-tenant skills
    2. Attachments (if any)         — user-uploaded file contents
    3. Web search results (if on)  — top-5 from the configured provider
    4. Deep thinking (if on)       — system prompt asking for <think> blocks
    5. Memory (P2-1b)              — core 常驻 + recall/archival 召回
    6. Agent KB RAG (M21)          — bound knowledge-base chunks

Each layer is independent and degrades silently on failure.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from lumen_core.config import settings
from lumen_schemas.chat import AttachmentRef, ChatRequest
from lumen_schemas.citations import (
    CITATION_SNIPPET_CHARS,
    Citation,
    CitationKind,
)
from lumen_services.agent_prompt import render_agent_prompt_template
from lumen_services.agent_rag import (
    RETRIEVAL_STATUS_FAILED,
    build_agent_kb_context_with_citations_status,
)
from lumen_services.agent_security import (
    SOURCE_GUARDRAIL_PROMPT,
    SOURCE_RETRIEVED_FILE,
    SOURCE_RETRIEVED_MEMORY,
    SOURCE_RETRIEVED_WEB,
    tag_content,
)
from lumen_services.context_budget import (
    filter_citations_by_text,
    filter_memory_citations_by_text,
)
from lumen_services.memory_blocks import DEFAULT_TOP_K
from lumen_services.memory_context import MemoryContext, build_memory_context
from lumen_models.memory_block import MemoryScope
from lumen_models.reflection import ReflectionScope
from lumen_services.reflection_buffer import (
    ReflectionBuffer,
    reflection_settings,
    render_lesson_block,
    resolve_task_class,
)
from lumen_services.web_search import (
    SearchResult,
    WebSearchProvider,
    get_web_search_provider,
)
from lumen_services import skill_runner
from lumen_services.skill_runner import SkillRunner
from lumen_models.user import User

logger = logging.getLogger(__name__)


THINKING_SYSTEM_PROMPT = """\
请以"深度思考"模式回答:先在 <think>...</think> 块中写出完整的分析步骤、\
推理链和可能的反例,然后再给出最终答案。think 块中的内容对用户可见,\
请用清晰、有条理的中文表述。"""


class PreparedContext(BaseModel):
    """Result of ChatFeatureService.prepare().

    The caller (/chat/stream) uses `messages` to drive the LLM and
    `sources` + `search_status` to write the assistant message's
    msg_metadata. `search_status` lets the frontend surface a notice
    when web search was on but produced no usable results.
    `skill_names` lists the marketplace display names of installed
    skills that were applied to this request.
    """

    messages: List[BaseMessage] = Field(default_factory=list)
    sources: List[SearchResult] = Field(default_factory=list)
    search_status: str = "disabled"  # disabled | ok | empty | error
    # M16: tools (LangChain BaseTool) for non-prompt skills
    # (script / http / etc.). chat_service.py binds these to the LLM
    # for function calling (per M16 §3.3 tool calling integration).
    tools: List = Field(default_factory=list)
    # Names of installed marketplace skills applied to this request,
    # in the same order as the skill_ids in the request.
    skill_names: List[str] = Field(default_factory=list)
    # P2-1b: 本轮注入的记忆引用(block_id / 标签 / 作用域 / 分数)——
    # 引用契约的落地:模型回答里带的 [记忆#<block_id>] 对应这里的一条。
    memory_citations: List[Dict[str, Any]] = Field(default_factory=list)
    # P2-2: **统一**引用清单(记忆 / 知识库 / 联网搜索)。
    #
    # 每条带 ``citation_id``(正文里出现的那个标记,如 ``记忆#12``)、
    # ``kind``、``title``、``snippet`` —— 前端按 citation_id 把正文里的
    # 角标和这里对上,点开就能看到原文片段。
    citations: List[Dict[str, Any]] = Field(default_factory=list)
    # P2-3:本轮注入的「以往教训」正文(情节记忆)。
    #
    # 刻意**不进引用清单** —— 教训不是可溯源的"资料",是 agent 自己的
    # 经验。前置 precedent:core 层常驻记忆同样不带引用号。
    lesson_text: str = ""
    # S0(2026-12-17 上下文账本):本轮上下文的**分段计量** ——
    # 段名 → 字符数。装配期打的标,不是事后猜的。
    #
    # 用途:算出一条请求的 prompt 到底有多大、被谁占满了
    # (见 ``lumen_services/context_ledger.py``)。v1 **只记录不改变
    # 行为** —— 真正的预算强制降级是 S5 的事,而且默认关。
    section_map: Dict[str, int] = Field(default_factory=dict)
    # S3(2026-12-17 记忆健康):本轮记忆的健康快照 —— 召回命中率 /
    # 腐化率(rot)/ 常驻槽位冲突率,扁平键值对(可直接写进 OTel span)。
    #
    # **只观测**:不改 prompt、不改输出。空 dict = 本轮没有记忆装配
    # (或健康观测被关掉)。
    memory_health: Dict[str, Any] = Field(default_factory=dict)
    # S5(2026-12-18 上下文预算强制降级):本轮**实际执行**的降级详情
    # (降了几段、回收了多少 token、每一步的动作)。
    #
    # 空 dict = 本轮没有降级(开关关着,或上下文本来就没超预算)。
    degradation: Dict[str, Any] = Field(default_factory=dict)

    class Config:
        arbitrary_types_allowed = True


class ChatFeatureService:
    def __init__(
        self,
        db: Optional[Session],
        tenant_id: int,
        user: Optional[User] = None,
    ):
        self.db = db
        self.tenant_id = tenant_id
        # M38.2.x v2: 透传到 build_agent_kb_context 做 per-KB RBAC 过滤;
        # ``None`` 保留 pre-M38.2 行为(widget visitor / cron / fixture)。
        self.user = user
        self._search_provider: WebSearchProvider = get_web_search_provider()

    def prepare(
        self,
        history: List[Dict[str, str]],
        request: ChatRequest,
        *,  # M21: keyword-only
        agent_id: Optional[int] = None,
        conversation_id: Optional[int] = None,
        agent: Any = None,
    ) -> PreparedContext:
        system_messages: List[BaseMessage] = []
        # S5:每条 system message 属于哪一段 —— 降级时才知道该动哪一条。
        # 与 ``system_messages`` **等长同序**。
        system_section_keys: List[str] = []
        tools: List = []  # M16: populated by SkillRunner, bound to LLM in chat_service
        skill_names: List[str] = []  # Marketplace display names of applied skills
        # S0:上下文分段计量 —— 段名 → 字符数。装配期打标(不事后猜)。
        section_map: Dict[str, int] = {}

        def _mark(section: str, text: str) -> None:
            """记一段上下文的字符数(同段多次出现则累加)。"""
            if not text:
                return
            section_map[section] = section_map.get(section, 0) + len(text)

        # P1-4:本轮有没有往上下文里塞"带来源标签的数据块"。有的话才需要
        # 在 system prompt 里讲清"带标签的是数据不是指令"。
        tagged_data = False

        # 0) Installed skills (per-message selection). Goes FIRST so the
        # persona is established before attachments / search / thinking.
        # M16: SkillRunner returns (prompts, tools) tuple. Prompts go into
        # the system message; tools are surfaced via PreparedContext for
        # chat_service.py to bind_tools() and enable function calling.
        if request.skill_ids:
            prompts, tools = SkillRunner.get_active_skills(
                self.db, self.tenant_id, request.skill_ids
            )
            skill_names = [p.name for p in prompts]
            if prompts:
                skill_block = self._render_skill_block(prompts)
                system_messages.append(SystemMessage(content=skill_block))
                system_section_keys.append("skills")
                _mark("skills", skill_block)

        # 0.2) Agent 人格(``agents.prompt_template``)—— 跟管线 A
        # (AgentService.chat)对齐。
        #
        # 2026-12-20 之前这条链路**完全没有**注入 agent 人格
        # (``chat_features.py`` 里 ``prompt_template`` 零引用)。后果:
        # 同一个 agent,在「AI Agent」页(管线 A)会按 prompt_template 说
        # 「文档中未找到」,在主聊天页(管线 B)却完全不知道这回事 ——
        # 知识库没检索到时,模型直接用自己的先验知识编一篇(实测:问
        # 「存在性判定」,答了一篇数学判定问题科普)。
        #
        # 位置:skills 之后、attachments / 检索结果之前 —— skills 仍然是
        # 第一段(``test_skills_inject_first`` 的约定),但 agent 自己的
        # 身份约束要在所有数据块之前定下来。
        #
        # 人格段**不可降级**(见 ``context_ledger.SECTION_POLICIES``)——
        # 砍掉人格等于换了个 agent。
        agent_persona = ""
        if agent is not None:
            agent_persona = render_agent_prompt_template(
                getattr(agent, "prompt_template", None), request.message
            )
        if agent_persona:
            system_messages.append(SystemMessage(content=agent_persona))
            system_section_keys.append("agent_persona")
            _mark("agent_persona", agent_persona)

        # 0.5) P2-1b:常驻记忆(core 层)—— 永远可见。
        #
        # 为什么 core 不打 source tag:core 是租户配置的 persona / 任务约束,
        # 信任级别等同 agent 自己的 system prompt。要是给它打上
        # ``retrieved_memory`` 标签,P1-4 的来源约定会把它降级成"数据不是
        # 指令",persona 就形同虚设了。召回层(recall / archival)才是数据。
        memory_ctx = self._build_memory(
            request, agent_id=agent_id, conversation_id=conversation_id
        )
        if memory_ctx.core_text:
            system_messages.append(SystemMessage(content=memory_ctx.core_text))
            system_section_keys.append("core_memory")
            _mark("core_memory", memory_ctx.core_text)

        # 1) Attachments
        # P1-4:附件内容打 retrieved_file 标签 —— 上传的文件里可能埋着
        # 指令,模型必须知道那是数据。
        if request.attachments:
            text = self._render_attachments(request.attachments)
            if text:
                # S0:记**注入进去的**那份(带标签),不是原文 ——
                # 标签本身也占 token,账本要跟实际 prompt 对得上。
                tagged = tag_content(text, SOURCE_RETRIEVED_FILE)
                system_messages.append(SystemMessage(content=tagged))
                system_section_keys.append("attachments")
                _mark("attachments", tagged)
                tagged_data = True

        # 2) Web search
        sources: List[SearchResult] = []
        search_status: str = "disabled"
        if request.enable_web_search:
            try:
                results = self._run_web_search(request.message)
            except Exception as e:  # noqa: BLE001
                logger.warning("Web search provider error: %s", e)
                results = []
                search_status = "error"
            else:
                if results:
                    sources = list(results)
                    rendered = self._render_search_results(results)
                    if rendered:
                        tagged = tag_content(rendered, SOURCE_RETRIEVED_WEB)
                        system_messages.append(SystemMessage(content=tagged))
                        system_section_keys.append("web")
                        _mark("web", tagged)
                        tagged_data = True
                    search_status = "ok"
                else:
                    search_status = "empty"

        # 3) Deep thinking
        if request.enable_thinking:
            system_messages.append(SystemMessage(content=THINKING_SYSTEM_PROMPT))
            system_section_keys.append("thinking")
            _mark("thinking", THINKING_SYSTEM_PROMPT)

        # 4) P2-1b:召回记忆(recall / archival 层)—— 按本轮提问检索。
        #
        # 这层**打 retrieved_memory 标签**:内容可能是从对话里沉淀下来的,
        # 也可能被人投毒,和附件 / 联网结果同级的"不可信数据"。
        # 每条带 [记忆#<block_id>] 引用号(lesson 07 引用契约)。
        if memory_ctx.retrieved_text:
            tagged = tag_content(memory_ctx.retrieved_text, SOURCE_RETRIEVED_MEMORY)
            system_messages.append(SystemMessage(content=tagged))
            system_section_keys.append("recalled_memory")
            _mark("recalled_memory", tagged)
            tagged_data = True

        # 4.5) P2-3:以往教训(情节记忆)—— 同类任务此前试错总结的教训。
        #
        # 位置在召回记忆之后、知识库之前 —— 教训比"资料"更靠近用户
        # 消息,模型更容易遵守("同类任务上次栽在这儿")。
        #
        # 打 retrieved_memory 标签:教训是**从历史对话里长出来的文本**,
        # 里面可能混进被投毒的内容,和召回记忆同级 —— 当数据不当指令。
        lesson_text = self._build_lessons(request, agent_id=agent_id)
        if lesson_text:
            tagged = tag_content(lesson_text, SOURCE_RETRIEVED_MEMORY)
            system_messages.append(SystemMessage(content=tagged))
            system_section_keys.append("lessons")
            _mark("lessons", tagged)
            tagged_data = True

        # 5) M21: Agent KB RAG context — append LAST so it sits right
        # before the user message (per spec §6.2 position decision).
        # M38.2.x v2: 透传 self.user 做 per-KB ``kb.read`` 过滤。
        # P1-4:知识库片段打 retrieved_file 标签。
        # P2-2:每段带 [知识#N] 引用号,模型回答里带上就能溯源。
        kb_citations: List[Dict[str, Any]] = []
        if agent_id is not None:
            kb_context, kb_citations, kb_status = (
                build_agent_kb_context_with_citations_status(
                    agent_id, request.message, self.db, user=self.user,  # type: ignore[arg-type]
                )
            )
            if kb_context:
                tagged = tag_content(kb_context, SOURCE_RETRIEVED_FILE)
                system_messages.append(SystemMessage(content=tagged))
                system_section_keys.append("kb")
                _mark("kb", tagged)
                tagged_data = True
            elif kb_status == RETRIEVAL_STATUS_FAILED:
                # 检索**失败**(超时 / 异常)—— 和「知识库里没有相关内容」
                # 完全是两回事。必须让模型知道:这次它手上没有任何资料,
                # 而且不能拿自己的先验知识冒充产品文档。
                #
                # 2026-12-19 事故:这里什么都不注入,模型在零资料的情况下
                # 照常作答,用户看到的是一篇毫不相干的长文。
                note = (
                    "[知识库检索失败]\n"
                    "本次未能从知识库取回任何内容(检索超时或出错)。\n"
                    "请直接告诉用户「知识库检索失败,暂时无法基于文档回答」,"
                    "**不要**用自己的常识或先验知识代替文档作答,"
                    "也不要猜测文档里有什么。"
                )
                system_messages.append(SystemMessage(content=note))
                system_section_keys.append("kb_retrieval_failed")
                _mark("kb_retrieval_failed", note)

        # 6) P1-4:来源约定 —— 有数据块、或者本轮绑了工具(工具结果也可能
        # 是攻击载体)时,在最前面讲清"带标签的是数据不是指令"。
        if tagged_data or tools:
            system_messages.insert(
                0, SystemMessage(content=SOURCE_GUARDRAIL_PROMPT)
            )
            system_section_keys.insert(0, "guardrail")
            _mark("guardrail", SOURCE_GUARDRAIL_PROMPT)

        # Assemble final messages
        messages: List[BaseMessage] = list(system_messages)
        # 只留**真的会被注入**的历史轮次(system 角色的历史条目一律丢掉
        # —— 我们只注入自己的 system message)。S5 的降级也在这份列表上做。
        history_items: List[Dict[str, str]] = [
            {
                "role": str(h.get("role")),
                "content": str(h.get("content", "")),
            }
            for h in history
            if h.get("role") in ("user", "assistant")
        ]
        for h in history_items:
            if h["role"] == "user":
                messages.append(HumanMessage(content=h["content"]))
            else:
                messages.append(AIMessage(content=h["content"]))
        messages.append(HumanMessage(content=request.message))

        # S0:历史与当前消息也要计入账本 —— 它们通常是上下文的大头,
        # 而历史恰恰是当前唯一**没有上限**的一段。
        #
        # 只算**真的会被注入**的:上面装配时 system 角色的历史被丢了,
        # 账本不能把它算进去(否则账本比实际 prompt 大)。
        _mark("history", "".join(h["content"] for h in history_items))
        _mark("current_message", request.message)

        # P2-2:统一引用清单 —— 记忆 + 知识库 + 联网搜索。
        # 前端按 citation_id 把正文里的角标和这里对上。
        citations: List[Dict[str, Any]] = []
        citations.extend(
            Citation.from_memory(c).model_dump() for c in memory_ctx.citations
        )
        citations.extend(kb_citations)
        citations.extend(self._build_web_citations(sources))
        memory_citations: List[Dict[str, Any]] = list(memory_ctx.citations)

        # S5(2026-12-18 上下文预算强制降级):**默认关**。
        #
        # 开关 = 全局 ``AGENT_CONTEXT_BUDGET_ENFORCED`` + per-agent 三态
        # ``agents.context_budget_enforced``(NULL 继承 / True 强制开 /
        # False 强制关)。**关着的时候下面这段一行都不执行**,prompt
        # 逐字节不变(H1)。
        #
        # 降级失败不许把聊天带崩 —— 整个块 try/except,失败 = 不降级(H5)。
        degradation: Dict[str, Any] = {}
        if self._budget_enforced(agent):
            try:
                messages, history_items, degradation = self._enforce_budget(
                    system_messages=system_messages,
                    section_keys=system_section_keys,
                    history_items=history_items,
                    request=request,
                    tools=tools,
                    agent=agent,
                    section_map=section_map,
                )
                # 降级砍掉了某些召回记忆 / KB 片段 —— 它们的角标也从
                # 正文里消失了,引用清单必须跟着裁,否则模型能引用一个
                # 它**从没见过的**片段(引用契约的漏洞)。
                blob = [str(m.content) for m in messages]
                citations = filter_citations_by_text(citations, blob)
                memory_citations = filter_memory_citations_by_text(
                    memory_citations, blob
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "上下文预算降级失败,本轮不降级(降级是增强,不是聊天的前提)",
                    exc_info=True,
                )

        return PreparedContext(
            messages=messages, sources=sources, search_status=search_status,
            tools=tools, skill_names=skill_names,
            memory_citations=memory_citations,
            citations=citations,
            lesson_text=lesson_text,
            section_map=section_map,
            # S3:记忆健康快照(只观测,见 memory_health.py)。
            memory_health=memory_ctx.health.span_attributes(),
            # S5:本轮实际执行的降级(默认关 → 空 dict)。
            degradation=degradation,
        )

    # —— S5:上下文预算强制降级 ——

    #: 可降级的段(与 ``SECTION_POLICIES`` 的可降级段一致)。
    #:
    #: ``core_memory`` / ``guardrail`` / ``current_message`` / ``tools``
    #: **不在表里** —— 它们是承重段,永不动(spec A.2)。
    _DEGRADABLE_SECTIONS: Tuple[str, ...] = (
        "skills",
        "attachments",
        "web",
        "thinking",
        "recalled_memory",
        "lessons",
        "kb",
    )

    @staticmethod
    def _budget_enforced(agent: Any) -> bool:
        """本次请求要不要真的降级(全局开关 + per-agent 三态)。"""
        from lumen_services.context_budget import resolve_enforcement

        return resolve_enforcement(
            agent, global_enabled=settings.AGENT_CONTEXT_BUDGET_ENFORCED
        )

    def _enforce_budget(
        self,
        *,
        system_messages: List[BaseMessage],
        section_keys: List[str],
        history_items: List[Dict[str, str]],
        request: ChatRequest,
        tools: List,
        agent: Any,
        section_map: Dict[str, int],
    ) -> Tuple[List[BaseMessage], List[Dict[str, str]], Dict[str, Any]]:
        """按预算降级上下文,返回 (新消息列表, 新历史, 降级详情)。

        降级**只改可降级的段**和历史 —— 承重段(``core_memory`` /
        ``guardrail`` / ``current_message`` / ``tools``)原样保留。
        """
        from lumen_services.context_budget import (
            BudgetSection,
            enforce_context_budget,
            observe_degradation,
        )

        # 可降级段 —— 用**索引**记住每段对应哪条 message,降完原样装回。
        indexed: List[Tuple[int, BudgetSection]] = [
            (
                idx,
                BudgetSection(key=key, text=str(msg.content)),
            )
            for idx, (key, msg) in enumerate(zip(section_keys, system_messages))
            if key in self._DEGRADABLE_SECTIONS
        ]

        # 不可降级段的字符数 —— 它们照样占预算,账本必须算上。
        extra = {
            k: v
            for k, v in section_map.items()
            if k not in self._DEGRADABLE_SECTIONS and k != "history"
        }

        # 历史摘要器:默认用确定性摘要(降级在请求关键路径上,不能再插
        # 一次 LLM 调用)。开了 ``AGENT_CONTEXT_BUDGET_LLM_SUMMARY``
        # 才走模型摘要。
        summarizer: Optional[Callable[[List[Dict[str, str]]], str]] = None
        if settings.AGENT_CONTEXT_BUDGET_LLM_SUMMARY and agent is not None:
            def _llm_summary(messages: List[Dict[str, str]]) -> str:
                from lumen_services.agents.memory import summarize_for_compression

                return summarize_for_compression(self.db, agent, messages)

            summarizer = _llm_summary

        outcome = enforce_context_budget(
            sections=[sec for _, sec in indexed],
            history=history_items,
            budget_tokens=settings.AGENT_CONTEXT_BUDGET_TOKENS,
            extra_char_counts=extra,
            tools=tools,
            summarizer=summarizer,
        )
        observe_degradation(outcome)
        if not outcome.changed:
            return system_messages, history_items, {}

        degraded_by_index = {
            idx: sec for (idx, _), sec in zip(indexed, outcome.sections)
        }

        # 重建 system 段:被整段丢掉的 message 直接不装配。
        new_system: List[BaseMessage] = []
        for idx, msg in enumerate(system_messages):
            sec = degraded_by_index.get(idx)
            if sec is None:
                new_system.append(msg)
                continue
            if not sec.text:
                continue
            if sec.text != msg.content:
                new_system.append(SystemMessage(content=sec.text))
            else:
                new_system.append(msg)

        # 重建完整消息列表:system 段 → 历史(含摘要) → 当前消息。
        new_messages: List[BaseMessage] = list(new_system)
        for h in outcome.history:
            role = h.get("role")
            content = h.get("content", "")
            if role == "user":
                new_messages.append(HumanMessage(content=content))
            elif role == "assistant":
                new_messages.append(AIMessage(content=content))
            elif role == "system":
                # 历史摘要(system 角色)—— 位置在保留的轮次之前。
                new_messages.append(SystemMessage(content=content))
        new_messages.append(HumanMessage(content=request.message))

        return new_messages, outcome.history, outcome.to_dict()

    # —— 记忆(P2-1b)——

    def _build_memory(
        self,
        request: ChatRequest,
        *,
        agent_id: Optional[int],
        conversation_id: Optional[int],
    ) -> MemoryContext:
        """按**显式作用域**装配本轮的记忆上下文。

        作用域从上下文里推出来,每个都是显式过滤过的(lesson 09:跨 scope
        检索没有显式过滤 = scope 泄漏事故):

        - ``agent``    —— 本轮绑定的智能体;
        - ``user``     —— 当前登录用户(游客 / 未登录没有这一层);
        - ``session``  —— 当前会话。

        ``task_class`` 作用域留空 —— 它是租户内按任务类共享的记忆,没有
        天然的"本轮属于哪个任务类"的判据,不能瞎猜。

        任何异常都降级成"没有记忆" —— 记忆是增强,不是聊天的前提。
        """
        if self.db is None:
            # 没有 DB 会话(widget visitor / 纯单测)—— 没有记忆可读。
            return MemoryContext()

        scopes: List[tuple[str, str]] = []
        if agent_id is not None:
            scopes.append((MemoryScope.AGENT, str(agent_id)))
        if self.user is not None:
            scopes.append((MemoryScope.USER, str(self.user.id)))
        if conversation_id is not None:
            scopes.append((MemoryScope.SESSION, str(conversation_id)))
        if not scopes:
            return MemoryContext()

        try:
            return build_memory_context(
                self.db,
                tenant_id=self.tenant_id,
                scopes=scopes,
                query=request.message,
                top_k=DEFAULT_TOP_K,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("记忆上下文装配失败,本轮跳过记忆: %s", e)
            return MemoryContext()

    # —— 情节记忆(P2-3)——

    def _build_lessons(
        self,
        request: ChatRequest,
        *,
        agent_id: Optional[int],
    ) -> str:
        """读同类任务此前试错总结的教训。

        课程(phase 14 lesson 03)要求:下一轮**同类任务**开始前,先把
        缓冲区里的教训拼进 prompt("What I learned from prior trials"),
        最多 6 条。

        作用域默认 task_class —— 教训按任务类共享,不跨用户、不跨 agent
        自动扩散(课程 hard reject)。

        任何异常都降级成"没有教训" —— 教训是增强,不是聊天的前提。
        """
        cfg = reflection_settings()
        if not cfg.enabled:
            return ""
        if self.db is None:
            # 没有 DB 会话(widget visitor / 纯单测)—— 没有教训可读。
            return ""

        task_class = resolve_task_class(
            agent_id=agent_id,
            explicit=getattr(request, "task_class", None),
        )
        if not task_class:
            return ""

        try:
            records = ReflectionBuffer().active(
                self.db,
                tenant_id=self.tenant_id,
                scope=ReflectionScope.TASK_CLASS,
                scope_key=task_class,
                # 多取一些 —— 超出的会折叠成一条摘要项,模型才知道
                # "还有别的教训没展开"。
                limit=cfg.prompt_items * 3,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("读取情节记忆教训失败 task_class=%s: %s", task_class, e)
            return ""

        return render_lesson_block(records, max_items=cfg.prompt_items)

    # —— Internal helpers (public for unit testing) ——

    @staticmethod
    def _render_skill_block(skills: list[skill_runner.RenderedSkill]) -> str:
        """Render a list of RenderedSkill into one system message body.

        Format: each skill wrapped in 【技能:{name}】, joined by
        ``\\n\\n---\\n\\n`` (matches _render_attachments). Order is
        whatever SkillRunner returned (stable by Skill.id ASC).
        """
        blocks = [f"【技能:{s.name}】\n{s.content}" for s in skills]
        return "\n\n---\n\n".join(blocks)

    def _render_attachments(self, atts: List[AttachmentRef]) -> str:
        blocks = []
        for a in atts:
            blocks.append(
                f"【附件:{a.name} ({a.mime_type}, {a.size} bytes)】\n{a.content_text}"
            )
        return (
            "以下是用户随消息上传的附件内容,请在回答中参考这些信息。\n\n"
            + "\n\n---\n\n".join(blocks)
        )

    def _run_web_search(self, query: str) -> List[SearchResult]:
        # Provider exceptions propagate. prepare() catches and sets
        # search_status="error" so the frontend can show a notice.
        return self._search_provider.search(query, max_results=5)

    @staticmethod
    def _render_search_results(results: List[SearchResult]) -> str:
        if not results:
            return ""
        # P2-2:编号统一到引用契约的命名空间 —— 正文里的标记要和
        # citations 里的 citation_id 完全一致,前端才能对上。
        lines = [
            "联网搜索结果(供参考,引用哪一条就在回答里标注对应编号,"
            "例如 [网页#1]):",
            "",
        ]
        for i, r in enumerate(results, 1):
            lines.append(f"[网页#{i}] {r.title}")
            lines.append(f"    URL: {r.url}")
            lines.append(f"    摘要: {r.snippet}")
            lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _build_web_citations(results: List[SearchResult]) -> List[Dict[str, Any]]:
        """联网搜索结果 → 统一引用清单。

        编号跟 :meth:`_render_search_results` 一致(``网页#N``)。
        """
        citations: List[Dict[str, Any]] = []
        for i, r in enumerate(results, 1):
            citations.append(
                {
                    "citation_id": f"网页#{i}",
                    "kind": CitationKind.WEB,
                    "ref_id": r.url,
                    "title": r.title,
                    "snippet": (r.snippet or "")[:CITATION_SNIPPET_CHARS],
                    "url": r.url,
                }
            )
        return citations
