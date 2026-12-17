"""P2-1: 分层记忆存储服务 —— ``MemoryBlockStore``。

课程依据(phase 14):

- **Lesson 07 / 08** —— 三层记忆(core 常驻 / recall 可检索 / archival 可检索),
  core 块每次写都 version bump 并留旧值。
- **Lesson 09 scope 隔离** —— **hard reject**:跨 scope 检索如果没有显式
  ``scope=`` 过滤,就是 scope 泄漏(合规 / 隐私事故)。所以本模块的每一个
  读接口都**必须**同时给 ``scope`` + ``scope_key``,没有"搜全部"的入口。
- **Lesson 09 打分** —— ``score = w_relevance * relevance +
  w_importance * importance + w_recency * recency``。权重按产品调,这里用
  课程给的默认值(0.6 / 0.2 / 0.2,recency 半衰期 1 天)。
- **Lesson 09 "矛盾时 invalidate 不 delete"** —— 失效走
  ``invalidate()``,行留着可审计;``delete()`` 只给 consolidation 钩子用。
- **Lesson 38 判定与执行分离** —— **打分与过滤全是确定性的**,不调 LLM。
  LLM 只该出现在"生成记忆"那一侧(抽取器 / sleep-time 巩固),不在检索侧。

刻意不做的事:

- 不做向量检索 —— v1 用确定性的词项打分。课程 lesson 07 的参考实现本身
  就是 BM25-ish 的关键词检索,向量侧车留给后续(P2-1c)。
- 不做 sleep-time 巩固 —— lesson 08 说主 agent 只做原始写,总结 / 失效一律
  后置。v1 只留 ``list_since`` / ``delete`` 两个钩子,不实现巩固逻辑。
- 不提供"清空 core"的接口 —— lesson 07 hard reject:core 是承重的,清空是
  foot-gun,只支持 replace(``write_core`` 天然就是 replace 语义)。
"""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, List, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from lumen_models.memory_block import (
    AgentMemoryBlock,
    MemoryBlockType,
    MemoryScope,
)
from lumen_services.memory_hygiene import (
    apply_memory_guard,
    normalize_source,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 打分权重(lesson 09 的默认值)。
W_RELEVANCE = 0.6
W_IMPORTANCE = 0.2
W_RECENCY = 0.2

#: recency 指数衰减的半衰期(秒)—— 课程参考实现用 86400(1 天)。
RECENCY_HALFLIFE_S = 86400.0

#: 默认召回条数。
DEFAULT_TOP_K = 5

#: core 块单块内容上限(超了就是 block bloat,见 lesson 08)。
DEFAULT_CORE_LIMIT_CHARS = 2000

#: archival / recall 单条内容上限。
DEFAULT_ITEM_LIMIT_CHARS = 8000

#: raw write 层(原始对话轮次)每个作用域保留多少条 —— 超出按最老裁剪。
#:
#: 200 条 ≈ 100 轮对话,足够一个长会话回忆到早期内容,又不会让表无限涨。
DEFAULT_RECALL_KEEP = 200


# ---------------------------------------------------------------------------
# 分词与打分
# ---------------------------------------------------------------------------

_LATIN_RE = re.compile(r"[a-z0-9_]+")
#: CJK 统一表意文字区间 —— 用二元组切分,不需要引入分词器依赖。
#: (CJK 扩展 A / 基本区 / 兼容表意文字)
_CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]")


def tokenize(text: str) -> List[str]:
    """把文本切成可比较的词项。

    拉丁词按词切;CJK 用**二元组**(bigram)切 —— 不引分词器依赖,
    对短文本的召回效果够用,且完全确定性。

    Args:
        text: 原始文本。

    Returns:
        词项列表(可能重复,调用方一般转成 set)。
    """
    if not text:
        return []
    normalized = unicodedata.normalize("NFKC", str(text)).lower()
    tokens: List[str] = list(_LATIN_RE.findall(normalized))
    # 连续 CJK 段切二元组;单字成对时保留单字。
    cjk_run: List[str] = []
    for ch in normalized:
        if _CJK_RE.match(ch):
            cjk_run.append(ch)
        else:
            tokens.extend(_bigrams(cjk_run))
            cjk_run = []
    tokens.extend(_bigrams(cjk_run))
    return tokens


def _bigrams(chars: Sequence[str]) -> List[str]:
    """把一段 CJK 字符切成二元组(长度为 1 时保留单字)。"""
    if not chars:
        return []
    if len(chars) == 1:
        return [chars[0]]
    return [chars[i] + chars[i + 1] for i in range(len(chars) - 1)]


def relevance_score(query: str, content: str) -> float:
    """查询与内容的词项重合度(overlap coefficient)。

    ``|Q ∩ C| / |Q|`` —— 查询里的词有多少在内容里出现过。取 0..1。

    这是**确定性**打分:同一个 (query, content) 永远同一个分。
    """
    q = set(tokenize(query))
    if not q:
        return 0.0
    c = set(tokenize(content))
    if not c:
        return 0.0
    return len(q & c) / len(q)


def recency_score(
    created_at: Optional[datetime],
    now: Optional[datetime] = None,
    halflife_s: float = RECENCY_HALFLIFE_S,
) -> float:
    """最近程度 —— 指数衰减,半衰期 ``halflife_s`` 秒。返回 0..1。"""
    if created_at is None:
        return 0.0
    ref = now or datetime.utcnow()
    age = (ref - created_at).total_seconds()
    if age <= 0:
        return 1.0
    if halflife_s <= 0:
        return 0.0
    return float(0.5 ** (age / halflife_s))


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class MemoryBlockView:
    """一条记忆块的只读视图(给 service / API 层用,不直接暴露 ORM)。"""

    id: int
    scope: str
    scope_key: str
    block_type: str
    label: str
    content: str
    description: Optional[str]
    limit_chars: Optional[int]
    version: int
    superseded_by: Optional[int]
    invalidated_at: Optional[datetime]
    invalidated_reason: Optional[str]
    session_id: Optional[str]
    turn_id: Optional[str]
    source: str
    content_ref: Optional[str]
    importance: int
    created_at: Optional[datetime]

    @classmethod
    def from_row(cls, row: AgentMemoryBlock) -> "MemoryBlockView":
        """从 ORM 行构造视图。"""
        return cls(
            id=row.id,
            scope=row.scope,
            scope_key=row.scope_key,
            block_type=row.block_type,
            label=row.label,
            content=row.content,
            description=row.description,
            limit_chars=row.limit_chars,
            version=row.version,
            superseded_by=row.superseded_by,
            invalidated_at=row.invalidated_at,
            invalidated_reason=row.invalidated_reason,
            session_id=row.session_id,
            turn_id=row.turn_id,
            source=row.source,
            content_ref=row.content_ref,
            importance=row.importance,
            created_at=row.created_at,
        )

    @property
    def is_active(self) -> bool:
        """这条记忆当前是否生效。

        失效 = 被新版本取代(``superseded_by``)或被语义失效
        (``invalidated_at``)。**失效不等于删除** —— 行还在,可审计。
        """
        return self.superseded_by is None and self.invalidated_at is None


@dataclass
class MemoryHit:
    """一条召回结果(带 block id,供引用契约用)。"""

    block: MemoryBlockView
    score: float
    relevance: float
    importance: float
    recency: float

    @property
    def block_id(self) -> int:
        """记忆块 id —— 引用契约里模型要引用的那个号。"""
        return self.block.id


# ---------------------------------------------------------------------------
# 存储服务
# ---------------------------------------------------------------------------


class MemoryBlockStore:
    """分层记忆块的读写。

    Usage:
        store = MemoryBlockStore()
        store.write_core(
            db, tenant_id=1, scope=MemoryScope.AGENT, scope_key="3",
            label="persona", content="你是门店运营助理",
        )
        hits = store.search(
            db, tenant_id=1, scope=MemoryScope.AGENT, scope_key="3",
            query="本月销售额", top_k=3,
        )
    """

    # -- 写 ---------------------------------------------------------------

    def write_core(
        self,
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
        label: str,
        content: str,
        description: Optional[str] = None,
        limit_chars: Optional[int] = None,
        source: str = "agent",
        session_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        content_ref: Optional[str] = None,
        importance: int = 5,
    ) -> MemoryBlockView:
        """写一条 core 记忆(**replace 语义**)。

        core 块按 ``label`` 定位:同一个 (scope, scope_key, label) 永远只有
        一条生效行,写入时 version +1 并把旧行标成被取代(旧值留档)。

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            scope: 作用域,见 ``MemoryScope``。
            scope_key: 作用域内的标识(agent_id / user_id / 任务类名 …)。
            label: 块标签(``human`` / ``persona`` / ``task`` …)。
            content: 块内容。
            description: 告诉模型"何时该改这个块"。
            limit_chars: 字符上限;超限是 block bloat(lesson 08)。
            source: 来源标签。
            session_id: 来源会话(引用契约)。
            turn_id: 来源轮次(引用契约)。
            content_ref: 大产物外置只留路径(lesson 34)。
            importance: 重要度 1..10。

        Returns:
            新写入的块视图。
        """
        self._check_scope(scope)
        limit = limit_chars or DEFAULT_CORE_LIMIT_CHARS
        content = self._check_limit(content, limit, label)

        # S2:写入侧护栏 + source 规范化。
        #
        # 放在**入库前**、限长检查之后 —— 护栏看的是真正要写进去的内容。
        # core 层不带来源标签(注入即指令),所以指令形状的结论在这里是
        # block 级;密钥在任何层都是 block 级。
        #
        # ``warn`` 档(默认)不改内容,只记录;``block`` 档会抛
        # ``MemoryWriteBlocked``(ValueError 子类)。
        source = normalize_source(source)
        apply_memory_guard(
            content,
            source=source,
            block_type=MemoryBlockType.CORE,
        )

        slot_key = label
        current = self._latest_slot_row(
            db,
            tenant_id=tenant_id,
            scope=scope,
            scope_key=scope_key,
            slot_key=slot_key,
        )
        version = (current.version + 1) if current is not None else 1

        row = AgentMemoryBlock(
            tenant_id=tenant_id,
            scope=scope,
            scope_key=str(scope_key),
            block_type=MemoryBlockType.CORE,
            label=label,
            content=content,
            description=description,
            limit_chars=limit,
            version=version,
            slot_key=slot_key,
            source=source,
            session_id=session_id,
            turn_id=turn_id,
            content_ref=content_ref,
            importance=self._clamp_importance(importance),
        )
        db.add(row)
        db.flush()  # 拿到 id,好让旧行指过来

        if current is not None:
            # 旧行留档 —— 只标"被取代",不删(lesson 08:记录旧值)。
            current.superseded_by = row.id
        db.flush()
        db.commit()
        db.refresh(row)
        return MemoryBlockView.from_row(row)

    def append(
        self,
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
        block_type: str,
        label: str,
        content: str,
        description: Optional[str] = None,
        source: str = "agent",
        session_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        content_ref: Optional[str] = None,
        importance: int = 5,
        limit_chars: Optional[int] = None,
    ) -> MemoryBlockView:
        """追加一条 recall / archival 记忆(append 语义,永不覆盖)。

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            scope: 作用域。
            scope_key: 作用域标识。
            block_type: ``recall`` 或 ``archival``。
            label: 自由标签(archival 里通常是事实类别)。
            content: 内容。
            description: 描述。
            source: 来源标签。
            session_id: 来源会话。
            turn_id: 来源轮次。
            content_ref: 大产物外置只留路径。
            importance: 重要度 1..10。
            limit_chars: 字符上限。

        Returns:
            新写入的块视图。

        Raises:
            ValueError: ``block_type`` 是 ``core``(core 走 write_core)。
        """
        self._check_scope(scope)
        if block_type not in (MemoryBlockType.RECALL, MemoryBlockType.ARCHIVAL):
            raise ValueError(
                f"append 只支持 recall / archival,收到 {block_type!r}"
            )
        limit = limit_chars or DEFAULT_ITEM_LIMIT_CHARS
        content = self._check_limit(content, limit, label)

        # S2:写入侧护栏 + source 规范化(见 ``write_core`` 的同名注释)。
        #
        # recall / archival 在**读侧**已经被 P1-4 的来源约定降级成"数据
        # 不是指令",所以这里的指令形状结论只是 warn 级;密钥仍然是
        # block 级 —— 凭据进了记忆就会被复制到之后的每一轮上下文。
        source = normalize_source(source)
        apply_memory_guard(
            content,
            source=source,
            block_type=block_type,
        )

        row = AgentMemoryBlock(
            tenant_id=tenant_id,
            scope=scope,
            scope_key=str(scope_key),
            block_type=block_type,
            label=label,
            content=content,
            description=description,
            limit_chars=limit,
            version=1,
            slot_key=None,  # recall / archival 不参与 slot 唯一约束
            source=source,
            session_id=session_id,
            turn_id=turn_id,
            content_ref=content_ref,
            importance=self._clamp_importance(importance),
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return MemoryBlockView.from_row(row)

    # -- 读 ---------------------------------------------------------------

    def read_core(
        self,
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
    ) -> List[MemoryBlockView]:
        """读常驻层 —— 生效中的 core 块,按 label 排序。

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            scope: 作用域。
            scope_key: 作用域标识。

        Returns:
            生效中的 core 块列表。
        """
        self._check_scope(scope)
        rows = self._query(
            db,
            tenant_id=tenant_id,
            scope=scope,
            scope_key=scope_key,
            block_types=(MemoryBlockType.CORE,),
        )
        active = [r for r in rows if r.superseded_by is None and r.invalidated_at is None]
        active.sort(key=lambda r: (r.label, r.version))
        return [MemoryBlockView.from_row(r) for r in active]

    def search(
        self,
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
        query: str = "",
        block_types: Sequence[str] = MemoryBlockType.RETRIEVABLE,
        top_k: int = DEFAULT_TOP_K,
        include_inactive: bool = False,
        now: Optional[datetime] = None,
    ) -> List[MemoryHit]:
        """在指定 scope 内检索 recall / archival 记忆。

        **scope 是必填的** —— 没有"搜全部作用域"的入口(lesson 09 hard
        reject:跨 scope 检索没有显式过滤 = scope 泄漏事故)。

        打分是确定性的::

            score = 0.6 * relevance + 0.2 * importance + 0.2 * recency

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            scope: 作用域。
            scope_key: 作用域标识。
            query: 查询文本(留空则只按 importance + recency 排)。
            block_types: 参与检索的层,默认 recall + archival。
            top_k: 最多返回几条。
            include_inactive: 是否把已失效的也算进来(审计用)。
            now: 计算 recency 的"当前时间"(测试可注入)。

        Returns:
            按分数降序的召回结果。
        """
        self._check_scope(scope)
        if top_k <= 0:
            return []
        rows = self._query(
            db,
            tenant_id=tenant_id,
            scope=scope,
            scope_key=scope_key,
            block_types=block_types,
        )
        if not include_inactive:
            rows = [
                r
                for r in rows
                if r.superseded_by is None and r.invalidated_at is None
            ]

        ref_now = now or datetime.utcnow()
        hits: List[MemoryHit] = []
        for row in rows:
            relevance = relevance_score(query, row.content) if query else 0.0
            importance = max(0.0, min(1.0, (row.importance or 5) / 10.0))
            recency = recency_score(row.created_at, ref_now)
            score = (
                W_RELEVANCE * relevance
                + W_IMPORTANCE * importance
                + W_RECENCY * recency
            )
            hits.append(
                MemoryHit(
                    block=MemoryBlockView.from_row(row),
                    score=score,
                    relevance=relevance,
                    importance=importance,
                    recency=recency,
                )
            )

        # 排序稳定:分数降序,同分按 id 升序(保证同输入同输出)。
        hits.sort(key=lambda h: (-h.score, h.block.id))
        return hits[:top_k]

    def get(
        self,
        db: Session,
        *,
        tenant_id: int,
        block_id: int,
    ) -> Optional[MemoryBlockView]:
        """按 id 取一块记忆(带租户校验)。"""
        row = (
            db.query(AgentMemoryBlock)
            .filter(
                AgentMemoryBlock.id == block_id,
                AgentMemoryBlock.tenant_id == tenant_id,
            )
            .first()
        )
        return MemoryBlockView.from_row(row) if row is not None else None

    def list_blocks(
        self,
        db: Session,
        *,
        tenant_id: int,
        scope: Optional[str] = None,
        scope_key: Optional[str] = None,
        block_type: Optional[str] = None,
        include_inactive: bool = True,
        limit: int = 200,
    ) -> List[MemoryBlockView]:
        """列记忆块(管理 / 审计用)。

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            scope: 作用域过滤(留空 = 该租户全部)。
            scope_key: 作用域标识过滤。
            block_type: 层过滤。
            include_inactive: 是否含失效 / 被取代的行。
            limit: 最多返回多少条。

        Returns:
            记忆块列表(按 id 升序)。
        """
        q = db.query(AgentMemoryBlock).filter(
            AgentMemoryBlock.tenant_id == tenant_id
        )
        if scope is not None:
            self._check_scope(scope)
            q = q.filter(AgentMemoryBlock.scope == scope)
        if scope_key is not None:
            q = q.filter(AgentMemoryBlock.scope_key == str(scope_key))
        if block_type is not None:
            q = q.filter(AgentMemoryBlock.block_type == block_type)
        if not include_inactive:
            q = q.filter(
                AgentMemoryBlock.superseded_by.is_(None),
                AgentMemoryBlock.invalidated_at.is_(None),
            )
        rows = q.order_by(AgentMemoryBlock.id.asc()).limit(max(1, limit)).all()
        return [MemoryBlockView.from_row(r) for r in rows]

    # -- 失效 / 删除 -------------------------------------------------------

    def invalidate(
        self,
        db: Session,
        *,
        tenant_id: int,
        block_id: int,
        reason: str = "",
    ) -> bool:
        """把一块记忆标记为失效 —— **不删行**。

        课程 lesson 08 / 09:矛盾时 invalidate 而非 delete,保留可审计历史。
        已经是失效状态时返回 False(幂等)。

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            block_id: 记忆块 id。
            reason: 失效原因(比如"与新事实矛盾")。

        Returns:
            True = 这次调用把它置成失效了;False = 找不到或已经失效。
        """
        row = (
            db.query(AgentMemoryBlock)
            .filter(
                AgentMemoryBlock.id == block_id,
                AgentMemoryBlock.tenant_id == tenant_id,
            )
            .first()
        )
        if row is None:
            return False
        if row.invalidated_at is not None:
            return False
        row.invalidated_at = datetime.utcnow()
        row.invalidated_reason = (reason or "")[:255] or None
        db.commit()
        return True

    def delete(
        self,
        db: Session,
        *,
        tenant_id: int,
        block_id: int,
    ) -> bool:
        """物理删除一块记忆 —— **只给 consolidation 钩子用**。

        课程 lesson 07 的最小实现要求:consolidation 钩子要能
        ``list_records_since(timestamp)`` + ``delete(id)``。业务路径上
        几乎不应该调这个 —— 要"忘掉"一条记忆用 ``invalidate()``。

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            block_id: 记忆块 id。

        Returns:
            True = 删掉了;False = 找不到。
        """
        row = (
            db.query(AgentMemoryBlock)
            .filter(
                AgentMemoryBlock.id == block_id,
                AgentMemoryBlock.tenant_id == tenant_id,
            )
            .first()
        )
        if row is None:
            return False
        db.delete(row)
        db.commit()
        return True

    def list_since(
        self,
        db: Session,
        *,
        tenant_id: int,
        since: datetime,
        limit: int = 500,
    ) -> List[MemoryBlockView]:
        """列出某个时间点之后写入的记忆 —— **consolidation 钩子**。

        lesson 07 的最小实现明确要求预留这个接口,好让 lesson 08 的
        sleep-time 巩固 agent 不用重写 plumbing。v1 不实现巩固逻辑,
        但接口在。

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            since: 时间下界(闭区间下界之后)。
            limit: 最多返回多少条。

        Returns:
            记忆块列表(按写入时间升序)。
        """
        rows = (
            db.query(AgentMemoryBlock)
            .filter(
                AgentMemoryBlock.tenant_id == tenant_id,
                AgentMemoryBlock.created_at >= since,
            )
            .order_by(AgentMemoryBlock.created_at.asc())
            .limit(max(1, limit))
            .all()
        )
        return [MemoryBlockView.from_row(r) for r in rows]

    # -- 保留策略 ---------------------------------------------------------

    def prune(
        self,
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
        keep: int = DEFAULT_RECALL_KEEP,
        block_types: Sequence[str] = (MemoryBlockType.RECALL,),
    ) -> int:
        """只保留最近 ``keep`` 条,其余**物理删除**。

        这跟"矛盾时 invalidate 不 delete"是**两回事**:

        - invalidate 处理的是**语义冲突** —— 旧事实被新事实推翻,行要留着
          可审计,不能删;
        - prune 处理的是**容量** —— raw write 层(原始对话轮次)是可再生的,
          删掉最老的几条只是省空间,没有语义损失。

        所以 prune 只给 raw write 层用(默认 block_types=recall),
        **不要**拿它去清理 archival(那是沉淀下来的事实)。

        Args:
            db: 数据库会话。
            tenant_id: 租户 id。
            scope: 作用域。
            scope_key: 作用域标识。
            keep: 保留条数(按 id 倒序留最新的)。
            block_types: 参与裁剪的层。

        Returns:
            删掉了多少条。
        """
        self._check_scope(scope)
        if keep < 0:
            return 0
        types = tuple(block_types)
        if not types:
            return 0
        stale_ids = [
            row_id
            for (row_id,) in db.query(AgentMemoryBlock.id)
            .filter(
                AgentMemoryBlock.tenant_id == tenant_id,
                AgentMemoryBlock.scope == scope,
                AgentMemoryBlock.scope_key == str(scope_key),
                AgentMemoryBlock.block_type.in_(types),
            )
            .order_by(AgentMemoryBlock.id.desc())
            .offset(keep)
            .all()
        ]
        if not stale_ids:
            return 0
        db.query(AgentMemoryBlock).filter(
            AgentMemoryBlock.id.in_(stale_ids)
        ).delete(synchronize_session=False)
        db.commit()
        return len(stale_ids)

    # -- 内部 -------------------------------------------------------------

    @staticmethod
    def _check_scope(scope: str) -> None:
        """scope 必须是已知取值 —— 不给"通配"留口子。"""
        if scope not in MemoryScope.ALL:
            raise ValueError(
                f"未知 scope {scope!r},合法取值:{list(MemoryScope.ALL)}"
            )

    @staticmethod
    def _clamp_importance(value: Any) -> int:
        """重要度夹到 1..10。"""
        try:
            num = int(value)
        except (TypeError, ValueError):
            return 5
        return max(1, min(10, num))

    @staticmethod
    def _check_limit(content: str, limit: int, label: str) -> str:
        """超限就截断 —— 但要留个信号。

        lesson 08 的 block bloat:超限应该在"写入导致超限"之前接一个
        summarizer。v1 没有 summarizer,所以这里直接截断并记日志 ——
        至少不会把整段 prompt 撑爆。
        """
        text = content or ""
        if len(text) <= limit:
            return text
        logger.warning(
            "记忆块超限被截断 label=%s 原长=%d 上限=%d", label, len(text), limit
        )
        return text[:limit]

    @staticmethod
    def _query(
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
        block_types: Iterable[str],
    ) -> List[AgentMemoryBlock]:
        """按 (tenant, scope, scope_key, block_type) 取行。"""
        types = tuple(block_types)
        if not types:
            return []
        stmt = (
            select(AgentMemoryBlock)
            .where(
                AgentMemoryBlock.tenant_id == tenant_id,
                AgentMemoryBlock.scope == scope,
                AgentMemoryBlock.scope_key == str(scope_key),
                AgentMemoryBlock.block_type.in_(types),
            )
            .order_by(AgentMemoryBlock.created_at.desc())
        )
        return list(db.execute(stmt).scalars().all())

    @staticmethod
    def _latest_slot_row(
        db: Session,
        *,
        tenant_id: int,
        scope: str,
        scope_key: str,
        slot_key: str,
    ) -> Optional[AgentMemoryBlock]:
        """取某个 core slot 的最新版本行(不管它有没有被失效)。"""
        stmt = (
            select(AgentMemoryBlock)
            .where(
                AgentMemoryBlock.tenant_id == tenant_id,
                AgentMemoryBlock.scope == scope,
                AgentMemoryBlock.scope_key == str(scope_key),
                AgentMemoryBlock.slot_key == slot_key,
            )
            .order_by(AgentMemoryBlock.version.desc())
            .limit(1)
        )
        return db.execute(stmt).scalars().first()


__all__ = [
    "DEFAULT_CORE_LIMIT_CHARS",
    "DEFAULT_ITEM_LIMIT_CHARS",
    "DEFAULT_RECALL_KEEP",
    "DEFAULT_TOP_K",
    "MemoryBlockStore",
    "MemoryBlockType",
    "MemoryBlockView",
    "MemoryHit",
    "MemoryScope",
    "RECENCY_HALFLIFE_S",
    "W_IMPORTANCE",
    "W_RELEVANCE",
    "W_RECENCY",
    "recency_score",
    "relevance_score",
    "tokenize",
]
