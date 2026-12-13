"""P2-3c — 可选的 LLM 自反思器(课程 phase 14 lesson 03 的 Self-Reflector)。

课程里的 Reflexion = **Actor + Evaluator + Self-Reflector + Episodic Memory**。
本项目已经有前两块:

- **Actor** —— agent 循环(``lumen_services/chat_service.py``);
- **Evaluator** —— P1-3 的工具接地校验器(``lumen_services/agent_verifier.py``);
- **Episodic Memory** —— P2-3 的情节记忆缓冲区(``lumen_services/reflection_buffer.py``)。

这个模块补上第三块:**用模型把一次失败翻译成一条自然语言的教训**。

为什么默认关掉(``AGENT_REFLECTION_LLM_ENABLED=False``):

- 确定性模板(``build_reflection``)已经满足课程要求的形状
  ("failed to do X because Y; next time, Z"),零延迟、零成本、行为可复现;
- LLM 版本要多花一次调用,输出还有随机性 —— 反思会**直接拼进后续
  prompt**,不确定性会被持续放大。

开着的时候 LLM 输出也**必须**过同一道确定性质量门
(``check_reflection_content``):说得再好,不含因果 / 没有下一步动作 /
夹带密钥,一律拒收并回退到确定性模板。

判定与执行分离(lesson 38):**质量门不调模型** —— 全是确定性检查;
调模型只发生在"生成正文"这一步。
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any, Optional

from lumen_core.llm_call_context import (
    LLMCallContext,
    get_call_context,
    reset_call_context,
    set_call_context,
)
from lumen_services.reflection_buffer import (
    FAILURE_KIND_LABELS,
    MAX_REFLECTION_CHARS,
    FailureSignal,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 自反思器的 prompt —— 跟生成 prompt 结构不同,防"橡皮图章"。
REFLECTOR_PROMPT = """你是一个 AI 智能体的自我反思器。智能体刚刚执行任务失败,
你要把这次失败总结成一条**下次能直接照做的教训**。

失败类型:{kind_label}
出问题的工具:{tool}
错误信息:{error}
校验不通过的具体条目:{violations}

请用**一句中文**总结这条教训,严格按下面的形状写:

"本次任务没能完成,因为<具体原因>;下次<具体可执行的动作>。"

硬要求:
1. "因为"后面必须具体到工具名 / 参数名 / 错误信息,不要写"参数不对"这种空话;
2. "下次"后面必须是一个**能执行的动作**(例如"先调用 xxx 接口取字段 yyy,再传给 zzz"),
   禁止写"下次小心一点""更仔细""再努力"这种没有动作的空话;
3. 不要出现任何密钥 / 令牌 / 密码 / 手机号 / 邮箱;
4. 只输出这一句话,不要解释,不要加引号,不要换行。
"""

#: 模型输出里常见的包裹字符 —— 清掉。
_WRAP_CHARS = "\"'“”‘’`《》「」"

#: 自反思器默认超时(秒)。
DEFAULT_TIMEOUT_S = 15


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReflectorSettings:
    """LLM 自反思器的开关与参数。"""

    enabled: bool = False
    model_name: str = ""
    temperature: float = 0.0
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_chars: int = MAX_REFLECTION_CHARS


def reflector_settings() -> ReflectorSettings:
    """从配置读自反思器设置。

    刻意**懒加载** —— 这个模块只在开关打开时才会被 import,不该在
    import 期就依赖 ``settings``(单元测试里 settings 还没初始化)。
    """
    try:
        from lumen_core.config import settings

        return ReflectorSettings(
            enabled=bool(getattr(settings, "AGENT_REFLECTION_LLM_ENABLED", False)),
            model_name=str(getattr(settings, "AGENT_REFLECTION_LLM_MODEL", "") or ""),
            temperature=float(
                getattr(settings, "AGENT_REFLECTION_LLM_TEMPERATURE", 0.0) or 0.0
            ),
            timeout_s=float(
                getattr(settings, "AGENT_REFLECTION_LLM_TIMEOUT_S", DEFAULT_TIMEOUT_S)
                or DEFAULT_TIMEOUT_S
            ),
            max_chars=int(
                getattr(settings, "AGENT_REFLECTION_LLM_MAX_CHARS", MAX_REFLECTION_CHARS)
                or MAX_REFLECTION_CHARS
            ),
        )
    except Exception:  # noqa: BLE001
        logger.debug("读取自反思器配置失败,按默认值处理", exc_info=True)
        return ReflectorSettings()


# ---------------------------------------------------------------------------
# prompt
# ---------------------------------------------------------------------------


def build_reflector_prompt(signal: FailureSignal) -> str:
    """把失败信号拼成自反思器的 prompt。"""
    tool = (signal.tool_name or "(未提供)").strip()[:120]
    error = (signal.error or "(无)").strip()[:400]
    violations = "、".join(str(v)[:120] for v in (signal.violations or [])[:3]) or "(无)"
    return REFLECTOR_PROMPT.format(
        kind_label=FAILURE_KIND_LABELS.get(signal.kind, signal.kind),
        tool=tool,
        error=error,
        violations=violations,
    )


def clean_reflection(text: str, *, max_chars: int = MAX_REFLECTION_CHARS) -> str:
    """清洗模型输出 —— 只留那一句话。

    模型经常会"热情过头":加引号、加解释、写成两行。这里只取第一段
    非空文本,去掉包裹字符,压掉内部多余空白,再截断到上限。

    Args:
        text: 模型原始输出。
        max_chars: 保留的最大字符数。

    Returns:
        清洗后的正文;没内容时返回空串。
    """
    if not text:
        return ""
    lines = [line.strip() for line in str(text).splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        return ""
    body = lines[0]
    body = body.strip(_WRAP_CHARS).strip()
    body = re.sub(r"\s+", " ", body)
    if len(body) > max_chars:
        body = body[:max_chars]
    return body


# ---------------------------------------------------------------------------
# 自反思器
# ---------------------------------------------------------------------------


class SelfReflector:
    """LLM 自反思器 —— 把一次失败翻译成一条教训。

    Usage:
        reflector = SelfReflector(model)
        text = reflector.reflect(signal)   # 失败/不合格时返回空串

    Args:
        model: 任何有 ``.invoke(messages)`` 的模型对象(LangChain ChatModel)。
            **不要**给它绑工具 —— 自反思器只做总结。
        timeout_s: 单次调用的超时(秒)。
        max_chars: 输出保留的最大字符数。
    """

    def __init__(
        self,
        model: Any,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_chars: int = MAX_REFLECTION_CHARS,
    ) -> None:
        self.model = model
        self.timeout_s = float(timeout_s)
        self.max_chars = int(max_chars)

    # -- 内部 ---------------------------------------------------------------

    def _build_context(self) -> LLMCallContext:
        """构造 LLMCallContext(call_type="agent_reflector")。

        继承外层 trace_id —— 自反思跟主链路在同一条 trace 上,dashboard
        能直接看到"这次回答被反思过"。
        """
        parent = get_call_context()
        return LLMCallContext(
            call_id=str(uuid.uuid4()),
            trace_id=parent.trace_id if parent else str(uuid.uuid4()),
            parent_call_id=parent.call_id if parent else None,
            call_type="agent_reflector",
            call_index=0,
            conversation_id=parent.conversation_id if parent else None,
            agent_id=parent.agent_id if parent else None,
            tenant_id=parent.tenant_id if parent else None,
            user_id=parent.user_id if parent else None,
            extra={},
        )

    def _call_model(self, prompt: str) -> str:
        """调模型拿原始文本输出(带 trace / llm_call_logs)。"""
        ctx = self._build_context()
        token = set_call_context(ctx)
        try:
            response = self.model.invoke([{"role": "user", "content": prompt}])
            return str(getattr(response, "content", response) or "")
        finally:
            reset_call_context(token)

    # -- 对外 ---------------------------------------------------------------

    def reflect(self, signal: FailureSignal) -> str:
        """生成一条教训正文。

        **绝不 raise** —— 自反思器出问题(模型挂了 / 超时 / 输出没法用)
        时返回空串,由调用方回退到确定性模板。聊天主链路不能因为反思
        故障全挂。

        Args:
            signal: 失败信号。

        Returns:
            教训正文;失败时是空串。
        """
        try:
            raw = self._call_model(build_reflector_prompt(signal))
        except Exception:  # noqa: BLE001
            logger.warning("LLM 自反思调用失败,退回确定性模板", exc_info=True)
            return ""
        return clean_reflection(raw, max_chars=self.max_chars)


def build_reflector(service: Any) -> Optional[SelfReflector]:
    """按聊天服务已配好的模型,构造一个自反思器。

    尽量用**独立的 temperature=0 模型** —— 同一个模型兼任生成和反思,
    容易"自己夸自己"(课程 hard reject:橡皮图章)。拿不到独立配置时
    退回 agent 的模型。

    Args:
        service: ``ChatService`` 实例(或任何有 ``chat_model`` /
            ``_model_kwargs`` 的对象)。

    Returns:
        ``SelfReflector``;开关关掉 / 构造失败时返回 None。
    """
    cfg = reflector_settings()
    if not cfg.enabled:
        return None

    model: Any = getattr(service, "chat_model", None)
    if model is None:
        return None

    kwargs = getattr(service, "_model_kwargs", None)
    if kwargs:
        try:
            from lumen_services.model_loader import create_chat_model

            model = create_chat_model(
                model_type=kwargs["model_type"],
                model_name=cfg.model_name or kwargs["model_name"],
                base_url=kwargs.get("base_url"),
                api_key=kwargs.get("api_key"),
                temperature=cfg.temperature,
                timeout=int(cfg.timeout_s),
            )
        except Exception:  # noqa: BLE001
            logger.warning("自反思器独立模型构造失败,退回 agent 模型", exc_info=True)
            model = getattr(service, "chat_model", None)

    return SelfReflector(model, timeout_s=cfg.timeout_s, max_chars=cfg.max_chars)


__all__ = [
    "DEFAULT_TIMEOUT_S",
    "REFLECTOR_PROMPT",
    "ReflectorSettings",
    "SelfReflector",
    "build_reflector",
    "build_reflector_prompt",
    "clean_reflection",
    "reflector_settings",
]
