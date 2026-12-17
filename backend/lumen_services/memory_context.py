"""P2-1b: 记忆读路径 —— 把分层记忆装配进 LLM 上下文。

课程依据(phase 14 lesson 07 / 08 / 09):

- **lesson 08 —— 分层注入**。core(常驻)和 recall / archival(可检索)走
  **两条不同的注入路径**,信任级别不一样:

  - core 是租户配置的 persona / 任务约束,信任级别等同 agent 自己的
    system prompt,所以**不打 source tag**。要是给它打上
    ``retrieved_memory`` 标签,P1-4 的来源约定会把它降级成"数据不是指令",
    persona 就形同虚设了。
  - recall / archival 是从对话沉淀下来的事实,可能来自用户说过的话,
    也可能被人投毒,所以打 ``retrieved_memory`` 标签(和附件 / 联网结果
    同级),让模型知道那是参考资料。

- **lesson 07 —— 引用契约**。检索必须返回 record id,模型回答要能引用它。
  这里给每条召回结果编一个 ``[记忆#<block_id>]`` 引用号,并在注入的
  提示里明确要求模型带上这个号,前端据此溯源。

- **lesson 09 —— scope 隔离**。每次检索都带显式的 ``(scope, scope_key)``,
  没有"搜全部作用域"的入口。这里一次可以读多个作用域
  (agent / user / session),但**每一个都是显式过滤过的** —— 课程说的
  scope 泄漏是"没有显式过滤",不是"不能同时读多个作用域"。

本模块**不调 LLM**:装配是确定性的(lesson 38:判定与执行分离)。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy.orm import Session

from lumen_schemas import citations as citations_schema
from lumen_core.config import settings
from lumen_services.memory_blocks import (
    DEFAULT_RECALL_KEEP,
    DEFAULT_TOP_K,
    MemoryBlockStore,
    MemoryHit,
)
from lumen_models.memory_block import MemoryBlockType, MemoryScope
from lumen_services.memory_health import (
    MemoryHealthSnapshot,
    observe_memory_health,
    summarize_memory_health,
)
from lumen_services.memory_hygiene import SOURCE_AGENT, SOURCE_USER

logger = logging.getLogger(__name__)


#: 常驻记忆块的抬头。
CORE_MEMORY_HEADER = "【长期记忆】"

#: 召回记忆块的抬头。
RETRIEVED_MEMORY_HEADER = "【相关记忆】"

#: 注入文本里引用号的格式 —— ``[记忆#12]``。
CITATION_PREFIX = "记忆#"

#: 单条召回内容注入时的最大字符数 —— 超了截断加省略号。
#:
#: recall 层存的是原始对话轮次,可能很长;整段塞进 prompt 会撑爆上下文。
#: 500 字足够模型判断"这条相不相关"。
MAX_SNIPPET_CHARS = 500

#: 召回块整体的注入预算(字符)—— 超过就停,后面不再注入。
#:
#: top_k=5 × 500 字 = 2500 字,加上抬头还在预算内;这个上限是兜底,
#: 防止将来把 top_k 调大时无声地把 prompt 撑爆。
MAX_TOTAL_CHARS = 4000

#: 引用清单里每条记忆带的原文摘要长度(字符)—— P2-2 前端溯源用。
#:
#: 比注入的 snippet 短:引用清单会进 assistant message 的 msg_metadata,
#: 要跟着消息一直存着,不能太胖。
CITATION_SNIPPET_CHARS = citations_schema.CITATION_SNIPPET_CHARS


@dataclass
class MemoryContext:
    """本轮要注入上下文的记忆。

    Attributes:
        core_text: 常驻记忆(core 层)的正文,已渲染。没有则空串。
        retrieved_text: 召回记忆(recall / archival)的正文,已渲染,
            每行带 ``[记忆#<block_id>]`` 引用号。没有则空串。
        citation_ids: 召回结果的 block id 列表(引用契约)。
        citations: 召回结果的明细(block id / 标签 / 分数 / 作用域),
            供前端溯源与审计。
        health: 本轮记忆的健康快照(S3)—— 召回命中率 / 腐化率 / 冲突率,
            见 ``lumen_services/memory_health.py``。**只观测**。
    """

    core_text: str = ""
    retrieved_text: str = ""
    citation_ids: List[int] = field(default_factory=list)
    citations: List[Dict[str, Any]] = field(default_factory=list)
    health: MemoryHealthSnapshot = field(default_factory=MemoryHealthSnapshot)

    @property
    def has_core(self) -> bool:
        """有没有常驻记忆。"""
        return bool(self.core_text)

    @property
    def has_retrieved(self) -> bool:
        """有没有召回记忆。"""
        return bool(self.retrieved_text)

    @property
    def is_empty(self) -> bool:
        """本轮没有任何记忆可注入。"""
        return not self.core_text and not self.retrieved_text


def render_core_blocks(blocks: Sequence[Any]) -> str:
    """渲染常驻记忆块。

    每个块一行,``[<label>] <content>`` —— 保留 label 是为了让模型知道
    这条约束是哪一类的(``persona`` / ``human`` / ``task``)。

    Args:
        blocks: ``MemoryBlockView`` 序列。

    Returns:
        渲染好的正文;没有块时返回空串。
    """
    lines = [
        f"[{b.label}] {b.content}".rstrip()
        for b in blocks
        if b is not None and getattr(b, "content", None)
    ]
    if not lines:
        return ""
    return (
        f"{CORE_MEMORY_HEADER}\n"
        "以下是这个智能体的常驻记忆,始终有效,优先于本轮对话之外的假设。\n\n"
        + "\n".join(lines)
    )


def render_retrieved_blocks(hits: Sequence[MemoryHit]) -> str:
    """渲染召回记忆块(带引用号)。

    每行格式 ``[记忆#<block_id>] <content>`` —— ``block_id`` 就是引用
    契约里模型要引用的那个号。

    两条预算护栏(防止把 prompt 撑爆):

    - 单条内容最多 ``MAX_SNIPPET_CHARS`` 字符,超出截断加省略号;
    - 整体最多 ``MAX_TOTAL_CHARS`` 字符,超了后面的不再注入。

    Args:
        hits: ``MemoryHit`` 序列(已按分数排好序)。

    Returns:
        渲染好的正文;没有命中时返回空串。
    """
    lines: List[str] = []
    used = 0
    for h in hits:
        if h is None or not getattr(h.block, "content", None):
            continue
        content = h.block.content
        if len(content) > MAX_SNIPPET_CHARS:
            content = content[:MAX_SNIPPET_CHARS] + "…"
        line = f"[{CITATION_PREFIX}{h.block_id}] {content}".rstrip()
        if used + len(line) > MAX_TOTAL_CHARS:
            break
        lines.append(line)
        used += len(line)
    if not lines:
        return ""
    return (
        f"{RETRIEVED_MEMORY_HEADER}\n"
        "以下记忆与当前问题相关,仅作参考:\n\n"
        + "\n".join(lines)
        + f"\n\n引用记忆时,请在回答里标注对应编号(例如 [{CITATION_PREFIX}12]),"
        "便于溯源。"
    )


def build_memory_context(
    db: Session,
    *,
    tenant_id: int,
    scopes: Sequence[Tuple[str, str]],
    query: str = "",
    top_k: int = DEFAULT_TOP_K,
    store: Optional[MemoryBlockStore] = None,
) -> MemoryContext:
    """按显式作用域装配本轮的记忆上下文。

    每个作用域都**显式**给 ``(scope, scope_key)`` —— 没有"搜全部"的入口
    (lesson 09 hard reject:跨 scope 检索没有显式过滤 = scope 泄漏事故)。

    Args:
        db: 数据库会话。
        tenant_id: 租户 id(所有读写都按它隔离)。
        scopes: ``(scope, scope_key)`` 序列,例如
            ``[("agent", "3"), ("user", "17")]``。
        query: 本轮提问 —— 用于召回层的相关性打分。
        top_k: 召回条数上限(**跨作用域共享**这个预算)。
        store: 存储服务(测试可注入假实现)。

    Returns:
        ``MemoryContext`` —— 没有任何记忆时各字段为空。
    """
    if not scopes:
        return MemoryContext()

    memory_store = store or MemoryBlockStore()

    core_blocks: List[Any] = []
    scored: List[Tuple[float, int, str, MemoryHit]] = []
    # S3:实际发起过召回的作用域数 —— 用来判断"本轮算不算一次召回请求"。
    searched_scopes = 0

    for scope, scope_key in scopes:
        if not scope_key:
            continue
        key = str(scope_key)
        searched_scopes += 1
        # 读常驻层 —— 每个作用域各读一次,失败不阻塞其它作用域。
        try:
            core_blocks.extend(
                memory_store.read_core(
                    db, tenant_id=tenant_id, scope=scope, scope_key=key
                )
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "读取常驻记忆失败 scope=%s scope_key=%s: %s", scope, key, e
            )
        # 召回层 —— 每个作用域先各取 top_k,再跨作用域统一排序截断。
        try:
            hits = memory_store.search(
                db,
                tenant_id=tenant_id,
                scope=scope,
                scope_key=key,
                query=query,
                top_k=top_k,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "召回记忆失败 scope=%s scope_key=%s: %s", scope, key, e
            )
            continue
        for hit in hits:
            scored.append((hit.score, hit.block_id, scope, hit))

    # 跨作用域统一排序:分数降序,同分按 block id 升序(确定性)。
    scored.sort(key=lambda item: (-item[0], item[1]))
    selected = scored[: max(0, top_k)]

    citations: List[Dict[str, Any]] = []
    for score, block_id, scope, hit in selected:
        snippet = (getattr(hit.block, "content", "") or "")[:CITATION_SNIPPET_CHARS]
        citations.append(
            {
                "block_id": block_id,
                "label": hit.block.label,
                "scope": scope,
                "score": round(float(score), 4),
                # P2-2:前端溯源要看到原文片段,不能只有一个 id。
                "snippet": snippet,
            }
        )

    # S3(2026-12-17 记忆健康):算一份快照并上报。
    #
    # **只观测**:不裁剪、不重写、不拦截任何记忆,也不动 prompt。
    # 口径(spec §5.3 C-3):
    #   recall_hit_rate = 召回条数 / 召回请求数
    #   rot_ratio       = 召回结果里陈旧的比例
    #   conflict_rate   = 常驻槽位里被改写过的比例
    #
    # 快照在这里就算好了 —— 上面已经把常驻块和召回结果都拿到手了,
    # **不需要额外的 DB 查询**。
    health = MemoryHealthSnapshot()
    if settings.AGENT_MEMORY_HEALTH_ENABLED:
        try:
            health = summarize_memory_health(
                core_blocks=core_blocks,
                hits=[item[3] for item in selected],
                recall_attempted=searched_scopes > 0,
            )
            observe_memory_health(health)
        except Exception:  # noqa: BLE001
            # H5:观测失败不该把这一轮的记忆带崩。
            logger.warning("记忆健康快照计算失败; ignored", exc_info=True)

    return MemoryContext(
        core_text=render_core_blocks(core_blocks),
        retrieved_text=render_retrieved_blocks([item[3] for item in selected]),
        citation_ids=[item[1] for item in selected],
        citations=citations,
        health=health,
    )


def record_turn(
    db: Session,
    *,
    tenant_id: int,
    conversation_id: int,
    turn_id: Optional[Any],
    role: str,
    content: str,
    store: Optional[MemoryBlockStore] = None,
    keep: int = DEFAULT_RECALL_KEEP,
) -> Optional[int]:
    """把一轮对话写进 recall 层(session 作用域)—— **raw write**。

    课程 lesson 08:主 agent 只做**原始写**,总结 / 失效 / 巩固一律后置到
    sleep-time。所以这里**不调 LLM、不做提炼**,原样存下来。

    写 recall 而不是 archival:lesson 08 给 recall 的定义就是"会话历史
    派生,可检索,不常驻";archival 是"任意事实,长期保留",那需要提炼 ——
    属于后续(sleep-time 巩固 / P2-3 反思记忆)。

    写完顺手裁一下:raw write 层是可再生的,超量就删最老的
    (``prune`` 只删 raw 层,archival 的沉淀事实不碰)。

    Args:
        db: 数据库会话。
        tenant_id: 租户 id。
        conversation_id: 会话 id(session 作用域的 key)。
        turn_id: 轮次标识(一般是消息 id)—— 引用契约里的来源引用。
        role: ``user`` / ``assistant``。
        content: 这一轮的内容。
        store: 存储服务(测试可注入)。
        keep: 每个会话保留多少条 recall。

    Returns:
        新写入的 block id;内容为空或写失败返回 ``None``。
    """
    text = (content or "").strip()
    if not text:
        return None

    memory_store = store or MemoryBlockStore()
    label = "assistant_turn" if role == "assistant" else "user_turn"
    # S2:``source`` 规范化成「写入者身份」—— 用户说的话记 ``user``,
    # 模型自己说的记 ``agent``。旧值是笼统的 "chat"(分不清是谁说的),
    # 已经不能回答"这条记忆是谁写的"这个问题了。
    source = SOURCE_USER if role == "user" else SOURCE_AGENT
    try:
        block = memory_store.append(
            db,
            tenant_id=tenant_id,
            scope=MemoryScope.SESSION,
            scope_key=str(conversation_id),
            block_type=MemoryBlockType.RECALL,
            label=label,
            content=text,
            source=source,
            session_id=str(conversation_id),
            turn_id=str(turn_id) if turn_id is not None else None,
        )
        memory_store.prune(
            db,
            tenant_id=tenant_id,
            scope=MemoryScope.SESSION,
            scope_key=str(conversation_id),
            keep=keep,
        )
        return block.id
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "写入会话记忆失败 conversation_id=%s role=%s: %s",
            conversation_id,
            role,
            e,
        )
        return None


__all__ = [
    "CITATION_PREFIX",
    "CORE_MEMORY_HEADER",
    "MAX_SNIPPET_CHARS",
    "MAX_TOTAL_CHARS",
    "MemoryContext",
    "RETRIEVED_MEMORY_HEADER",
    "build_memory_context",
    "record_turn",
    "render_core_blocks",
    "render_retrieved_blocks",
]
