"""S5:上下文预算强制降级 —— 把 S0 的账本和降级计划真正落到 prompt 上。

**为什么需要它**(2026-12-18 虚拟上下文方案 S5):

S0 造了账本(知道一次请求的上下文多大、被谁占满),也造了降级计划
(``plan_degradation``),但**只出计划不执行** —— 当时是对的:执行会改
prompt,必须留个开关。

现在补上执行端。真实的风险是 R1(``/chat/stream`` 的历史消息**零截断**):
长会话必然膨胀,最后要么撞模型上下文窗口、要么被 provider 拒掉。
S5 的做法是**在装配 prompt 的最后一步**按预算把上下文压回去。

**执行策略**(与 spec §5.1 A.2 一致,顺序即价值损失从小到大):

1. ``history.summarize``      —— 历史压成一条摘要(脉络还在);
2. ``recalled_memory`` 5→3→1 —— 召回少取几条;
3. ``kb`` 3→2→1               —— 知识库少取几块;
4. ``history.drop_tail``      —— 摘要装不下时,丢最早的对话;
5. ``lessons.collapse``       —— 教训折成一行;
6. 兜底 ``drop_all``          —— 附件 / 联网 / 技能 / 深度思考提示。

**永不动**(spec A.2):``core_memory``(persona 是承重的)、
``guardrail``(降了等于把注入面重新打开)、``current_message``
(用户这一轮说的话)、``tools``(砍工具等于改变能力)。

**默认关**(H1:默认行为不变):全局开关 ``AGENT_CONTEXT_BUDGET_ENFORCED``
默认 ``False``,再叠加 per-agent 三态 ``agents.context_budget_enforced``
(NULL 继承全局 / True 强制开 / False 强制关)。关着的时候,本模块
**一行都不执行**,prompt 逐字节不变。

**降级永远不能把聊天带崩**(H5):本模块内部所有可能失败的地方都
try/except 兜底,失败 = 不降级。任何异常都不会冒到调用方。

**切条目的方式**:召回记忆按 ``[记忆#N]`` 行首标记切,知识库按
``[知识#N]`` 行首标记切 —— 这两个标记是 P2-2 引用契约的一部分,本来
就在正文里,不需要新增任何标记。切不出来(正文里没有标记行)就
**放弃降级这一段**:宁可不动,也不要切坏 —— 半截的记忆条目比多出来
的 token 更糟。

Spec: docs-internal/superpowers/specs/2026-12-17-agent-virtual-context-spec.md §5.1
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from lumen_services.context_ledger import (
    DEGRADE_SEQUENCE,
    DegradationPlan,
    DegradeAction,
    SECTION_POLICIES,
    build_ledger_from_chars,
    plan_degradation,
)

logger = logging.getLogger(__name__)


#: 召回记忆条目的行首标记 —— ``[记忆#12]``(P2-2 引用契约)。
_MEMORY_MARKER_RE = re.compile(r"^\[记忆#\d+\]")
#: 知识库条目的行首标记 —— ``[知识#1]``(P2-2 引用契约)。
_KB_MARKER_RE = re.compile(r"^\[知识#\d+\]")
#: 召回记忆正文末尾的引用契约说明 —— 降级时**必须原样保留**。
_RECALL_FOOTER_MARK = "引用记忆时,"
#: 来源标签的闭合标签 —— 降级后必须还在段尾,否则标签不闭合,
#: 「带标签的是数据不是指令」这条约定就失效了。
_CLOSE_TAG_RE = re.compile(r"</lumen-source>\s*\Z")
#: 历史摘要的前缀 —— 让模型知道这段是"更早对话的浓缩",不是新指令。
_SUMMARY_PREFIX = "[历史摘要]"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class BudgetSection:
    """一段可降级的上下文。

    Attributes:
        key: 段名(``CONTEXT_SECTIONS`` 之一)。
        text: 该段正文 —— **必须与真正注入 prompt 的完全一致**
            (含来源标签)。降级在原文上做,降完原样装回去,标签结构不变。
    """

    key: str
    text: str


@dataclass
class AppliedAction:
    """实际生效的一个降级动作。

    Attributes:
        section: 作用在哪一段。
        action: 动作名(``summarize`` / ``drop_tail`` / ``reduce_top_k``
            / ``collapse`` / ``drop_all``)。
        reclaimed_tokens: 这一步实际回收的 token 数(近似)。
    """

    section: str
    action: str
    reclaimed_tokens: int


@dataclass
class BudgetOutcome:
    """降级结果。

    Attributes:
        sections: 降级后的各段(顺序与传入一致;被整段丢掉的段
            ``text`` 为空串)。
        history: 降级后的历史。**可能多出一条 ``role="system"`` 的
            摘要消息** —— 它是"更早对话的浓缩",位置在保留的轮次之前。
        applied: 实际生效的动作(计划里没做成的不会出现在这里)。
        tokens_before: 降级前的总量(近似 token)。
        tokens_after: 降级后的总量(近似 token)。
        plan: 这次用的降级计划(S0 的 ``plan_degradation`` 产物)。
    """

    sections: List[BudgetSection]
    history: List[Dict[str, str]]
    applied: List[AppliedAction]
    tokens_before: int
    tokens_after: int
    plan: DegradationPlan

    @property
    def changed(self) -> bool:
        """本轮是否真的降过。"""
        return bool(self.applied)

    @property
    def reclaimed_tokens(self) -> int:
        return max(0, self.tokens_before - self.tokens_after)

    def to_dict(self) -> Dict[str, Any]:
        """落库 / 上报用的字典形式(JSON 友好)。"""
        return {
            "tokens_before": self.tokens_before,
            "tokens_after": self.tokens_after,
            "reclaimed_tokens": self.reclaimed_tokens,
            "steps": [
                {
                    "section": a.section,
                    "action": a.action,
                    "reclaimed_tokens": a.reclaimed_tokens,
                }
                for a in self.applied
            ],
        }


# ---------------------------------------------------------------------------
# 切分
# ---------------------------------------------------------------------------


@dataclass
class _ItemSplit:
    """一段正文按条目切开后的三段。

    Attributes:
        prefix: 头部(来源标签开口 + 抬头 + 抬头后的空行)。
        items: 条目正文(每条至少一行)。
        suffix: 尾部(尾部空白 + 引用契约说明)。
        tail: 收尾标签(``</lumen-source>``)。
    """

    prefix: str
    items: List[str]
    suffix: str
    tail: str

    def render(self, items: Sequence[str]) -> str:
        """按给定的条目重新拼回整段正文(与原文逐字节同构)。"""
        if not items:
            return ""
        return self.prefix + "\n" + "\n".join(items) + self.suffix + self.tail


def _peel_tail(text: str) -> Tuple[str, str]:
    """把段尾的闭合标签摘出来(降级后必须还在)。"""
    m = _CLOSE_TAG_RE.search(text)
    if not m:
        return text, ""
    return text[: m.start()], text[m.start():]


def _split_items(
    text: str,
    marker: "re.Pattern[str]",
    *,
    footer_mark: str = "",
) -> Optional[_ItemSplit]:
    """按行首标记把一段正文切成「头 + 条目 + 尾」。

    Args:
        text: 段落正文。
        marker: 条目行首标记的正则。
        footer_mark: 段尾固定说明的起始标记(召回记忆的引用契约说明)。
            命中时它被算作 ``suffix`` 而不是条目 —— 降级不能把它删掉,
            否则模型不知道要标引用号。

    Returns:
        ``_ItemSplit``;**切不出来时返回 ``None`` —— 调用方据此放弃
        降级这一段(宁可不动,也不要切坏)。
    """
    body, tail = _peel_tail(text)

    suffix = ""
    if footer_mark:
        fidx = body.find(footer_mark)
        if fidx >= 0:
            suffix = body[fidx:]
            body = body[:fidx]

    core = body.rstrip()
    # 尾部空白跟着 suffix 走 —— 否则条目被砍掉后,段尾会和最后一条
    # 条目粘在一起。
    suffix = body[len(core):] + suffix
    body = core

    lines = body.split("\n")
    starts = [i for i, ln in enumerate(lines) if marker.match(ln)]
    if not starts:
        return None
    prefix = "\n".join(lines[: starts[0]])
    bounds = starts + [len(lines)]
    items = ["\n".join(lines[a:b]) for a, b in zip(starts, bounds[1:])]
    return _ItemSplit(prefix=prefix, items=items, suffix=suffix, tail=tail)


# ---------------------------------------------------------------------------
# 开关解析
# ---------------------------------------------------------------------------


def resolve_enforcement(agent: Any, *, global_enabled: bool) -> bool:
    """解析「这次请求要不要真的降级」。

    per-agent 是**三态**(``agents.context_budget_enforced``):

    - ``None``  —— 继承全局开关;
    - ``True``  —— 这个 agent 强制开(哪怕全局关着);
    - ``False`` —— 这个 agent 强制关(哪怕全局开着)。

    存量行全是 ``NULL``,所以默认行为跟 S5 之前**逐字节相同**(H1)。

    Args:
        agent: ``Agent`` ORM 对象(或 None)。
        global_enabled: 全局开关 ``AGENT_CONTEXT_BUDGET_ENFORCED``。

    Returns:
        本次请求是否执行降级。
    """
    if agent is None:
        return bool(global_enabled)
    value = getattr(agent, "context_budget_enforced", None)
    if value is None:
        return bool(global_enabled)
    return bool(value)


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------


def _find_section(work: Sequence[BudgetSection], key: str) -> Optional[BudgetSection]:
    """找一段(可降级的)。

    策略表里标了不可降级的段(``core_memory`` / ``guardrail`` /
    ``current_message`` / ``tools``)直接返回 None —— **双重保险**:
    降级序列里本来就没有它们,但别只靠约定(spec A.2「永不动」)。
    """
    policy = SECTION_POLICIES.get(key)
    if policy is not None and not policy.degradable:
        return None
    for sec in work:
        if sec.key == key:
            return sec
    return None


def _char_counts(
    work: Sequence[BudgetSection],
    hist: Sequence[Mapping[str, str]],
    extra: Optional[Mapping[str, int]],
    *,
    has_tools: bool,
) -> Dict[str, int]:
    """算「段名 → 字符数」。

    可降级段用**当前**正文(降级会改),历史用当前历史;不可降级的段
    (``core_memory`` / ``guardrail`` / ``current_message``)从
    ``extra`` 里拿 —— 它们照样占预算,账本必须算上。
    """
    counts: Dict[str, int] = {s.key: len(s.text) for s in work}
    counts["history"] = sum(len(h.get("content") or "") for h in hist)
    for raw_key, raw_val in (extra or {}).items():
        key = str(raw_key)
        if key == "history":
            continue
        # 工具段由 ``build_ledger_from_chars(tools=...)`` 统一算,别重复计。
        if key == "tools" and has_tools:
            continue
        counts[key] = max(0, int(raw_val or 0))
    return counts


def _current_tokens(
    work: Sequence[BudgetSection],
    hist: Sequence[Mapping[str, str]],
    extra: Optional[Mapping[str, int]],
    tools: Optional[Iterable[Any]],
    budget_tokens: int,
) -> int:
    """当前上下文的总量(近似 token)。"""
    counts = _char_counts(work, hist, extra, has_tools=tools is not None)
    ledger = build_ledger_from_chars(
        counts, tools=tools, budget_tokens=budget_tokens
    )
    return ledger.total_approx_tokens


def _resolve_action_stream(plan: DegradationPlan) -> List[DegradeAction]:
    """把降级计划映射回全局动作序列,再补上兜底动作。

    计划里的步骤是全局序列 ``DEGRADE_SEQUENCE`` 的子集(``plan_degradation``
    就是按序列顺序挑的)。执行时**先按计划走**;计划不够用(估算偏差)
    再把序列里没用过的动作接上 —— 宁可多降一档,也不要留着超预算的
    prompt 送进模型。

    序列里同一个 ``(section, action)`` 可能出现多次(``recalled_memory``
    的 top_k 5→3→1 是两步),所以按**下标**去重,不按名字。
    """
    seq = list(DEGRADE_SEQUENCE)
    used: set[int] = set()
    stream: List[DegradeAction] = []
    for step in plan.steps:
        for idx, action in enumerate(seq):
            if idx in used:
                continue
            if action.section == step.section and action.action == step.action:
                used.add(idx)
                stream.append(action)
                break
    for idx, action in enumerate(seq):
        if idx not in used:
            stream.append(action)
    return stream


def _deterministic_summary(messages: Sequence[Mapping[str, str]]) -> str:
    """确定性的历史摘要 —— 每条取前 120 字的预览。

    **刻意不用 LLM**:降级发生在请求的关键路径上,再插一次模型调用
    会把延迟、成本、失败率都翻倍。确定性摘要已经能把历史压掉 90%,
    而「脉络还在」这个目标它满足得了。
    """
    role_labels = {"user": "用户", "assistant": "助手", "system": "系统"}
    snippets: List[str] = []
    for m in messages:
        preview = (m.get("content") or "").strip().replace("\n", " ")
        if len(preview) > 120:
            preview = preview[:117] + "..."
        role = role_labels.get(str(m.get("role") or ""), str(m.get("role") or ""))
        snippets.append(f"{role}:{preview}")
    body = " | ".join(snippets)
    if len(body) > 600:
        body = body[:597] + "..."
    return f"{_SUMMARY_PREFIX} {body}"


def _summarize_history(
    action: DegradeAction,
    hist: List[Dict[str, str]],
    summarizer: Optional[Callable[[List[Dict[str, str]]], str]],
) -> bool:
    """把历史压成「一条摘要 + 保留最近几轮」。

    保留的是**最近**的轮次(对话的当前脉络最要紧),摘要覆盖更早的部分。
    摘要消息的 role 是 ``system`` —— 它是"更早对话的浓缩",不是用户
    说的话;调用方负责把它放到 system 段里。
    """
    if len(hist) < 2:
        return False
    total = sum(len(h.get("content") or "") for h in hist)
    target = max(1, int(total * (1 - action.reclaim_ratio)))

    keep: List[Dict[str, str]] = []
    used = 0
    for m in reversed(hist):
        size = len(m.get("content") or "")
        if keep and used + size > target:
            break
        keep.append(m)
        used += size
    keep.reverse()
    older = hist[: len(hist) - len(keep)]
    if not older:
        return False

    text = ""
    if summarizer is not None:
        try:
            text = str(summarizer([dict(m) for m in older]) or "").strip()
        except Exception:  # noqa: BLE001
            logger.warning("历史摘要器失败,退回确定性摘要", exc_info=True)
            text = ""
    if not text:
        text = _deterministic_summary(older)

    hist[:] = [{"role": "system", "content": text}, *keep]
    return True


def _drop_history_tail(action: DegradeAction, hist: List[Dict[str, str]]) -> bool:
    """丢历史 —— 丢的是**最早**的几轮。

    「尾部」在这里指对话时间轴的尾端(最久远的那几轮),不是最新那几轮:
    最新那几轮是当前话题的上下文,丢了等于答非所问。
    """
    if len(hist) < 2:
        return False
    total = sum(len(h.get("content") or "") for h in hist)
    target = max(1, int(total * (1 - action.reclaim_ratio)))

    kept = list(hist)
    used = total
    drop: set[int] = set()
    for idx, m in enumerate(kept):
        if used <= target:
            break
        # 摘要(system 角色)是「更早对话的浓缩」,比原始轮次划算 ——
        # 原始轮次丢光了还超预算,才轮到丢摘要。
        if m.get("role") == "system" and any(
            other.get("role") != "system" for other in kept[idx + 1 :]
        ):
            continue
        drop.add(idx)
        used -= len(m.get("content") or "")
    if not drop:
        return False
    hist[:] = [m for i, m in enumerate(kept) if i not in drop]
    return True


def _reduce_top_k(action: DegradeAction, work: List[BudgetSection]) -> bool:
    """召回记忆 / 知识库:按条目数递减(top_k 5→3→1、chunk 3→2→1)。

    保留**最前面**的条目 —— 检索结果已经按分数排好序,前面的更相关。
    """
    sec = _find_section(work, action.section)
    if sec is None or not sec.text:
        return False
    if action.section == "kb":
        marker = _KB_MARKER_RE
        footer = ""
    else:
        marker = _MEMORY_MARKER_RE
        footer = _RECALL_FOOTER_MARK
    split = _split_items(sec.text, marker, footer_mark=footer)
    if split is None or len(split.items) <= 1:
        return False
    keep = max(1, int(len(split.items) * (1 - action.reclaim_ratio)))
    if keep >= len(split.items):
        return False
    sec.text = split.render(split.items[:keep])
    return True


def _collapse_section(action: DegradeAction, work: List[BudgetSection]) -> bool:
    """教训:折成一行(保留抬头 + 一条「已折叠 N 条」)。"""
    sec = _find_section(work, action.section)
    if sec is None or not sec.text:
        return False
    body, tail = _peel_tail(sec.text)
    core = body.rstrip()
    ws = body[len(core):]
    lines = core.split("\n")
    idx = [i for i, ln in enumerate(lines) if ln.lstrip().startswith("- ")]
    if len(idx) <= 1:
        return False
    head = lines[: idx[0]]
    collapsed = head + [f"- (已折叠 {len(idx)} 条教训)"]
    sec.text = "\n".join(collapsed) + ws + tail
    return True


def _drop_section(action: DegradeAction, work: List[BudgetSection]) -> bool:
    """整段丢掉(附件 / 联网结果 / 技能 / 深度思考提示)。"""
    sec = _find_section(work, action.section)
    if sec is None or not sec.text:
        return False
    sec.text = ""
    return True


def _apply_action(
    action: DegradeAction,
    work: List[BudgetSection],
    hist: List[Dict[str, str]],
    summarizer: Optional[Callable[[List[Dict[str, str]]], str]],
) -> bool:
    """执行一个降级动作;返回**是否真的降了**(没降成返回 False)。"""
    if action.action == "summarize":
        return _summarize_history(action, hist, summarizer)
    if action.action == "drop_tail":
        return _drop_history_tail(action, hist)
    if action.action == "reduce_top_k":
        return _reduce_top_k(action, work)
    if action.action == "collapse":
        return _collapse_section(action, work)
    if action.action == "drop_all":
        return _drop_section(action, work)
    return False


def enforce_context_budget(
    *,
    sections: Sequence[BudgetSection],
    history: Sequence[Mapping[str, Any]] = (),
    budget_tokens: int = 0,
    extra_char_counts: Optional[Mapping[str, int]] = None,
    tools: Optional[Iterable[Any]] = None,
    summarizer: Optional[Callable[[List[Dict[str, str]]], str]] = None,
) -> BudgetOutcome:
    """按预算降级上下文 —— **S5 的执行入口**。

    Args:
        sections: 可降级的各段。正文必须与真正注入 prompt 的一致
            (含来源标签),否则降完装回去会对不上。
        history: 会话历史(``{"role","content"}`` 序列)。
        budget_tokens: 上下文预算(近似 token)。``0`` = 不设预算 →
            不判定、不降级(不猜预算)。
        extra_char_counts: **不可降级**各段的字符数
            (``core_memory`` / ``guardrail`` / ``current_message``)——
            它们照样占预算,账本必须算上,否则会低估超支量。
        tools: 绑给模型的工具(序列化后计入 ``tools`` 段)。
        summarizer: 历史摘要器(可选)。默认用确定性摘要 —— 降级
            发生在请求关键路径上,不能再插一次 LLM 调用。

    Returns:
        ``BudgetOutcome``。**不抛异常**(H5):任何失败都退化成
        "本轮不降级",返回未改动的结果。
    """
    work = [BudgetSection(key=s.key, text=s.text) for s in sections]
    hist: List[Dict[str, str]] = [
        {
            "role": str(h.get("role") or "user"),
            "content": str(h.get("content") or ""),
        }
        for h in history
    ]

    counts = _char_counts(work, hist, extra_char_counts, has_tools=tools is not None)
    ledger = build_ledger_from_chars(
        counts, tools=tools, budget_tokens=budget_tokens
    )
    tokens_before = ledger.total_approx_tokens
    plan = plan_degradation(ledger)
    if plan.is_empty:
        return BudgetOutcome(work, hist, [], tokens_before, tokens_before, plan)

    # 快照 —— 万一执行到一半炸了,要能原样退回去(不能半降半留)。
    snapshot_sections = [s.text for s in work]
    snapshot_hist = [dict(h) for h in hist]

    applied: List[AppliedAction] = []
    try:
        for action in _resolve_action_stream(plan):
            before = _current_tokens(
                work, hist, extra_char_counts, tools, budget_tokens
            )
            if before <= budget_tokens:
                break
            try:
                changed = _apply_action(action, work, hist, summarizer)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "降级动作失败 section=%s action=%s; ignored",
                    action.section,
                    action.action,
                    exc_info=True,
                )
                continue
            if not changed:
                continue
            after = _current_tokens(
                work, hist, extra_char_counts, tools, budget_tokens
            )
            applied.append(
                AppliedAction(
                    section=action.section,
                    action=action.action,
                    reclaimed_tokens=max(0, before - after),
                )
            )
    except Exception:  # noqa: BLE001
        logger.warning(
            "上下文降级执行失败,本轮不降级(降级是增强,不是聊天的前提)",
            exc_info=True,
        )
        for sec, text in zip(work, snapshot_sections):
            sec.text = text
        hist[:] = snapshot_hist
        return BudgetOutcome(work, hist, [], tokens_before, tokens_before, plan)

    tokens_after = _current_tokens(
        work, hist, extra_char_counts, tools, budget_tokens
    )
    return BudgetOutcome(work, hist, applied, tokens_before, tokens_after, plan)


# ---------------------------------------------------------------------------
# 引用清单裁剪
# ---------------------------------------------------------------------------


def filter_citations_by_text(
    citations: Sequence[Mapping[str, Any]],
    texts: Sequence[str],
) -> List[Dict[str, Any]]:
    """只保留正文里**还留着**的角标。

    降级会砍掉一部分召回记忆 / KB 片段,它们的引用号也跟着从正文里
    消失了。引用清单必须跟着裁 —— 否则模型可以引用一个**它从没见过
    的**片段(幻觉出 ``[知识#3]``,前端点开却是真的),那是引用契约的
    漏洞,不是"多给点信息"。

    Args:
        citations: 引用清单(``citation_id`` 是正文里出现的那个标记,
            如 ``记忆#12``)。
        texts: 最终注入 prompt 的全部正文。

    Returns:
        裁剪后的引用清单(顺序不变)。
    """
    blob = "\n".join(str(t or "") for t in texts)
    kept: List[Dict[str, Any]] = []
    for c in citations:
        cid = str(c.get("citation_id") or "")
        if not cid or f"[{cid}]" in blob:
            kept.append(dict(c))
    return kept


def filter_memory_citations_by_text(
    citations: Sequence[Mapping[str, Any]],
    texts: Sequence[str],
) -> List[Dict[str, Any]]:
    """裁剪记忆引用(``memory_citations`` 的形状:带 ``block_id``)。

    统一引用清单(``citations``)用的是 ``citation_id``,记忆引用清单
    (``memory_citations``)用的是 ``block_id`` —— 角标都是
    ``[记忆#<block_id>]``,但字段名不一样,所以要单独一个函数。
    """
    blob = "\n".join(str(t or "") for t in texts)
    kept: List[Dict[str, Any]] = []
    for c in citations:
        block_id = c.get("block_id")
        if block_id is None or f"[记忆#{block_id}]" in blob:
            kept.append(dict(c))
    return kept


# ---------------------------------------------------------------------------
# 观测
# ---------------------------------------------------------------------------


def observe_degradation(outcome: BudgetOutcome) -> None:
    """把实际执行的降级上报 Prometheus。

    **只观测** —— 上报失败只告警,不让它把聊天带崩(H5)。
    """
    from lumen_core.metrics import (
        lumen_context_degradation_total,
        lumen_context_degraded_tokens,
    )

    try:
        for action in outcome.applied:
            lumen_context_degradation_total.labels(
                section=action.section, action=action.action
            ).inc()
        lumen_context_degraded_tokens.observe(outcome.reclaimed_tokens)
    except Exception:  # noqa: BLE001
        logger.warning("上下文降级上报 Prometheus 失败; ignored", exc_info=True)


__all__ = [
    "AppliedAction",
    "BudgetOutcome",
    "BudgetSection",
    "enforce_context_budget",
    "filter_citations_by_text",
    "filter_memory_citations_by_text",
    "observe_degradation",
    "resolve_enforcement",
]
