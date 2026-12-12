"""OTel GenAI semantic convention (gen_ai.*) attribute contract.

Aligns Lumen's manual spans with the OpenTelemetry GenAI semantic
conventions so that off-the-shelf GenAI observability backends
(Langfuse / Phoenix / Opik) can read our traces without a custom
adapter.

Why a local module instead of importing the constants from
``opentelemetry.semconv``:
- The installed ``opentelemetry-semantic-conventions`` is 0.57b0, whose
  GenAI attributes are still the *old* incubating set (``gen_ai.system``,
  ``gen_ai.prompt``). The current convention renamed ``gen_ai.system`` to
  ``gen_ai.provider.name`` and moved content to events.
- Importing from the package would couple our attribute names to a
  pinned version of an experimental spec. Keeping the strings here means
  a semconv upgrade is a one-file diff.

Target convention: ``gen_ai_latest_experimental``.

Note on ``OTEL_SEMCONV_STABILITY_OPT_IN``:
that env var gates which semconv the *auto-instrumentation* libraries
emit (httpx / sqlalchemy / celery / fastapi — none of which emit
``gen_ai.*`` today). Our spans are manual, so we write the attribute
names directly and do **not** depend on that opt-in.

Content opt-in:
``gen_ai.input.messages`` / ``gen_ai.output.messages`` carry prompt and
completion text. By default we do **not** write them (PII / prompt-leak
risk, plus a large span payload). Set ``GEN_AI_CONTENT_OPT_IN=1`` to
enable; the content is then also referenced by id so a backend can join
back to the full row in ``llm_call_logs``.
"""
from __future__ import annotations

import os
from typing import Any, Dict, Optional

# ---------------------------------------------------------------------------
# operation.name 取值
# ---------------------------------------------------------------------------

# 单次模型调用(对应 llm.chat span)
OP_CHAT = "chat"
# 一次完整的 agent 回合 —— 含工具循环(对应 chat.stream / chat.endpoint span)
OP_INVOKE_AGENT = "invoke_agent"
# 一次工具执行(对应 execute_tool span)
OP_EXECUTE_TOOL = "execute_tool"
# 非对话式生成(图像 / TTS / 字幕)
OP_GENERATE_CONTENT = "generate_content"

# ---------------------------------------------------------------------------
# attribute key
# ---------------------------------------------------------------------------

GEN_AI_OPERATION_NAME = "gen_ai.operation.name"
GEN_AI_PROVIDER_NAME = "gen_ai.provider.name"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_RESPONSE_MODEL = "gen_ai.response.model"
GEN_AI_RESPONSE_ID = "gen_ai.response.id"
GEN_AI_CONVERSATION_ID = "gen_ai.conversation.id"
GEN_AI_AGENT_ID = "gen_ai.agent.id"
GEN_AI_AGENT_NAME = "gen_ai.agent.name"
GEN_AI_TOOL_NAME = "gen_ai.tool.name"
GEN_AI_TOOL_CALL_ID = "gen_ai.tool.call.id"
GEN_AI_TOOL_DESCRIPTION = "gen_ai.tool.description"
GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
GEN_AI_USAGE_TOTAL_TOKENS = "gen_ai.usage.total_tokens"
GEN_AI_OUTPUT_TYPE = "gen_ai.output.type"
GEN_AI_INPUT_MESSAGES = "gen_ai.input.messages"
GEN_AI_OUTPUT_MESSAGES = "gen_ai.output.messages"

# ---------------------------------------------------------------------------
# provider.name 映射
# ---------------------------------------------------------------------------

# 项目里的 model_type → semconv provider.name。
# 未列出的走 _fallback_provider(原样小写),因为该 attribute 是开放字符串
# (semconv 只给推荐值,不强制枚举)。
_PROVIDER_BY_MODEL_TYPE: Dict[str, str] = {
    "ollama": "ollama",
    "openai": "openai",
    "anthropic": "anthropic",
    "azure": "azure.ai.openai",
    "azure_openai": "azure.ai.openai",
    "dashscope": "alibaba_cloud.ail",
    "bedrock": "aws.bedrock",
    "gemini": "gcp.gemini",
    "deepseek": "deepseek",
    "mistral": "mistral_ai",
}


def provider_name(model_type: Optional[str]) -> str:
    """把项目内部的 model_type 映射成 semconv 的 provider.name。

    Args:
        model_type: ``ModelConfig.model_type`` 的值(ollama / openai /
            anthropic / minimax / zhipu / ...),也可能为 None。

    Returns:
        provider 名字符串。未识别的类型原样小写返回 —— semconv 的
        ``gen_ai.provider.name`` 是开放属性,后端按字符串分组即可。
    """
    if not model_type:
        return "unknown"
    key = str(model_type).strip().lower()
    if not key:
        return "unknown"
    return _PROVIDER_BY_MODEL_TYPE.get(key, key)


# ---------------------------------------------------------------------------
# content opt-in
# ---------------------------------------------------------------------------

# 写 prompt / completion 正文到 span 的开关。默认关 —— span 会进
# OTLP collector 落盘,正文既含 PII 又可能含注入内容。
GEN_AI_CONTENT_OPT_IN = "GEN_AI_CONTENT_OPT_IN"
_TRUTHY = {"1", "true", "yes", "on"}


def content_opt_in() -> bool:
    """是否允许把 prompt / completion 正文写进 span attribute。

    由环境变量 ``GEN_AI_CONTENT_OPT_IN`` 控制(默认关闭)。每次调用都读
    env 而不是 import 时缓存 —— dev 期改 env 重启即可,测试可以
    monkeypatch env 切。
    """
    return (os.getenv(GEN_AI_CONTENT_OPT_IN) or "").strip().lower() in _TRUTHY


# ---------------------------------------------------------------------------
# attribute 组装
# ---------------------------------------------------------------------------


def build_usage_attrs(usage: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """把项目内部的 token 统计映射成 semconv 的 usage attribute。

    项目内 ``extract_usage`` 产出的 key 是 ``prompt_tokens`` /
    ``completion_tokens`` / ``total_tokens``(LangChain / OpenAI 习惯),
    semconv 用的是 ``input_tokens`` / ``output_tokens``。这里做一次改名。

    Args:
        usage: ``extract_usage`` 的返回值,None 或空 dict 都返回空 dict。

    Returns:
        ``gen_ai.usage.*`` attribute dict;拿不到的指标直接不出现
        (不写 0 —— 0 和"没测到"在告警里是两回事)。
    """
    if not usage:
        return {}
    attrs: Dict[str, Any] = {}
    in_tok = usage.get("input_tokens", usage.get("prompt_tokens"))
    out_tok = usage.get("output_tokens", usage.get("completion_tokens"))
    total_tok = usage.get("total_tokens")
    if in_tok is not None:
        attrs[GEN_AI_USAGE_INPUT_TOKENS] = int(in_tok)
    if out_tok is not None:
        attrs[GEN_AI_USAGE_OUTPUT_TOKENS] = int(out_tok)
    if total_tok is not None:
        attrs[GEN_AI_USAGE_TOTAL_TOKENS] = int(total_tok)
    elif in_tok is not None or out_tok is not None:
        # 没给 total 但给了分量 —— 补一个,后端算百分比时省事
        attrs[GEN_AI_USAGE_TOTAL_TOKENS] = int(in_tok or 0) + int(out_tok or 0)
    return attrs


def build_model_attrs(
    *,
    provider: Optional[str],
    request_model: Optional[str],
    response_model: Optional[str] = None,
) -> Dict[str, Any]:
    """组装 provider / model 相关的 attribute。"""
    attrs: Dict[str, Any] = {}
    if provider:
        attrs[GEN_AI_PROVIDER_NAME] = str(provider)
    if request_model:
        attrs[GEN_AI_REQUEST_MODEL] = str(request_model)
    if response_model:
        attrs[GEN_AI_RESPONSE_MODEL] = str(response_model)
    return attrs


def build_agent_attrs(
    *,
    agent_id: Optional[Any] = None,
    agent_name: Optional[str] = None,
    conversation_id: Optional[Any] = None,
) -> Dict[str, Any]:
    """组装 agent / conversation 定位 attribute。"""
    attrs: Dict[str, Any] = {}
    if agent_id is not None:
        attrs[GEN_AI_AGENT_ID] = str(agent_id)
    if agent_name:
        attrs[GEN_AI_AGENT_NAME] = str(agent_name)
    if conversation_id is not None:
        attrs[GEN_AI_CONVERSATION_ID] = str(conversation_id)
    return attrs


def build_tool_attrs(
    *,
    tool_name: Optional[str],
    tool_call_id: Optional[str] = None,
    tool_description: Optional[str] = None,
) -> Dict[str, Any]:
    """组装工具调用定位 attribute。"""
    attrs: Dict[str, Any] = {}
    if tool_name:
        attrs[GEN_AI_TOOL_NAME] = str(tool_name)
    if tool_call_id:
        attrs[GEN_AI_TOOL_CALL_ID] = str(tool_call_id)
    if tool_description:
        attrs[GEN_AI_TOOL_DESCRIPTION] = str(tool_description)
    return attrs


# ---------------------------------------------------------------------------
# 写入 span 的安全封装
# ---------------------------------------------------------------------------


def apply_attrs(span: Any, attrs: Dict[str, Any]) -> None:
    """把 attribute dict 写到 span 上;任何异常都吞掉。

    可观测性永远不应该让业务挂掉 —— 写 attribute 失败只 debug 日志。
    """
    if span is None or not attrs:
        return
    for key, value in attrs.items():
        if value is None:
            continue
        try:
            span.set_attribute(key, value)
        except Exception:  # noqa: BLE001
            # 单个 attribute 写失败(类型不被 backend 接受等)不影响其它
            return


__all__ = [
    "OP_CHAT",
    "OP_INVOKE_AGENT",
    "OP_EXECUTE_TOOL",
    "OP_GENERATE_CONTENT",
    "GEN_AI_OPERATION_NAME",
    "GEN_AI_PROVIDER_NAME",
    "GEN_AI_REQUEST_MODEL",
    "GEN_AI_RESPONSE_MODEL",
    "GEN_AI_RESPONSE_ID",
    "GEN_AI_CONVERSATION_ID",
    "GEN_AI_AGENT_ID",
    "GEN_AI_AGENT_NAME",
    "GEN_AI_TOOL_NAME",
    "GEN_AI_TOOL_CALL_ID",
    "GEN_AI_TOOL_DESCRIPTION",
    "GEN_AI_USAGE_INPUT_TOKENS",
    "GEN_AI_USAGE_OUTPUT_TOKENS",
    "GEN_AI_USAGE_TOTAL_TOKENS",
    "GEN_AI_OUTPUT_TYPE",
    "GEN_AI_INPUT_MESSAGES",
    "GEN_AI_OUTPUT_MESSAGES",
    "GEN_AI_CONTENT_OPT_IN",
    "provider_name",
    "content_opt_in",
    "build_usage_attrs",
    "build_model_attrs",
    "build_agent_attrs",
    "build_tool_attrs",
    "apply_attrs",
]
