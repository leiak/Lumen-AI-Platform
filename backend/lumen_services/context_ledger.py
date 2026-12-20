"""上下文账本(Context Ledger)—— 把「被拼出来的 prompt」变成可分配的资源。

**为什么需要它**(2026-12-17 虚拟上下文方案 S0):

课程 phase 14 / lesson 07(MemGPT)的核心命题是「**上下文窗口是有限预算,
记忆放外部按需换入换出**」。本项目在记忆分层上已经做掉了 Letta 化的
约 80%(P2-1a/b/c 三层记忆 + scope 隔离 + 引用契约 + 情节记忆 +
版本链 / invalidate 不删除),但**预算这一半还没落地**:

- 各段各有各的局部上限(召回记忆 4000 字符 / 单条 500 字符、
  core 块 2000 字符、KB top-3),但**没有任何一处把它们加起来**。
- 历史消息在管线 B(`/chat/stream`、widget)里是**全量加载**的
  (``lumen_api/v1/chat.py`` 里 ``.all()``),没有窗口、没有 token 上限。
- 没有任何地方计算「一次请求的 prompt 到底有多大」。

所以长会话必然膨胀 —— 这不是假设,是现状。

本模块是**纯函数层**(无 IO、无 DB、无全局状态),做三件事:

1. **计量** —— 把一次请求的上下文按段归类,给出每段与总量的近似 token 数;
2. **判定** —— 超预算时给出「该降哪几段、按什么顺序」的降级计划
   (**只出计划,不执行** —— 执行是 S5 的事,而且默认关);
3. **序列化** —— 给 OTel / Prometheus / ``llm_call_logs`` 落库用。

末尾的 ``observe_ledger`` 是本模块**唯一有副作用**的部分(上报 Prometheus +
挂调用上下文),单独拆出来是为了让「算账」和「报账」能分别被测。

**分段是「装配期打标」,不是事后猜的** —— 调用方在拼 prompt 的当下就知道
这一段是什么(是 core 记忆?是召回记忆?是 KB?),把这个标注一起传进来。
事后靠正则猜标签会猜错(护栏文案里就含一个字面量的标签示例)。

**token 估算是近似的** —— 沿用项目既有的「4 字符 ≈ 1 token」启发式
(同 ``lumen_services/agents/memory.py::_approx_tokens``),不引 tiktoken
(多一个依赖,收益不抵)。账本里所有 token 数都标了 ``approx``。

Spec: docs-internal/superpowers/specs/2026-12-17-agent-virtual-context-spec.md §5.1
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 分段定义
# ---------------------------------------------------------------------------

#: 上下文分段 —— 与 ``chat_features.prepare()`` 的装配顺序一一对应。
#:
#: 顺序即**降级顺序的逆序**:装配时先放的(护栏 / 技能 / core 记忆)更重要。
CONTEXT_SECTIONS: Tuple[str, ...] = (
    "guardrail",
    "skills",
    "core_memory",
    "attachments",
    "web",
    "thinking",
    "recalled_memory",
    "lessons",
    "kb",
    "tools",
    "history",
    "current_message",
)


@dataclass(frozen=True)
class SectionPolicy:
    """一段上下文的降级策略。

    Attributes:
        degradable: 超预算时这一段允许被压缩 / 丢弃吗。
        degrade_order: 降级顺序,数字越小越先降;0 = 永不降级。
    """

    degradable: bool
    degrade_order: int


#: 每段的降级策略。
#:
#: **永不降级**的四段是有理由的:
#:
#: - ``guardrail`` —— 安全护栏,降了等于把注入面重新打开;
#: - ``core_memory`` —— 常驻 persona / 任务约束,是承重墙;
#: - ``current_message`` —— 用户这一轮说的话,降了等于没回答;
#: - ``tools`` —— 砍工具等于改变 agent 的能力,不是"压缩上下文"。
#:
#: 其余按「可再生程度」降级:``degrade_order`` = 该段在全局降级序列
#: ``DEGRADE_SEQUENCE`` 里**第一次出现**的次序(数字小 = 靠前)。
#: 注意序列是**动作级交错**的 —— 历史会先被压成摘要(第一次出现),
#: 之后才轮到它被丢尾巴(那时召回 / KB 已经降过了)。
SECTION_POLICIES: Dict[str, SectionPolicy] = {
    "guardrail": SectionPolicy(degradable=False, degrade_order=0),
    "core_memory": SectionPolicy(degradable=False, degrade_order=0),
    "current_message": SectionPolicy(degradable=False, degrade_order=0),
    "tools": SectionPolicy(degradable=False, degrade_order=0),
    # agent 人格(``agents.prompt_template``)—— 跟 core_memory 同级:
    # 它是 agent 自己的身份约束,砍掉等于换了个人格。降级永远不动它。
    "agent_persona": SectionPolicy(degradable=False, degrade_order=0),
    # 可降级:数字小 = 先降
    "history": SectionPolicy(degradable=True, degrade_order=10),
    "recalled_memory": SectionPolicy(degradable=True, degrade_order=20),
    "kb": SectionPolicy(degradable=True, degrade_order=30),
    "lessons": SectionPolicy(degradable=True, degrade_order=40),
    "attachments": SectionPolicy(degradable=True, degrade_order=50),
    "web": SectionPolicy(degradable=True, degrade_order=60),
    "skills": SectionPolicy(degradable=True, degrade_order=70),
    "thinking": SectionPolicy(degradable=True, degrade_order=80),
}


@dataclass(frozen=True)
class DegradeAction:
    """一个降级动作。

    Attributes:
        section: 动作作用在哪一段。
        action: 动作名(summarize / drop_tail / reduce_top_k / collapse /
            drop_all)—— 执行方(S5)按名字去落实。
        reclaim_ratio: 这一步预计能回收**该段原始**多少比例的 token。
        note: 给执行方的说明(例:"top_k 5 → 3")。
    """

    section: str
    action: str
    reclaim_ratio: float
    note: str = ""


#: 全局降级动作序列 —— **动作级**排序,不是段级。
#:
#: 为什么不是「先把一段降到底再换下一段」:历史压成摘要之后,往往还差
#: 一点点;这时候降一档召回记忆(top_k 5 → 3)比直接丢历史尾巴划算得多
#: —— 摘要把 60% 的历史换成了"还能看出脉络"的摘要,而丢尾巴是把
#: 对话**真的**丢掉。所以顺序是交错的:
#:
#: 1. ``history.summarize``      —— 历史压成一条摘要(脉络还在)
#: 2. ``recalled_memory`` 5→3   —— 召回少取两条
#: 3. ``kb`` 3→2                —— KB 少取一块
#: 4. ``history.drop_tail``      —— 摘要装不下时,丢最早的对话
#: 5. ``lessons.collapse``       —— 教训折成一行
#:
#: 后面的 ``drop_all`` 是"实在没别的可降了"的兜底:附件 / 联网结果 /
#: 技能 / 深度思考提示 —— 它们要么可再生,要么丢了不影响主线。
#:
#: ``reclaim_ratio`` 是**估算**,用于把「超了多少 token」翻译成
#: 「该降哪几步」。真正的回收量取决于执行方的实现 —— 所以这些数字
#: 只用于排计划,不用来断言。
DEGRADE_SEQUENCE: Tuple[DegradeAction, ...] = (
    DegradeAction("history", "summarize", 0.6, "历史压成一条摘要"),
    DegradeAction("recalled_memory", "reduce_top_k", 0.40, "召回 top_k 5 → 3"),
    DegradeAction("kb", "reduce_top_k", 0.33, "KB chunk 3 → 2"),
    DegradeAction("recalled_memory", "reduce_top_k", 0.60, "召回 top_k 3 → 1"),
    DegradeAction("kb", "reduce_top_k", 0.67, "KB chunk 2 → 1"),
    DegradeAction("history", "drop_tail", 0.4, "历史尾部丢弃"),
    DegradeAction("lessons", "collapse", 0.5, "教训折叠成一行"),
    DegradeAction("lessons", "drop_all", 0.5, "教训全丢"),
    DegradeAction("attachments", "drop_all", 1.0, "附件内容全丢"),
    DegradeAction("web", "drop_all", 1.0, "联网结果全丢"),
    DegradeAction("skills", "drop_all", 1.0, "技能提示全丢"),
    DegradeAction("thinking", "drop_all", 1.0, "深度思考提示全丢"),
)


#: 每段可用的降级动作(按全局序列里该段出现的先后)。
#:
#: 保留这张表是因为「某段能降成什么样」是**该段自己的属性**(执行方
#: 按段查表更顺手);全局先后顺序看 ``DEGRADE_SEQUENCE``。
SECTION_DEGRADE_ACTIONS: Dict[str, Tuple[DegradeAction, ...]] = {
    # 历史:先压成一条摘要(还能留个大纲),再从尾部丢弃。
    "history": (
        DegradeAction("history", "summarize", 0.6, "历史压成一条摘要"),
        DegradeAction("history", "drop_tail", 0.4, "历史尾部丢弃"),
    ),
    # 召回记忆:top_k 5 → 3 → 1,再全丢。
    "recalled_memory": (
        DegradeAction("recalled_memory", "reduce_top_k", 0.40, "召回 top_k 5 → 3"),
        DegradeAction("recalled_memory", "reduce_top_k", 0.60, "召回 top_k 3 → 1"),
        DegradeAction("recalled_memory", "drop_all", 1.0, "召回全丢"),
    ),
    # KB 片段:3 → 2 → 1,再全丢。
    "kb": (
        DegradeAction("kb", "reduce_top_k", 0.33, "KB chunk 3 → 2"),
        DegradeAction("kb", "reduce_top_k", 0.67, "KB chunk 2 → 1"),
        DegradeAction("kb", "drop_all", 1.0, "KB 全丢"),
    ),
    # 教训:折叠成一行,再全丢。
    "lessons": (
        DegradeAction("lessons", "collapse", 0.5, "教训折叠成一行"),
        DegradeAction("lessons", "drop_all", 0.5, "教训全丢"),
    ),
    "attachments": (DegradeAction("attachments", "drop_all", 1.0, "附件内容全丢"),),
    "web": (DegradeAction("web", "drop_all", 1.0, "联网结果全丢"),),
    "skills": (DegradeAction("skills", "drop_all", 1.0, "技能提示全丢"),),
    "thinking": (DegradeAction("thinking", "drop_all", 1.0, "深度思考提示全丢"),),
}


# ---------------------------------------------------------------------------
# token 估算
# ---------------------------------------------------------------------------


def approx_tokens(text: str) -> int:
    """近似 token 数(「4 字符 ≈ 1 token」启发式)。

    与 ``lumen_services/agents/memory.py::_approx_tokens`` 同一套公式 ——
    那边的实现改为引用本函数,避免两份启发式各自漂移。

    刻意**不引 tiktoken**:多一个依赖,收益不抵(误差在 10~20%,
    对"判断上下文有没有爆"这个用途完全够用)。
    """
    if not text:
        return 0
    return max(1, len(str(text)) // 4)


# ---------------------------------------------------------------------------
# 账本
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContextSection:
    """上下文里的一段。

    Attributes:
        key: 段名(``CONTEXT_SECTIONS`` 之一)。
        chars: 字符数。
        approx_tokens: 近似 token 数。
        degradable: 是否允许被降级。
        degrade_order: 降级顺序,数字越小越先降;0 = 永不降级。
    """

    key: str
    chars: int
    approx_tokens: int
    degradable: bool
    degrade_order: int


@dataclass(frozen=True)
class ContextLedger:
    """一次请求的上下文账本。

    Attributes:
        sections: 各段计量(按 ``CONTEXT_SECTIONS`` 顺序)。
        budget_tokens: 本次请求的上下文预算(近似 token)。0 = 不判定。
        model_context_window: 模型的上下文窗口(近似 token)。0 = 未知。
    """

    sections: Tuple[ContextSection, ...]
    budget_tokens: int = 0
    model_context_window: int = 0

    @property
    def total_chars(self) -> int:
        return sum(s.chars for s in self.sections)

    @property
    def total_approx_tokens(self) -> int:
        return sum(s.approx_tokens for s in self.sections)

    @property
    def over_budget(self) -> bool:
        """是否超预算。预算未配置(0)时永远为 False —— 不猜。"""
        if self.budget_tokens <= 0:
            return False
        return self.total_approx_tokens > self.budget_tokens

    def section(self, key: str) -> Optional[ContextSection]:
        for s in self.sections:
            if s.key == key:
                return s
        return None

    def to_dict(self) -> Dict[str, Any]:
        """落库 / 上报用的字典形式(JSON 友好)。"""
        return {
            "total_chars": self.total_chars,
            "total_approx_tokens": self.total_approx_tokens,
            "budget_tokens": self.budget_tokens,
            "model_context_window": self.model_context_window,
            "over_budget": self.over_budget,
            "sections": [
                {
                    "key": s.key,
                    "chars": s.chars,
                    "approx_tokens": s.approx_tokens,
                    "degradable": s.degradable,
                    "degrade_order": s.degrade_order,
                }
                for s in self.sections
            ],
        }


def _tools_text(tools: Optional[Iterable[Any]]) -> str:
    """把工具定义序列化成一个字符串,用来估算它占多少上下文。

    工具的 schema 也会进 prompt —— 只算消息不算工具,预算会算低。
    """
    parts: List[str] = []
    for t in tools or ():
        schema = getattr(t, "schema", None)
        if isinstance(schema, dict):
            try:
                parts.append(json.dumps(schema, ensure_ascii=False, default=str))
                continue
            except Exception:  # noqa: BLE001
                pass
        if isinstance(t, dict):
            try:
                parts.append(json.dumps(t, ensure_ascii=False, default=str))
                continue
            except Exception:  # noqa: BLE001
                pass
        parts.append(str(t))
    return "\n".join(parts)


def _assemble_sections(
    char_counts: Mapping[str, int],
    *,
    tools_text: str = "",
    budget_tokens: int = 0,
    model_context_window: int = 0,
) -> ContextLedger:
    """把「段名 → 字符数」装配成账本(内部公共路径)。

    段按 ``CONTEXT_SECTIONS`` 的顺序排列;不在表里的段名按字母序追加在
    后面(不丢内容 —— 装配期发现的新段也要看得见)。
    """
    items: Dict[str, int] = {
        str(k): max(0, int(v or 0)) for k, v in char_counts.items()
    }
    if tools_text:
        items["tools"] = items.get("tools", 0) + len(tools_text)

    known = [k for k in CONTEXT_SECTIONS if k in items]
    extra = sorted(k for k in items if k not in CONTEXT_SECTIONS)

    sections: List[ContextSection] = []
    for key in known + extra:
        chars = items.get(key, 0)
        policy = SECTION_POLICIES.get(key, SectionPolicy(degradable=True, degrade_order=90))
        sections.append(
            ContextSection(
                key=key,
                chars=chars,
                # 与 ``approx_tokens(text)`` 同一套公式(字符数 / 4)——
                # 这里只有字符数,不再回头拼文本。
                approx_tokens=(chars // 4) if chars > 0 else 0,
                degradable=policy.degradable,
                degrade_order=policy.degrade_order,
            )
        )

    return ContextLedger(
        sections=tuple(sections),
        budget_tokens=int(budget_tokens or 0),
        model_context_window=int(model_context_window or 0),
    )


def build_ledger(
    segments: Mapping[str, str] | Iterable[Tuple[str, str]],
    *,
    tools: Optional[Iterable[Any]] = None,
    budget_tokens: int = 0,
    model_context_window: int = 0,
) -> ContextLedger:
    """按段装配一个上下文账本。

    Args:
        segments: 段名 → 文本。可以用 dict,也可以用 ``(key, text)`` 序列
            (同 key 出现多次时后者覆盖前者 —— 调用方自己合并)。
        tools: 绑给模型的工具(会被序列化后计入 ``tools`` 段)。
        budget_tokens: 本次请求的预算(近似 token),0 = 不判定。
        model_context_window: 模型上下文窗口(近似 token),0 = 未知。

    Returns:
        ``ContextLedger``。段按 ``CONTEXT_SECTIONS`` 的顺序排列;
        不在表里的段名按字母序追加在后面(不丢内容)。
    """
    items: Dict[str, str] = {}
    if isinstance(segments, Mapping):
        items.update({str(k): ("" if v is None else str(v)) for k, v in segments.items()})
    else:
        for key, text in segments:
            items[str(key)] = "" if text is None else str(text)

    char_counts = {k: len(v) for k, v in items.items()}
    return _assemble_sections(
        char_counts,
        tools_text=_tools_text(tools),
        budget_tokens=budget_tokens,
        model_context_window=model_context_window,
    )


def build_ledger_from_chars(
    char_counts: Mapping[str, int],
    *,
    tools: Optional[Iterable[Any]] = None,
    budget_tokens: int = 0,
    model_context_window: int = 0,
) -> ContextLedger:
    """按「段名 → 字符数」装配账本。

    装配期(``chat_features.prepare()``)已经在各段上打过标,记的是字符数
    —— 账本只需要字符数就能算 token,不必把整段文本再拿出来一遍。

    Args:
        char_counts: 段名 → 字符数。
        tools: 绑给模型的工具(会被序列化后计入 ``tools`` 段)。
        budget_tokens: 本次请求的预算(近似 token),0 = 不判定。
        model_context_window: 模型上下文窗口(近似 token),0 = 未知。

    Returns:
        ``ContextLedger``。
    """
    return _assemble_sections(
        char_counts,
        tools_text=_tools_text(tools),
        budget_tokens=budget_tokens,
        model_context_window=model_context_window,
    )


# ---------------------------------------------------------------------------
# 降级计划(只出计划,不执行)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DegradationStep:
    """降级计划里的一步。

    Attributes:
        section: 要降的段名。
        action: 动作名(见 ``SECTION_DEGRADE_ACTIONS``)。
        reclaim_tokens: 预计回收的 token 数。
    """

    section: str
    action: str
    reclaim_tokens: int


@dataclass(frozen=True)
class DegradationPlan:
    """超预算时的降级计划。

    Attributes:
        budget_tokens: 预算(近似 token)。
        total_approx_tokens: 当前总量(近似 token)。
        overage_tokens: 超出多少(近似 token)。
        steps: 按执行顺序排好的降级步骤。
    """

    budget_tokens: int
    total_approx_tokens: int
    overage_tokens: int
    steps: Tuple[DegradationStep, ...]

    @property
    def is_empty(self) -> bool:
        return not self.steps

    def to_dict(self) -> Dict[str, Any]:
        return {
            "budget_tokens": self.budget_tokens,
            "total_approx_tokens": self.total_approx_tokens,
            "overage_tokens": self.overage_tokens,
            "steps": [
                {
                    "section": s.section,
                    "action": s.action,
                    "reclaim_tokens": s.reclaim_tokens,
                }
                for s in self.steps
            ],
        }


def plan_degradation(ledger: ContextLedger) -> DegradationPlan:
    """算一份降级计划 —— **只出计划,不执行**。

    降级顺序走全局动作序列 ``DEGRADE_SEQUENCE``(交错式:先摘要历史,
    再降召回 / KB,再丢历史尾巴),而不是「一段降到底再换下一段」。
    ``core_memory`` / ``guardrail`` / ``current_message`` / ``tools``
    永远不动 —— 序列里压根没有它们。

    预算没配(``budget_tokens <= 0``)时返回空计划 —— 不猜预算。

    Args:
        ledger: ``build_ledger`` 的产物。

    Returns:
        ``DegradationPlan``。
    """
    total = ledger.total_approx_tokens
    budget = ledger.budget_tokens
    if budget <= 0:
        return DegradationPlan(budget, total, 0, ())

    overage = total - budget
    if overage <= 0:
        return DegradationPlan(budget, total, 0, ())

    tokens_by_section = {
        s.key: s.approx_tokens for s in ledger.sections if s.approx_tokens > 0
    }

    steps: List[DegradationStep] = []
    remaining = overage
    for action in DEGRADE_SEQUENCE:
        if remaining <= 0:
            break
        policy = SECTION_POLICIES.get(action.section)
        # 双重保险:序列里不该出现不可降级的段,但别只靠约定。
        if policy is not None and not policy.degradable:
            continue
        section_tokens = tokens_by_section.get(action.section, 0)
        if section_tokens <= 0:
            continue
        reclaim = min(int(section_tokens * action.reclaim_ratio), remaining)
        if reclaim <= 0:
            continue
        steps.append(
            DegradationStep(
                section=action.section, action=action.action, reclaim_tokens=reclaim
            )
        )
        remaining -= reclaim
    return DegradationPlan(budget, total, overage, tuple(steps))


# ---------------------------------------------------------------------------
# 观测桥接(本模块唯一有副作用的部分)
# ---------------------------------------------------------------------------


def observe_ledger(
    ledger: ContextLedger,
    *,
    patch_context: bool = True,
) -> Optional[Any]:
    """把账本记到 Prometheus,并(可选)挂到当前 LLM 调用上下文上。

    **这是本模块唯一做 IO 的地方** —— 上面那些全是纯函数。拆成两半是
    为了让「算账」和「报账」能分别被测:账本的计算不依赖 Prometheus,
    也不依赖 DB。

    Args:
        ledger: ``build_ledger`` / ``build_ledger_from_chars`` 的产物。
        patch_context: 是否把账本写进当前 ``LLMCallContext``(落库到
            ``llm_call_logs.context_ledger``)。

    Returns:
        ``patch_call_context`` 的 token(需要在收尾时 ``reset_call_context``),
        或 None(没有活动上下文 / 没要求 patch)。

    **绝不影响聊天** —— 观测失败只告警,不让它把对话带崩(H5:
    fail-to-degrade, never raise)。
    """
    from lumen_core.metrics import (
        lumen_context_over_budget_total,
        lumen_context_tokens_approx,
    )

    try:
        lumen_context_tokens_approx.labels(section="total").observe(
            ledger.total_approx_tokens
        )
        for sec in ledger.sections:
            if sec.approx_tokens <= 0:
                continue
            lumen_context_tokens_approx.labels(section=sec.key).observe(
                sec.approx_tokens
            )
        if ledger.over_budget:
            lumen_context_over_budget_total.inc()
    except Exception:  # noqa: BLE001
        logger.warning("上下文账本上报 Prometheus 失败; ignored", exc_info=True)

    if not patch_context:
        return None

    try:
        from lumen_core.llm_call_context import patch_call_context

        return patch_call_context(context_ledger=ledger.to_dict())
    except Exception:  # noqa: BLE001
        logger.warning("上下文账本写入调用上下文失败; ignored", exc_info=True)
        return None


def apply_ledger_to_span(ledger: ContextLedger, span: Any) -> None:
    """把账本写进 OTel span 的 attribute。

    维度(见 spec A.3)::

        context.total_tokens_approx
        context.section.<key>.tokens_approx
        context.over_budget

    **绝不抛异常** —— span 收尾失败不该把聊天带崩。
    """
    if span is None:
        return
    try:
        span.set_attribute(
            "context.total_tokens_approx", ledger.total_approx_tokens
        )
        span.set_attribute("context.over_budget", bool(ledger.over_budget))
        for sec in ledger.sections:
            span.set_attribute(
                f"context.section.{sec.key}.tokens_approx", sec.approx_tokens
            )
    except Exception:  # noqa: BLE001
        logger.warning("上下文账本写入 span 失败; ignored", exc_info=True)


__all__ = [
    "CONTEXT_SECTIONS",
    "DEGRADE_SEQUENCE",
    "ContextLedger",
    "ContextSection",
    "DegradationPlan",
    "DegradationStep",
    "DegradeAction",
    "SECTION_DEGRADE_ACTIONS",
    "SECTION_POLICIES",
    "SectionPolicy",
    "approx_tokens",
    "apply_ledger_to_span",
    "build_ledger",
    "build_ledger_from_chars",
    "observe_ledger",
    "plan_degradation",
]
