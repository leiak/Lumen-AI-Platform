from typing import AsyncGenerator, Optional, List, Dict, Any, Tuple
import json
import logging
import time
import uuid
import warnings
from langchain_core.messages import HumanMessage, AIMessage
from langchain_ollama import ChatOllama
from lumen_core.config import settings
from lumen_core.llm_call_context import LLMCallContext, set_call_context, reset_call_context
from lumen_core.tracing_decorator import traced_span
from lumen_core.genai_semconv import (
    GEN_AI_OPERATION_NAME,
    OP_CHAT,
    OP_EXECUTE_TOOL,
    OP_INVOKE_AGENT,
    apply_attrs,
    build_agent_attrs,
    build_tool_attrs,
    content_opt_in,
)
from lumen_services.model_loader import create_chat_model
from lumen_services.context_budget import (
    filter_memory_citations_by_text,
    resolve_enforcement,
)
from lumen_services.agent_security import (
    SOURCE_RETRIEVED_FILE,
    SOURCE_RETRIEVED_MEMORY,
    SOURCE_TOOL_OUTPUT,
    PveValidator,
    collect_untrusted_content,
    refusal_text,
    tag_content,
)
from lumen_services.agent_verifier import (
    ToolVerifier,
    compose_verification_feedback,
    needs_verification,
    should_accept,
)
from lumen_services.agent_stop import (
    STOP_BUDGET_EXHAUSTED,
    STOP_MODEL_DONE,
    STOP_NO_PROGRESS,
    StopController,
    StopPolicy,
    StopSignal,
    round_signature,
)

logger = logging.getLogger(__name__)


def _context_genai_attrs() -> dict:
    """从当前 LLMCallContext 抽 agent / conversation 的 gen_ai attribute。

    没有活跃 context 时返回空 dict —— 不写 ``gen_ai.agent.id = "None"``
    这种假值,后端按 attribute 存在性做过滤时才不会把噪声当成数据。
    """
    try:
        from lumen_core.llm_call_context import get_call_context

        ctx = get_call_context()
    except Exception:  # noqa: BLE001
        return {}
    if ctx is None:
        return {}
    return build_agent_attrs(
        agent_id=ctx.agent_id,
        conversation_id=ctx.conversation_id,
    )


def _observe_llm_ttfb(model_name: str, t0: float) -> None:
    """Phase 1 Group B B2b 4.6 (2026-09-04): 把 LLM streaming 首 chunk 延迟写进
    Prometheus Histogram,供 SLO ``chat_ttfb`` (P95 < 500ms) 看板用。

    写入失败不影响主流程 —— 监控永远不应该让生产接口 fail。
    """
    try:
        from lumen_core.metrics import lumen_llm_ttfb_seconds
        lumen_llm_ttfb_seconds.labels(model=str(model_name)).observe(
            time.monotonic() - t0
        )
    except Exception:  # noqa: BLE001
        logger.debug("lumen_llm_ttfb_seconds.observe failed", exc_info=True)


def _latest_user_request(messages: Optional[List[Any]]) -> str:
    """取最后一条用户消息的正文。

    P1-3:校验器要拿"用户到底要什么"当基准 —— 没有它,verifier 只能
    看工具返回自说自话,判不出"答非所问"。

    Args:
        messages: 消息列表(LangChain 消息对象或 ``{"role": ...}`` 字典)。

    Returns:
        用户请求正文;找不到返回空串。
    """
    for msg in reversed(list(messages or [])):
        if isinstance(msg, dict):
            if str(msg.get("role") or "") != "user":
                continue
            content = msg.get("content")
        elif isinstance(msg, HumanMessage):
            content = getattr(msg, "content", None)
        else:
            continue
        if isinstance(content, str) and content.strip():
            return content
    return ""


#: S5:widget 路径上可降级的段(与 ``chat_features`` 那边同一张表)。
#:
#: ``core_memory`` / ``guardrail`` / ``current_message`` / ``tools``
#: **不在表里** —— 承重段,永不动(spec A.2)。
_DEGRADABLE_SECTIONS: Tuple[str, ...] = (
    "skills",
    "attachments",
    "web",
    "thinking",
    "recalled_memory",
    "lessons",
    "kb",
)


def _budget_enforced_for(agent: Any) -> bool:
    """本次 widget 请求要不要真的降级(全局开关 + per-agent 三态)。"""
    return resolve_enforcement(
        agent, global_enabled=settings.AGENT_CONTEXT_BUDGET_ENFORCED
    )


def _enforce_widget_context_budget(
    *,
    system_messages: List[Dict[str, Any]],
    section_keys: List[str],
    history: List[Dict[str, Any]],
    section_map: Dict[str, int],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """按预算降级 widget 路径的上下文。

    widget 路径不走 ``ChatFeatureService.prepare()``,自己拼 system
    message —— 所以降级也自己装一遍。**规则是同一套**
    (``lumen_services/context_budget.py``),两处不会漂移。

    Args:
        system_messages: 已装配的 system 消息(``{"role","content"}``)。
        section_keys: 每条 system message 属于哪一段(与之一一对应)。
        history: 会话历史。
        section_map: 各段的字符数(S0 打的标)。

    Returns:
        ``(新 system 消息, 新历史, 降级详情)``。没降级时原样返回。
    """
    from lumen_services.context_budget import (
        BudgetSection,
        enforce_context_budget,
        observe_degradation,
    )

    indexed = [
        (idx, BudgetSection(key=key, text=str(msg.get("content") or "")))
        for idx, (key, msg) in enumerate(zip(section_keys, system_messages))
        if key in _DEGRADABLE_SECTIONS
    ]
    # 不可降级段的字符数 —— 它们照样占预算,账本必须算上。
    extra = {
        k: v
        for k, v in section_map.items()
        if k not in _DEGRADABLE_SECTIONS and k != "history"
    }
    history_items = [
        {"role": str(h.get("role")), "content": str(h.get("content") or "")}
        for h in history
        if str(h.get("role")) in ("user", "assistant")
    ]

    outcome = enforce_context_budget(
        sections=[sec for _, sec in indexed],
        history=history_items,
        budget_tokens=settings.AGENT_CONTEXT_BUDGET_TOKENS,
        extra_char_counts=extra,
    )
    observe_degradation(outcome)
    if not outcome.changed:
        return system_messages, history, {}

    degraded_by_index = {
        idx: sec for (idx, _), sec in zip(indexed, outcome.sections)
    }
    new_system: List[Dict[str, Any]] = []
    for idx, msg in enumerate(system_messages):
        sec = degraded_by_index.get(idx)
        if sec is None:
            new_system.append(msg)
            continue
        if not sec.text:
            continue  # 整段丢掉
        if sec.text != msg.get("content"):
            new_system.append({"role": "system", "content": sec.text})
        else:
            new_system.append(msg)

    # 历史摘要(role=system)挪到 system 段末尾 —— 摘要放在保留的轮次
    # 之前,别夹在对话中间。
    summary_msgs = [h for h in outcome.history if h.get("role") == "system"]
    kept_history = [h for h in outcome.history if h.get("role") != "system"]
    new_system.extend(
        {"role": "system", "content": h.get("content", "")} for h in summary_msgs
    )

    return new_system, kept_history, outcome.to_dict()


class ChatService:
    def __init__(self):
        model_name = getattr(settings, "CHAT_MODEL", "qwen2.5:7b")
        self.chat_model = ChatOllama(model=model_name)
        # P1-3:模型构造参数留一份 —— 校验器要用**独立的 temperature=0
        # 模型**做判定(同一模型同一温度兼任生成和判定容易"自己盖章")。
        self._model_kwargs: Optional[Dict[str, Any]] = None
        # P1-3(2026-12-15):裁判角色可以单独指定一个模型(更便宜 / 更冷)。
        # 管理员在「模型配置」里勾了「用作校验器模型」就会走到这里;
        # 没勾就是 None —— 校验器退回 agent 的模型(旧行为)。
        self._verifier_kwargs: Optional[Dict[str, Any]] = None

    def set_model(
        self,
        model_type: str = "ollama",
        model_name: str = "qwen2.5:7b",
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        temperature: float = 0.7,
        timeout: int = 120,
    ):
        """Set the chat model based on configuration."""
        self.chat_model = create_chat_model(
            model_type=model_type,
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            temperature=temperature,
            timeout=timeout,
        )
        # P1-3:记下来,校验器据此另起一个 temperature=0 的模型。
        self._model_kwargs = {
            "model_type": model_type,
            "model_name": model_name,
            "base_url": base_url,
            "api_key": api_key,
            "timeout": timeout,
        }

    def set_verifier_model(
        self,
        *,
        model_type: str = "ollama",
        model_name: str = "",
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: int = 120,
    ) -> None:
        """指定校验器(critic)用的模型。

        P1-3(2026-12-15):裁判可以跟生成用**不同的**模型 —— 课程建议给
        critic 配一个更便宜 / 更冷的模型:裁判要的是稳(温度 0),不是强。

        没调用这个方法时,校验器退回 agent 的模型(温度 0),行为跟 P1-3
        上线前一致。

        Args:
            model_type: provider id(``ollama`` / ``openai`` / ...)。
            model_name: 模型名。
            base_url: API base url。
            api_key: API key。
            timeout: 请求超时(秒)。
        """
        self._verifier_kwargs = {
            "model_type": model_type,
            "model_name": model_name,
            "base_url": base_url,
            "api_key": api_key,
            "timeout": timeout,
        }

    def _build_verifier(self) -> Optional[ToolVerifier]:
        """构造工具结果校验器(CRITIC 的 verify 一步)。

        用**独立的 temperature=0 模型**做判定 —— 同一个模型、同一套
        prompt 兼任生成和判定,容易"自己给自己盖章"(课程 hard reject:
        橡皮图章)。拿不到独立配置时退回 agent 的模型。

        模型来源优先级:

        1. ``self._verifier_kwargs`` —— 管理员显式配的裁判模型(可以是
           跟 agent 完全不同的、更便宜的模型);
        2. ``self._model_kwargs`` —— agent 自己的模型,另起一个
           temperature=0 的实例;
        3. ``self.chat_model`` —— 兜底。

        Returns:
            ``ToolVerifier``;功能关掉时返回 None。
        """
        if not getattr(settings, "AGENT_VERIFIER_ENABLED", True):
            return None
        max_rounds = int(getattr(settings, "AGENT_VERIFIER_MAX_ROUNDS", 4))
        model: Any = self.chat_model
        kwargs = getattr(self, "_verifier_kwargs", None) or getattr(
            self, "_model_kwargs", None
        )
        if kwargs:
            try:
                model = create_chat_model(
                    model_type=kwargs["model_type"],
                    model_name=kwargs["model_name"],
                    base_url=kwargs.get("base_url"),
                    api_key=kwargs.get("api_key"),
                    temperature=0.0,
                    timeout=kwargs.get("timeout") or 120,
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "校验器独立模型构造失败,退回 agent 模型", exc_info=True
                )
                model = self.chat_model
        return ToolVerifier(model=model, max_rounds=max_rounds)

    def _emit_llm_step(
        self,
        on_llm_step: Optional[Any],
        *,
        index: int,
        response: Any = None,
        duration_ms: int = 0,
        error: Optional[str] = None,
        messages_count: int = 0,
        content: Optional[str] = None,
    ) -> None:
        """把一次模型调用整理成 step dict 并交给 ``on_llm_step`` 回调。

        P0-2(2026-12-12):和 ``on_tool_step`` 配对 —— agent 回合里
        "模型调了几次、每次要调什么工具"是评测和复盘的基础数据。

        回调本身抛错不影响 agent 循环(和 ``on_tool_step`` 同样的处理)。
        """
        if on_llm_step is None:
            return
        text = ""
        tool_calls: List[Dict[str, Any]] = []
        usage = None
        if response is not None:
            raw_content = getattr(response, "content", "") or ""
            text = raw_content if isinstance(raw_content, str) else str(raw_content)
            for tc in (getattr(response, "tool_calls", None) or []):
                if isinstance(tc, dict):
                    tool_calls.append({
                        "name": tc.get("name"),
                        "call_id": tc.get("id"),
                    })
                else:
                    tool_calls.append({
                        "name": getattr(tc, "name", None),
                        "call_id": getattr(tc, "id", None),
                    })
            usage = getattr(response, "usage_metadata", None) or None
        elif content is not None:
            # 流式路径没有 response 对象 —— 用累积的正文兜底
            text = content
        step = {
            "index": index,
            "model": (
                getattr(getattr(self, "chat_model", None), "model", None)
                or getattr(getattr(self, "chat_model", None), "model_name", None)
                or "unknown"
            ),
            "ok": error is None,
            "error": error,
            "duration_ms": duration_ms,
            "messages_count": messages_count,
            "content_chars": len(text),
            "content_preview": text[:200],
            "tool_calls": tool_calls,
            "usage": usage,
        }
        try:
            on_llm_step(step)
        except Exception:  # noqa: BLE001
            logger.warning("on_llm_step callback failed; ignored", exc_info=True)

    def _execute_tool_call(
        self,
        *,
        tool: Any,
        tool_name: Optional[str],
        tool_args: Dict[str, Any],
        tool_call_id: Optional[str],
        index: int = 0,
        pve_validator: Optional[Any] = None,
        untrusted: Optional[List[Any]] = None,
    ) -> tuple[str, Dict[str, Any]]:
        """执行一次工具调用,包一层 ``execute_tool`` OTel 子 span。

        P0-1(2026-12-12):每次工具执行开一个 span,带 ``gen_ai.tool.name`` /
        ``gen_ai.tool.call.id`` / ``gen_ai.operation.name=execute_tool``。
        这样一次 agent 回合在 trace UI 里是"1 个 invoke_agent + N 个
        execute_tool",而不是一坨看不出结构的 span 瀑布。

        工具入参 / 出参**默认不写进 span**(PII + 注入内容)。开了
        ``GEN_AI_CONTENT_OPT_IN=1`` 才写。

        P1-4(2026-12-13):``pve_validator`` 不为 None 时,副作用工具在
        **执行前**先过 PVE 校验器 —— 校验不通过就不执行,把拒绝理由回给
        模型让它换路子(见 ``lumen_services.agent_security``)。

        Args:
            tool: LangChain BaseTool 实例;None 表示模型报了个不存在的工具。
            tool_name: 工具名。
            tool_args: 模型给的参数 dict。
            tool_call_id: 模型给的调用 id。
            index: 本次回合内的第几次工具调用(从 0 开始)。
            pve_validator: ``PveValidator`` 实例;None = 不做 PVE 校验。
            untrusted: 上下文里的非可信内容(给 PVE 扫)。

        Returns:
            ``(结果文本, step dict)``。结果文本是要塞回对话的
            ToolMessage 内容;step dict 描述这一步(给前端 / 落库用)。
        """
        from opentelemetry import trace as _otel_trace

        tracer = _otel_trace.get_tracer("lumen.manual")
        span = tracer.start_span(
            f"execute_tool {tool_name}",
            attributes={
                GEN_AI_OPERATION_NAME: OP_EXECUTE_TOOL,
                **build_tool_attrs(
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                ),
            },
        )
        t0 = time.monotonic()
        error: Optional[str] = None
        result: Any = None
        pve_findings: List[str] = []
        try:
            with _otel_trace.use_span(span, end_on_exit=False):
                if tool is None:
                    error = "tool_not_found"
                    result = f"Tool {tool_name} not found"
                else:
                    # P1-4:副作用工具执行前的 PVE 校验 —— 便宜的校验器
                    # 先看一眼,不通过就别让模型真的动世界。
                    verdict = None
                    if pve_validator is not None:
                        verdict = pve_validator.validate(
                            tool=tool,
                            tool_name=str(tool_name or ""),
                            args=tool_args if isinstance(tool_args, dict) else {},
                            untrusted=untrusted or (),
                        )
                    if verdict is not None and not verdict.allowed:
                        error = "pve_refused"
                        pve_findings = list(verdict.findings)
                        result = refusal_text(verdict)
                        logger.warning(
                            "PVE 拦截工具调用 tool=%s reason=%s",
                            tool_name,
                            "; ".join(pve_findings),
                        )
                    else:
                        try:
                            result = tool.run(tool_args)
                        except Exception as e:  # noqa: BLE001
                            # 工具抛错不炸 agent 循环 —— 错误文本回给模型让它自己纠正
                            error = f"{type(e).__name__}: {e}"
                            result = f"Tool error: {e}"

                duration_ms = int((time.monotonic() - t0) * 1000)
                try:
                    span.set_attribute("tool.duration_ms", duration_ms)
                    span.set_attribute("tool.ok", error is None)
                    if error:
                        span.set_attribute("tool.error_type", error.split(":", 1)[0])
                    if content_opt_in():
                        span.set_attribute("tool.arguments", repr(tool_args)[:2000])
                        span.set_attribute("tool.result", repr(result)[:2000])
                except Exception:  # noqa: BLE001
                    pass
        finally:
            try:
                span.end()
            except Exception:  # noqa: BLE001
                pass

        step: Dict[str, Any] = {
            "index": index,
            "name": tool_name,
            "call_id": tool_call_id,
            "args": tool_args if isinstance(tool_args, dict) else {},
            "ok": error is None,
            "error": error,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "result_preview": str(result)[:200],
        }
        if pve_findings:
            # P1-4:拒绝明细落进 step(运维能看到命中了什么),但**不要**把
            # 命中的注入短语原样回灌给模型 —— 下一轮会被当成新的注入。
            step["pve_findings"] = pve_findings
        return str(result), step

    @traced_span(
        "chat.stream",
        attributes_fn=lambda self, messages, tools=None, **_: {
            "chat.model": (
                getattr(getattr(self, "chat_model", None), "model", None)
                or getattr(getattr(self, "chat_model", None), "model_name", None)
                or "unknown"
            ),
            "chat.has_tools": bool(tools),
            "chat.messages_count": len(messages or []),
        },
    )
    async def stream_chat_messages(
        self,
        messages: List[Any],
        tools: Optional[List[Any]] = None,
        on_tool_step: Optional[Any] = None,
        on_llm_step: Optional[Any] = None,
        on_tool_call: Optional[Any] = None,
        on_stop: Optional[Any] = None,
        stop_policy: Optional[StopPolicy] = None,
        tool_verifier: Optional[ToolVerifier] = None,
    ) -> AsyncGenerator[str, None]:
        """Stream LLM tokens for a fully-constructed messages list.

        Use this from /chat/stream after ChatFeatureService.prepare() has
        assembled system + history + user messages. It does not know about
        features, history, or agents — that's the caller's job.

        M16: if `tools` is non-empty, binds them to the chat model for
        function calling. When the LLM emits tool_calls, executes them
        and re-invokes with the results, then streams the final response.
        Tools are LangChain BaseTool instances from
        SkillRunner.get_active_skills(...).tools.

        When `tools` is None (no tool calling needed), falls back to the
        original `astream` token-streaming path for backward compat.

        Args:
            messages: 已装配好的消息列表。
            tools: LangChain BaseTool 列表;None 表示不需要工具调用。
            on_tool_step: 可选回调,每次工具执行完被调用一次,参数是
                一个 step dict(见 ``_execute_tool_call``)。/chat/stream
                用它把工具步骤推给前端(agent 透明度),None 时纯忽略。
            on_llm_step: 可选回调,每次模型调用完被调用一次,参数是
                一个 step dict(见 ``_emit_llm_step``)。/chat/stream
                用它把模型调用落进 ``agent_steps``(P0-2),None 时纯忽略。
            on_tool_call: 可选回调,工具**执行前**被调用一次,参数是
                ``{"index", "name", "call_id", "args"}``。/chat/stream
                用它实时推 ``tool_call`` SSE 事件(P0-3),让前端在
                工具还在跑的时候就显示"正在调用 X",None 时纯忽略。
            on_stop: 可选回调,agent 循环结束时被调用一次,参数是一个
                ``StopSignal``(见 ``lumen_services.agent_stop``)。
                /chat/stream 用它把 stop_reason 落进 ``agent_runs.extra``,
                None 时纯忽略。
            stop_policy: 可选,覆盖默认的停止策略(轮次预算 + 无进展
                阈值)。默认从 ``settings`` 读,测试里直接传 policy 即可。
            tool_verifier: 可选,覆盖默认的工具结果校验器(P1-3)。默认按
                ``settings.AGENT_VERIFIER_ENABLED`` 自动构造;测试里直接
                传一个假校验器即可。

        Phase 1 Group B 4.4 Day 3 (2026-09-05): wrapped in ``chat.stream``
        OTel span via ``@traced_span`` decorator. First chunk / first
        response triggers a ``ttfb`` span event with ``llm.ttfb_ms`` —
        same metric that flows to ``lumen_llm_ttfb_seconds`` Prometheus
        histogram (Phase 0 Unit 5 B2b 4.6). Span is async-generator aware
        (kept active across yield via ``use_span(end_on_exit=False)``).

        P0-1 (2026-12-12): span 上叠加 ``gen_ai.*`` 语义约定;带工具时
        本 span 是"一次 agent 回合"(``invoke_agent``),纯对话是 ``chat``。
        工具执行各自开一个 ``execute_tool`` 子 span。
        """
        # Phase 1 Group B 4.4 Day 3 (2026-09-05): span + t0 for ttfb event
        from opentelemetry import trace as _otel_trace

        _span = _otel_trace.get_current_span()
        _stream_t0 = time.monotonic()
        _ttfb_recorded = False
        _chunk_count = 0

        # --- gen_ai.* 语义约定 ---
        # 带工具 = 一次完整 agent 回合(含工具循环);不带工具 = 纯 chat。
        apply_attrs(_span, {
            GEN_AI_OPERATION_NAME: OP_INVOKE_AGENT if tools else OP_CHAT,
            **_context_genai_attrs(),
        })

        # M16 tool calling path: only when tools are provided
        if tools:
            chat_model = self.chat_model.bind_tools(tools)
            try:
                # P0-4(2026-12-12):停止条件从硬编码 ``max_tool_rounds = 5``
                # 换成可配置的策略对象 —— 轮次预算 + 无进展检测。
                # 每种退出都带一个 stop_reason 给上层落库 / 评测。
                policy = stop_policy or StopPolicy.from_settings()
                controller = StopController(policy=policy)
                current_messages = list(messages)
                # P1-4:副作用工具执行前的 PVE 校验器。开关注册在
                # settings.AGENT_PVE_ENABLED(默认开)。
                pve_validator: Optional[PveValidator] = None
                if getattr(settings, "AGENT_PVE_ENABLED", True):
                    pve_validator = PveValidator()
                # P1-3:工具结果接地校验器(CRITIC)。只有声明了
                # ``metadata["verifier_required"]`` 的工具(http 写操作 /
                # text2sql)会走校验。
                verifier = (
                    tool_verifier
                    if tool_verifier is not None
                    else self._build_verifier()
                )
                # 每个工具名各自记账:校验轮数 + 历轮 violations(历史要带
                # 给下一轮,不然模型收到的 critique 前后不一致)。
                verification_attempts: Dict[str, int] = {}
                verification_violations: Dict[str, List[str]] = {}
                user_request = _latest_user_request(current_messages)
                from langchain_core.messages import ToolMessage
                response = None
                tool_step_index = 0
                llm_step_index = 0

                def _emit_stop(signal: StopSignal) -> StopSignal:
                    """广播停止原因 —— 回调炸了也不能影响主链路。"""
                    if on_stop is not None:
                        try:
                            on_stop(signal)
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "on_stop callback failed; ignored",
                                exc_info=True,
                            )
                    return signal

                async def _finalize_truncated(
                    reason: str, detail: str
                ) -> tuple[StopSignal, str]:
                    """截断时的优雅降级:再给模型一次机会,用已有信息收尾。

                    收尾用**还绑着工具**的模型 —— 它能表达"我还想再调
                    工具",这个信号(wants_more)写进 stop detail,评测能
                    区分"模型其实已经说完了"和"它还想继续但被我们掐了"。

                    如果模型只想要工具、不给文字,再用**未绑定工具**的
                    模型兜一次 —— 它不会再要求调用工具,只会把已经拿到
                    的信息总结成一段回答。
                    """
                    nonlocal llm_step_index
                    content = ""
                    wants_more = False
                    t0 = time.monotonic()
                    try:
                        resp = chat_model.invoke(current_messages)
                    except Exception as e:  # noqa: BLE001
                        logger.warning(
                            "截断收尾调用失败; ignored: %s", e,
                        )
                        resp = None
                    if resp is not None:
                        self._emit_llm_step(
                            on_llm_step,
                            index=llm_step_index,
                            response=resp,
                            duration_ms=int((time.monotonic() - t0) * 1000),
                            messages_count=len(current_messages),
                        )
                        llm_step_index += 1
                        content = getattr(resp, "content", "") or ""
                        wants_more = bool(getattr(resp, "tool_calls", None) or [])
                    if not content and wants_more:
                        # 模型只要工具不给字 → 让它(不带工具)总结一下
                        t1 = time.monotonic()
                        try:
                            resp2 = self.chat_model.invoke(current_messages)
                        except Exception as e:  # noqa: BLE001
                            logger.warning(
                                "截断收尾(无工具)调用失败; ignored: %s", e,
                            )
                            resp2 = None
                        if resp2 is not None:
                            self._emit_llm_step(
                                on_llm_step,
                                index=llm_step_index,
                                response=resp2,
                                duration_ms=int((time.monotonic() - t1) * 1000),
                                messages_count=len(current_messages),
                            )
                            llm_step_index += 1
                            content = getattr(resp2, "content", "") or ""
                    signal = controller.signal(
                        reason,
                        f"{detail}; model_wants_more={wants_more}",
                    )
                    return _emit_stop(signal), content

                while True:
                    # 额度用尽 → 收尾,不再执行本轮工具
                    if controller.budget_exhausted():
                        signal, summary = await _finalize_truncated(
                            STOP_BUDGET_EXHAUSTED,
                            f"tool_rounds={controller.tool_rounds} "
                            f"max={policy.max_tool_rounds}",
                        )
                        if signal.truncated and signal.notice:
                            _chunk_count += 1
                            yield signal.notice
                        if summary:
                            _chunk_count += 1
                            yield summary
                        return

                    _llm_t0 = time.monotonic()
                    try:
                        response = chat_model.invoke(current_messages)
                    except Exception as e:  # noqa: BLE001
                        # 模型调用炸了 —— 记一条失败的 LLM 步再往上抛
                        self._emit_llm_step(
                            on_llm_step,
                            index=llm_step_index,
                            duration_ms=int((time.monotonic() - _llm_t0) * 1000),
                            error=f"{type(e).__name__}: {e}",
                            messages_count=len(current_messages),
                        )
                        llm_step_index += 1
                        raise
                    self._emit_llm_step(
                        on_llm_step,
                        index=llm_step_index,
                        response=response,
                        duration_ms=int((time.monotonic() - _llm_t0) * 1000),
                        messages_count=len(current_messages),
                    )
                    llm_step_index += 1

                    if not _ttfb_recorded:
                        _ttfb_recorded = True
                        try:
                            _span.add_event("ttfb", {
                                "llm.ttfb_ms": int((time.monotonic() - _stream_t0) * 1000),
                            })
                        except Exception:  # noqa: BLE001
                            pass

                    tool_calls = getattr(response, "tool_calls", None) or []
                    if not tool_calls:
                        content = getattr(response, "content", "") or ""
                        _emit_stop(controller.signal(STOP_MODEL_DONE))
                        if content:
                            _chunk_count += 1
                            yield content
                        return

                    # 本轮的工具结果 —— 用来算"有没有新信息"
                    round_results: List[Dict[str, Any]] = []
                    for tool_call in tool_calls:
                        tool_name = tool_call.get("name") if isinstance(tool_call, dict) else getattr(tool_call, "name", None)
                        tool_args = tool_call.get("args") if isinstance(tool_call, dict) else getattr(tool_call, "args", {}) or {}
                        tool_id = tool_call.get("id") if isinstance(tool_call, dict) else getattr(tool_call, "id", None)
                        tool = next((t for t in tools if t.name == tool_name), None) if tools else None
                        # P0-3:工具执行**前**先广播一次 —— 前端要在
                        # 工具还堵着的时候就能看到"正在调用 X"。
                        if on_tool_call is not None:
                            try:
                                on_tool_call({
                                    "index": tool_step_index,
                                    "name": tool_name,
                                    "call_id": tool_id,
                                    "args": tool_args if isinstance(tool_args, dict) else {},
                                })
                            except Exception:  # noqa: BLE001
                                # 推送失败不该打断 agent 循环
                                logger.warning(
                                    "on_tool_call callback failed; ignored",
                                    exc_info=True,
                                )
                        tool_result, step = self._execute_tool_call(
                            tool=tool,
                            tool_name=tool_name,
                            # 模型的 tool_calls 里 args 可能是 None / 非 dict ——
                            # 归一成空 dict,别让类型/运行时在这里炸。
                            tool_args=tool_args if isinstance(tool_args, dict) else {},
                            tool_call_id=tool_id,
                            index=tool_step_index,
                            pve_validator=pve_validator,
                            # P1-4:把当前上下文里的非可信内容交给校验器 ——
                            # 检索片段 / 之前的工具返回里可能有注入指令。
                            untrusted=collect_untrusted_content(current_messages),
                        )
                        tool_step_index += 1
                        # P1-3:工具结果接地校验 —— 校验不过就把 critique
                        # 拼回给模型,让它改参数重试(最多 verifier.max_rounds 轮)。
                        raw_tool_result = str(tool_result)
                        if verifier is not None and needs_verification(tool):
                            tool_key = str(tool_name or "")
                            attempt = verification_attempts.get(tool_key, 0) + 1
                            prior = verification_violations.get(tool_key, [])
                            if attempt > verifier.max_rounds:
                                # 轮数用满 —— 停止 refine,放行结果。
                                step["verification"] = {
                                    "verdict": "cap_reached",
                                    "passed": True,
                                    "skipped": True,
                                    "attempt": attempt - 1,
                                    "max_rounds": verifier.max_rounds,
                                }
                            else:
                                verdict = verifier.verify(
                                    tool_name=tool_key,
                                    tool_args=tool_args,
                                    tool_result=raw_tool_result,
                                    user_request=user_request,
                                    prior_violations=prior,
                                    attempt=attempt,
                                )
                                step["verification"] = verdict.to_dict()
                                verification_attempts[tool_key] = attempt
                                if verdict.violations:
                                    verification_violations.setdefault(
                                        tool_key, []
                                    ).extend(verdict.violations)
                                if not should_accept(
                                    verdict, attempt, verifier.max_rounds
                                ):
                                    tool_result = compose_verification_feedback(
                                        raw_tool_result, verdict, prior
                                    )
                        if on_tool_step is not None:
                            try:
                                on_tool_step(step)
                            except Exception:  # noqa: BLE001
                                # 前端推送失败不该打断 agent 循环
                                logger.warning(
                                    "on_tool_step callback failed; ignored",
                                    exc_info=True,
                                )
                        round_results.append({
                            "name": tool_name,
                            "args": tool_args if isinstance(tool_args, dict) else {},
                            # 用**原始**结果算轮次签名 —— 带上 critique 会让
                            # 每次重试的签名都不同,"无进展检测"就永远不触发。
                            # 同样的调用同样地失败 → 签名一致 → 判定空转。
                            "result": raw_tool_result,
                        })
                        current_messages.append(ToolMessage(
                            # P1-4:工具返回也要打来源标签 —— 工具拿回来的
                            # 内容(检索片段、网页正文)同样可能埋着指令。
                            content=tag_content(str(tool_result), SOURCE_TOOL_OUTPUT),
                            tool_call_id=tool_id or "",
                        ))

                    controller.record_round(round_signature(round_results))

                    # 连续几轮工具+参数+结果完全一样 → 模型在空转
                    if controller.no_progress_reached:
                        signal, summary = await _finalize_truncated(
                            STOP_NO_PROGRESS,
                            f"identical_rounds={controller.consecutive_no_progress}",
                        )
                        if signal.truncated and signal.notice:
                            _chunk_count += 1
                            yield signal.notice
                        if summary:
                            _chunk_count += 1
                            yield summary
                        return
            except Exception as e:
                logger.error("LLM streaming error: %s", e)
                yield f"Error: {str(e)}"
            finally:
                try:
                    _span.set_attribute("chat.chunk_count", _chunk_count)
                    _span.set_attribute("chat.duration_ms", int((time.monotonic() - _stream_t0) * 1000))
                except Exception:  # noqa: BLE001
                    pass
            return

        # Original token-streaming path (no tools, backward compat)
        # Phase 1 Group B B2b 4.6 (2026-09-04): TTFB 测量 → lumen_llm_ttfb_seconds。
        # 只在第一个 chunk 到达时记一次(后续 chunk 是 throughput 范畴,不是 latency)。
        # tools 路径走 invoke() 不算"streaming",TTFB 概念不适用,
        # 整段 latency 已被 http_request_duration_seconds 覆盖。
        model_name = (
            getattr(self.chat_model, "model", None)
            or getattr(self.chat_model, "model_name", None)
            or "unknown"
        )
        t0 = time.monotonic()
        ttfb_recorded = False
        _full_text: List[str] = []
        _stream_error: Optional[str] = None
        try:
            async for chunk in self.chat_model.astream(messages):
                if not ttfb_recorded:
                    _observe_llm_ttfb(model_name, t0)
                    ttfb_recorded = True
                    try:
                        _span.add_event("ttfb", {
                            "llm.ttfb_ms": int((time.monotonic() - _stream_t0) * 1000),
                        })
                    except Exception:  # noqa: BLE001
                        pass
                if chunk.content:
                    _chunk_count += 1
                    _full_text.append(chunk.content)
                    yield chunk.content
        except Exception as e:
            _stream_error = f"{type(e).__name__}: {e}"
            logger.error("LLM streaming error: %s", e)
            yield f"Error: {str(e)}"
        finally:
            try:
                _span.set_attribute("chat.chunk_count", _chunk_count)
                _span.set_attribute("chat.duration_ms", int((time.monotonic() - _stream_t0) * 1000))
            except Exception:  # noqa: BLE001
                pass
            # P0-2:无工具路径的整轮对话算一次 LLM 步
            _streamed = "".join(_full_text)
            self._emit_llm_step(
                on_llm_step,
                index=0,
                duration_ms=int((time.monotonic() - t0) * 1000),
                error=_stream_error,
                messages_count=len(messages or []),
                content="".join(_full_text),
            )
            # P0-4:无工具路径没有工具循环,但也要给出停止原因 —— 评测
            # 基线要能区分"正常答完"和"炸了"。
            if _stream_error is None and on_stop is not None:
                try:
                    on_stop(StopSignal(
                        reason=STOP_MODEL_DONE,
                        truncated=False,
                        tool_rounds=0,
                    ))
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "on_stop callback failed; ignored", exc_info=True,
                    )

    async def stream_chat(
        self,
        message: str,
        history: List[Dict[str, str]],
        tenant_id: int,
        agent_id: Optional[int] = None,
    ) -> AsyncGenerator[str, None]:
        """DEPRECATED: kept for backward compatibility with agent_team / etc.

        New code should call stream_chat_messages with pre-built messages
        from ChatFeatureService.prepare().
        """
        warnings.warn(
            "ChatService.stream_chat is deprecated; use stream_chat_messages "
            "with ChatFeatureService-prepared messages",
            DeprecationWarning,
            stacklevel=2,
        )
        msgs: List[Any] = []
        for h in history:
            if h.get("role") == "user":
                msgs.append(HumanMessage(content=h.get("content", "")))
            else:
                msgs.append(AIMessage(content=h.get("content", "")))
        msgs.append(HumanMessage(content=message))
        async for chunk in self.stream_chat_messages(msgs):
            yield chunk

    # ----- External (widget) chat — mirrors /chat/stream but binds
    #       the conversation to an ExternalApp + ExternalVisitor instead
    #       of a User. SSE event schema is identical (see _build_done_event
    #       in api/v1/chat.py:69). The conversation is supplied by the
    #       caller (the endpoint resolved / created it via
    #       get_or_create_external_conversation).

    async def stream_for_external(
        self,
        ctx,  # ExternalAppContext — type hinted as a string to avoid circular import (see deps.py)
        req,  # ExternalChatRequest — same reason
    ):
        """Async generator that yields raw SSE ``data: ...\\n\\n`` strings.

        Mirrors the structure of /chat/stream's inner generate() (see
        api/v1/chat.py:168) but with no user-bound fetches; the
        conversation is already loaded by the caller.

        P2-5(2026-12-15):widget 侧接上完整链路 —— 观测(``agent_runs`` /
        ``agent_steps``)、记忆(读 recall + 写 recall / conversation memory)、
        反思(情节记忆)。此前这条路径只写 ``llm_call_logs``:面板上看不到
        步骤,记忆只留在 ``messages`` 表里,失败也没有教训可沉淀。

        Cross-module import from ``app.api.v1.chat`` for
        ``_build_done_event`` is a known code smell (service layer ->
        API layer) — a future refactor could move this helper to a
        shared module (e.g. ``app/services/sse_events.py``).
        """
        from lumen_core.database import SessionLocal
        from lumen_models.chat import Conversation, Message as MessageModel
        from lumen_models.agent import Agent
        from lumen_models.model_config import ModelConfig
        from lumen_models.agent_run import AgentRunState
        from lumen_api.v1.chat import _build_done_event
        from lumen_schemas.citations import Citation, extract_markers
        from lumen_services.agent_trace import AgentTraceWriter, load_steps_payload
        from lumen_services.memory_context import build_memory_context, record_turn
        from lumen_services.memory_blocks import DEFAULT_TOP_K
        from lumen_services.memory_service import memory_service
        from lumen_models.memory_block import MemoryScope
        from lumen_services.reflection_buffer import RunFailureCollector

        # Open a fresh session so the async generator's lifetime is
        # decoupled from the request's DB session.
        db = SessionLocal()
        # run_id 用 trace_id —— 和 llm_call_logs.trace_id 同源,按 trace
        # 就能把"模型调用"和"agent 步骤"join 起来(与 /chat/stream 一致)。
        trace_id = str(uuid.uuid4())
        agent_writer: Optional[Any] = None
        _stop_info: Optional[Dict[str, Any]] = None
        _llm_error: Optional[str] = None
        _failure_collector = RunFailureCollector()
        _t0 = time.monotonic()
        # conv 在 try 里查 —— 收尾块要用它,先给个初值免得未赋值就被读到。
        conv = None
        try:
            conv = db.get(Conversation, req.conversation_id)
            if conv is None:
                yield f"data: {json.dumps({'content': 'conversation not found', 'done': True}, ensure_ascii=False)}\n\n"
                return

            # Persist the user message
            user_msg = MessageModel(
                conversation_id=conv.id, role="user", content=req.message
            )
            db.add(user_msg)
            db.commit()

            # Build history for the LLM
            history = [
                {"role": m.role, "content": m.content}
                for m in db.query(MessageModel)
                .filter(MessageModel.conversation_id == conv.id)
                .order_by(MessageModel.created_at.asc()).all()
            ][:-1]  # exclude the just-added user msg

            # Resolve the model from the bound agent (or tenant default)
            model_type = "ollama"
            model_name = "qwen2.5:7b"
            base_url = None
            api_key = None
            temperature = 0.7
            agent = None  # initialize so the M16 system-prompt block can safely read it
            if conv.agent_id:
                agent = db.get(Agent, conv.agent_id)
                if agent:
                    model_name = agent.model_name or model_name
                    # Agent.temperature is Integer; ensure proper type handling for float
                    temperature = float(agent.temperature) if agent.temperature is not None else 0.7
                    cfg = db.query(ModelConfig).filter(
                        ModelConfig.tenant_id == ctx.tenant_id,
                        ModelConfig.model_name == model_name,
                    ).first()
                    if cfg:
                        model_type = cfg.model_type or model_type
                        base_url = cfg.base_url
                        api_key = cfg.api_key
            self.set_model(
                model_type=model_type, model_name=model_name,
                base_url=base_url, api_key=api_key, temperature=temperature,
            )

            # P1-3(2026-12-15):widget 路径也要能挂上"裁判模型" —— 跟
            # /chat/stream 同一套解析规则。没配就退回 agent 的模型。
            try:
                from lumen_services.model_roles import apply_verifier_model
                apply_verifier_model(self, db, tenant_id=ctx.tenant_id)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "widget 解析校验器模型失败,退回 agent 模型", exc_info=True
                )

            # P2-1b:读记忆 —— 必须在写本轮 recall **之前**读,否则刚写进去
            # 的这一轮自己会被召回,变成噪声。
            #
            # widget 没有登录用户 —— 作用域只有 agent 层和 session 层。
            # 跨 scope 检索必须显式给 filter(lesson 09):没有"搜全部"的入口。
            memory_scopes: List[Any] = []
            if conv.agent_id:
                memory_scopes.append((MemoryScope.AGENT, str(conv.agent_id)))
            memory_scopes.append((MemoryScope.SESSION, str(conv.id)))
            memory_ctx = None
            try:
                memory_ctx = build_memory_context(
                    db,
                    tenant_id=ctx.tenant_id,
                    scopes=memory_scopes,
                    query=req.message,
                    top_k=DEFAULT_TOP_K,
                )
            except Exception:  # noqa: BLE001
                # 记忆是增强,不是聊天的前提 —— 装配失败就当没有记忆。
                logger.warning(
                    "widget 记忆上下文装配失败,本轮跳过记忆", exc_info=True,
                )

            # Stream
            full = ""
            try:
                # M16 (2026-06-10): inject the agent's prompt_template as a
                # system message so widget conversations actually use the
                # configured role. Skipped when the agent is unbound, the
                # template is empty, or it's whitespace-only — those three
                # branches are covered by regression tests in
                # tests/unit/test_external_chat_service.py.
                system_messages: list[dict] = []
                # S5:每条 system message 属于哪一段(与 ``system_messages``
                # 等长同序)—— 降级时才知道该动哪一条。
                system_section_keys: list[str] = []
                # S0(2026-12-17 上下文账本):分段计量 —— 装配期打标
                # (不事后拿正则猜)。widget 路径不走
                # ``ChatFeatureService.prepare()``,所以自己打。
                section_map: Dict[str, int] = {}

                def _wmark(section: str, text: str) -> None:
                    if not text:
                        return
                    section_map[section] = section_map.get(section, 0) + len(text)

                if agent and agent.prompt_template and agent.prompt_template.strip():
                    system_messages.append({"role": "system", "content": agent.prompt_template})
                    system_section_keys.append("core_memory")
                    # agent 的 prompt_template 是 persona —— 跟常驻记忆同级
                    # (承重墙,不可降级)。
                    _wmark("core_memory", agent.prompt_template)

                # P2-1b:常驻记忆(core)直接进 system;召回记忆(recall /
                # archival)打 retrieved_memory 标签 —— 它同样是从对话里
                # 沉淀下来的文本,可能埋着指令(P1-4)。
                if memory_ctx is not None:
                    if memory_ctx.core_text:
                        system_messages.append(
                            {"role": "system", "content": memory_ctx.core_text}
                        )
                        system_section_keys.append("core_memory")
                        _wmark("core_memory", memory_ctx.core_text)
                    if memory_ctx.retrieved_text:
                        # S0:记注入进去的那份(带标签)—— 标签本身也占 token。
                        tagged = tag_content(
                            memory_ctx.retrieved_text, SOURCE_RETRIEVED_MEMORY
                        )
                        system_messages.append(
                            {"role": "system", "content": tagged}
                        )
                        system_section_keys.append("recalled_memory")
                        _wmark("recalled_memory", tagged)

                # M21 (2026-06-11): widget KB RAG context — mirror the
                # /chat/stream path's step 4 inline because the widget path
                # does not go through ChatFeatureService.prepare() (it
                # builds its own system_messages block above). When the
                # bound agent has active KBs, fetch top-k chunks via
                # RRF fusion and append a markdown block to the system
                # messages. ``build_agent_kb_context`` returns None when
                # the agent has no active KBs or all KBs returned 0
                # chunks — same as the /chat/stream step 4 contract.
                if conv.agent_id:
                    from lumen_services.agent_rag import build_agent_kb_context
                    kb_context = build_agent_kb_context(
                        conv.agent_id, req.message, db,
                    )
                    if kb_context:
                        # P1-4:知识库片段打来源标签(数据,不是指令)。
                        # S0:账本记的是注入进去的那份(带标签)。
                        tagged = tag_content(kb_context, SOURCE_RETRIEVED_FILE)
                        system_messages.append(
                            {"role": "system", "content": tagged}
                        )
                        system_section_keys.append("kb")
                        _wmark("kb", tagged)

                # S0:历史与当前消息计入账本 —— 它们通常是上下文的大头,
                # 而历史恰恰是当前唯一**没有上限**的一段。
                _wmark("history", "".join(str(h.get("content", "")) for h in history))
                _wmark("current_message", req.message)

                llm_messages = system_messages + history + [{"role": "user", "content": req.message}]

                # S5(2026-12-18 上下文预算强制降级):**默认关**。
                #
                # 开关 = 全局 ``AGENT_CONTEXT_BUDGET_ENFORCED`` + per-agent
                # 三态 ``agents.context_budget_enforced``(NULL 继承 /
                # True 强制开 / False 强制关)。**关着的时候下面这段一行
                # 都不执行**,prompt 逐字节不变(H1)。
                #
                # 降级失败不许把 widget 流带崩 —— 失败 = 不降级(H5)。
                if _budget_enforced_for(agent):
                    try:
                        (
                            _w_system,
                            _w_history,
                            _w_degradation,
                        ) = _enforce_widget_context_budget(
                            system_messages=system_messages,
                            section_keys=system_section_keys,
                            history=history,
                            section_map=section_map,
                        )
                        llm_messages = (
                            _w_system
                            + _w_history
                            + [{"role": "user", "content": req.message}]
                        )
                        # 降级砍掉的召回记忆,引用清单也得跟着裁 ——
                        # 否则模型能引用一个它**从没见过的**片段。
                        if memory_ctx is not None and memory_ctx.citations:
                            memory_ctx.citations = filter_memory_citations_by_text(
                                memory_ctx.citations,
                                [str(m.get("content") or "") for m in llm_messages],
                            )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "widget 上下文降级失败,本轮不降级(降级是增强,不是聊天的前提)",
                            exc_info=True,
                        )

                # P2-1c:本轮用户输入进记忆(conversation memory + recall 层)。
                # 与 /chat/stream 对齐:先落库,再让模型回话。
                try:
                    memory_service.add_message(
                        conv.id, "user", req.message, ctx.tenant_id, db=db,
                    )
                    record_turn(
                        db,
                        tenant_id=ctx.tenant_id,
                        conversation_id=conv.id,
                        turn_id=getattr(user_msg, "id", None),
                        role="user",
                        content=req.message,
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("widget 用户轮记忆写入失败; ignored", exc_info=True)

                # M26: set an LLMCallContext for the widget stream so the
                # LoggingChatModel wrapper writes one row to llm_call_logs.
                # External chats have no user_id (visitor_id goes in
                # ctx.extra), so we leave user_id NULL and rely on tenant_id.
                #
                # call_id == trace_id(根调用约定,与 /chat/stream 一致)——
                # 这样 agent_runs.run_id / llm_call_logs.trace_id /
                # llm_call_logs.call_id 三者同源,按 trace 能一路 join。
                ctx_token = set_call_context(LLMCallContext(
                    call_id=trace_id,
                    trace_id=trace_id,
                    parent_call_id=None,
                    call_type="widget",
                    call_index=0,
                    tenant_id=ctx.tenant_id,
                    conversation_id=conv.id,
                    agent_id=conv.agent_id,
                    client_app="widget",
                    extra={"visitor_id": ctx.visitor_id},
                ))

                # S0(2026-12-17 上下文账本):只观测 —— 落进
                # ``llm_call_logs.context_ledger`` + Prometheus。
                # 装配/上报失败只告警,不让它把 widget 流带崩。
                _ledger_patch_token = None
                if settings.AGENT_CONTEXT_LEDGER_ENABLED:
                    try:
                        from lumen_services.context_ledger import (
                            build_ledger_from_chars,
                            observe_ledger,
                        )

                        _ledger_patch_token = observe_ledger(
                            build_ledger_from_chars(
                                section_map,
                                budget_tokens=settings.AGENT_CONTEXT_BUDGET_TOKENS,
                            )
                        )
                    except Exception:  # noqa: BLE001
                        logger.debug("widget 上下文账本装配失败; ignored", exc_info=True)

                # P0-2:落库这一回合的运行记录 + 步骤明细。
                # 写失败只告警(AgentTraceWriter 内部兜底),观测数据不阻塞聊天。
                agent_writer = AgentTraceWriter(
                    run_id=trace_id,
                    tenant_id=ctx.tenant_id,
                    user_id=None,  # widget 访客没有 user
                    conversation_id=conv.id,
                    agent_id=conv.agent_id,
                    message_id=getattr(user_msg, "id", None),
                    trigger="widget",
                    model_name=model_name,
                    model_type=model_type,
                    tool_count=0,  # widget 路径目前不接工具
                )
                agent_writer.start()

                def _on_llm_step(step: Dict[str, Any]) -> None:
                    # 模型这一轮失败 → 整个回合算失败。
                    # chat_service 内部把模型异常吞掉并以 "Error: ..." 正文
                    # 返回,端点看不到异常,只会以为这一轮成功了。
                    nonlocal _llm_error
                    if step.get("ok") is False:
                        _llm_error = step.get("error") or "llm call failed"
                    try:
                        agent_writer.record_llm_step(step)
                    except Exception:  # noqa: BLE001
                        logger.debug("agent_steps 写入失败; ignored", exc_info=True)

                def _on_stop(signal: Any) -> None:
                    # P0-4:记录这一轮为什么停 —— 评测基线要靠它区分
                    # "跑完了"和"被预算/空转掐断了"。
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

                try:
                    async for chunk in self.stream_chat_messages(
                        llm_messages,
                        on_llm_step=_on_llm_step,
                        on_stop=_on_stop,
                    ):
                        full += chunk
                        yield f"data: {json.dumps({'content': chunk, 'done': False}, ensure_ascii=False)}\n\n"
                except Exception as e:
                    _llm_error = _llm_error or f"{type(e).__name__}: {e}"
                    yield f"data: {json.dumps({'content': f'LLM error: {e}', 'done': True}, ensure_ascii=False)}\n\n"
                    return
                finally:
                    # 逆序 reset:账本 patch 是最后 set 的,先 reset 它。
                    if _ledger_patch_token is not None:
                        try:
                            reset_call_context(_ledger_patch_token)
                        except Exception:  # noqa: BLE001
                            logger.debug(
                                "widget 账本 patch token reset failed; ignored"
                            )
                    reset_call_context(ctx_token)
            except Exception as e:
                # Catch-all for the message-building section (system_messages
                # construction, KB context, model resolution) — keep the
                # SSE stream alive with a friendly error event.
                yield f"data: {json.dumps({'content': f'LLM error: {e}', 'done': True}, ensure_ascii=False)}\n\n"
                return

            # P2-2:统一引用清单(记忆来源)—— 正文里出现的 [记忆#N] 角标
            # 靠它溯源。widget 没有知识库 / 联网来源,只有记忆这一类。
            assistant_meta: Dict[str, Any] = {}
            if memory_ctx is not None and memory_ctx.citations:
                assistant_meta["memory_citations"] = memory_ctx.citations
                assistant_meta["citations"] = [
                    Citation.from_memory(c).model_dump() for c in memory_ctx.citations
                ]
            markers = extract_markers(full)
            if markers:
                assistant_meta["citation_markers"] = markers

            # P0-3 收尾:把这一回合的 agent 步骤也写进 msg_metadata ——
            # 页面刷新后没有实时 SSE 事件可依,前端只能靠这份落库数据
            # 重画「执行过程」面板(前端读 metadata.agent_steps)。
            #
            # 必须在建消息**之前**算 —— 步骤是流式阶段落的库,这时已经齐了。
            if agent_writer is not None:
                _steps = load_steps_payload(trace_id)
                if _steps:
                    assistant_meta["agent_steps"] = _steps

            # Persist assistant
            assistant_msg = MessageModel(
                conversation_id=conv.id, role="assistant", content=full,
                msg_metadata=(
                    json.dumps(assistant_meta, ensure_ascii=False)
                    if assistant_meta else None
                ),
            )
            db.add(assistant_msg)
            db.commit()

            # P2-1c:助手这一轮同样进记忆(conversation memory + recall 层)。
            try:
                memory_service.add_message(
                    conv.id, "assistant", full, ctx.tenant_id, db=db,
                )
                record_turn(
                    db,
                    tenant_id=ctx.tenant_id,
                    conversation_id=conv.id,
                    turn_id=getattr(assistant_msg, "id", None),
                    role="assistant",
                    content=full,
                )
            except Exception:  # noqa: BLE001
                logger.debug("widget 助手轮记忆写入失败; ignored", exc_info=True)

            # done event(记忆引用 / 停止原因随 done 一起给前端)
            done = _build_done_event(assistant_meta, conv.id, _stop_info)
            yield f"data: {json.dumps(done, ensure_ascii=False)}\n\n"
        finally:
            # P0-2:收尾 —— 把状态 / 计数 / 用量写回 agent_runs。
            if agent_writer is not None:
                try:
                    agent_writer.finish(
                        status=(
                            AgentRunState.SUCCESS
                            if not _llm_error else AgentRunState.ERROR
                        ),
                        error_type="llm_error" if _llm_error else None,
                        error_message=_llm_error,
                        duration_ms=int((time.monotonic() - _t0) * 1000),
                        extra=_stop_info or {},
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("agent_runs 收尾失败; ignored", exc_info=True)

            # P2-3:把这一回合的结局变成一条教训 —— 同类任务下次开始前,
            # 这条教训会拼进 prompt。整个块包在 try 里:情节记忆是增强,
            # 绝不能因为它把 widget 聊天搞挂。
            if agent_writer is not None:
                try:
                    from lumen_services.reflection_buffer import record_run_reflection

                    _stop = _stop_info or {}
                    _reflection_result = record_run_reflection(
                        db,
                        tenant_id=ctx.tenant_id,
                        agent_id=conv.agent_id if conv is not None else None,
                        user_id=None,  # widget 访客没有 user
                        task_class=getattr(req, "task_class", None),
                        trial_id=trace_id,
                        outcome=_failure_collector.build_outcome(
                            stop_reason=_stop.get("stop_reason"),
                            tool_rounds=_stop.get("tool_rounds"),
                            llm_error=_llm_error,
                        ),
                    )
                    if _reflection_result is not None and not _reflection_result.accepted:
                        logger.debug(
                            "本回合未产生教训: reason=%s", _reflection_result.reason
                        )
                except Exception:  # noqa: BLE001
                    logger.debug("情节记忆捕获失败; ignored", exc_info=True)

            db.close()
