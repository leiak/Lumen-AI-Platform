"""S3: 记忆健康指标 —— 让「记忆还新鲜吗?还自相矛盾吗?召回得动吗?」可测量。

课程依据(phase 14 lesson 07 虚拟上下文 / MemGPT):

MemGPT / Letta 把「记忆」拆成主上下文(=RAM,常驻)和外部存储(=disk,
可检索)。外部存储会**腐化**(memory rot)—— 写进去的东西随着时间推移
变得不相关,甚至和后来的写入自相矛盾;而外部存储**没有任何机制**告诉
agent "你记的东西已经过期了"。所以 agent 会自信地引用一条三个月前的旧
事实,还答得头头是道。

课程强调:外部存储要有**召回质量**的可见性。本模块提供三个口径
(spec §5.3 C-3):

=========================  ================================================
``memory_recall_hit_rate``  召回命中条数 / 召回请求数
``memory_rot_ratio``       召回结果里「陈旧」的比例
``memory_conflict_rate``   常驻槽位里「被改写过」的比例
=========================  ================================================

**设计约束(H1/H2/H3/H5)**:

- **纯计算 + 旁路上报** —— ``summarize_memory_health`` 不碰 DB、不碰
  Prometheus,是纯函数;``observe_memory_health`` 才上报。这样"算"和
  "报"能分别被测。
- **不新增 ORM 列、不写库** —— 陈旧判定用已有的 ``created_at``,冲突
  判定用已有的 ``version``。**不记录"被引用过多少次"** —— 那要么新增
  一列,要么在热路径上写库(见下面「偏离 spec」)。
- **只观测,绝不拦截** —— 观测失败只告警,不让它把对话带崩(H5)。

**偏离 spec(§5.3 C-3)**:spec 里 rot 的定义是「创建超过 N 天**且从未被
引用过**」。本轮**丢掉「从未被引用过」这半句** —— 引用计数需要新增
ORM 列,或者在每次召回时对命中行做一次 UPDATE(热路径写库)。两个代价
都超出"只观测"的边界。保留的半句「创建超过 N 天」已经能抓住主要问题:
过期事实被召回。补上引用计数留作将来的 S3.1。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 默认陈旧阈值(天)—— 跟 retention 的软删阈值(``DEFAULT_DAYS_SOFT``)对齐。
DEFAULT_STALE_DAYS = 90

#: 冲突判定阈值 —— 常驻槽位的 ``version`` 达到这个数,说明它被改写过。
CONFLICT_MIN_VERSION = 2


# ---------------------------------------------------------------------------
# 快照
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MemoryHealthSnapshot:
    """一轮记忆装配的健康快照(纯数据)。

    Attributes:
        core_slots: 本轮读到的**生效中**的常驻槽位数。
        conflict_slots: 其中被改写过(``version >= 2``)的槽位数。
        recall_attempts: 本轮是否发起了召回(0 或 1)。没搜索就不计入分母。
        recall_hits: 本轮召回并注入的条数。
        stale_hits: 召回结果里陈旧的条数。
        stale_by_type: 陈旧条数按 ``block_type`` 的分布。
    """

    core_slots: int = 0
    conflict_slots: int = 0
    recall_attempts: int = 0
    recall_hits: int = 0
    stale_hits: int = 0
    stale_by_type: Tuple[Tuple[str, int], ...] = ()

    @property
    def hit_rate(self) -> float:
        """召回命中率 —— 命中条数 / 请求数。"""
        if self.recall_attempts <= 0:
            return 0.0
        return self.recall_hits / self.recall_attempts

    @property
    def rot_ratio(self) -> float:
        """腐化率 —— 陈旧条数 / 召回条数。"""
        if self.recall_hits <= 0:
            return 0.0
        return self.stale_hits / self.recall_hits

    @property
    def conflict_ratio(self) -> float:
        """冲突率 —— 被改写过的常驻槽位 / 全部常驻槽位。"""
        if self.core_slots <= 0:
            return 0.0
        return self.conflict_slots / self.core_slots

    def to_dict(self) -> Dict[str, Any]:
        """结构化快照(给日志 / API / 落库用)。"""
        return {
            "core_slots": self.core_slots,
            "conflict_slots": self.conflict_slots,
            "recall_attempts": self.recall_attempts,
            "recall_hits": self.recall_hits,
            "stale_hits": self.stale_hits,
            "stale_by_type": dict(self.stale_by_type),
            "hit_rate": round(self.hit_rate, 4),
            "rot_ratio": round(self.rot_ratio, 4),
            "conflict_ratio": round(self.conflict_ratio, 4),
        }

    def span_attributes(self) -> Dict[str, Any]:
        """OTel span attribute(扁平键值对)。"""
        return {
            "memory.core_slots": self.core_slots,
            "memory.conflict_slots": self.conflict_slots,
            "memory.recall_attempts": self.recall_attempts,
            "memory.recall_hits": self.recall_hits,
            "memory.stale_hits": self.stale_hits,
            "memory.hit_rate": round(self.hit_rate, 4),
            "memory.rot_ratio": round(self.rot_ratio, 4),
            "memory.conflict_ratio": round(self.conflict_ratio, 4),
        }


# ---------------------------------------------------------------------------
# 计算(纯函数)
# ---------------------------------------------------------------------------


def _naive_utc(value: datetime) -> datetime:
    """把带时区的时间转成 naive UTC。"""
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _configured_stale_days() -> int:
    """读配置里的陈旧阈值;读不到就用默认值。"""
    try:
        from lumen_core.config import settings

        return int(settings.AGENT_MEMORY_STALENESS_DAYS)
    except Exception:  # noqa: BLE001
        return DEFAULT_STALE_DAYS


def _is_stale(created_at: Optional[datetime], cutoff: datetime) -> bool:
    """记忆块是否陈旧。

    时间口径:**MySQL server 时区 = UTC**,``created_at`` 读出来是 naive
    的 UTC 墙钟;参照系用 ``datetime.utcnow()``(跟 ``recency_score``
    同一口径)。**不要用 ``datetime.now()``** —— 那是本地时间(UTC+8),
    会把刚写的记忆也算成"8 小时前的"。

    ``created_at`` 为空(理论上不该发生)算**不算陈旧** —— 不知道年龄就
    不下结论。
    """
    if created_at is None:
        return False
    try:
        return _naive_utc(created_at) < cutoff
    except (TypeError, ValueError):
        return False


def summarize_memory_health(
    *,
    core_blocks: Sequence[Any],
    hits: Sequence[Any],
    recall_attempted: bool = False,
    stale_days: Optional[int] = None,
    now: Optional[datetime] = None,
) -> MemoryHealthSnapshot:
    """算一份记忆健康快照(纯函数 —— 不碰 DB、不碰 Prometheus)。

    Args:
        core_blocks: 本轮读到的**生效中**的常驻记忆块(``MemoryBlockView``)。
        hits: 本轮选中的召回结果(``MemoryHit``)。
        recall_attempted: 本轮是否真的发起了召回。没发起就不计入分母
            —— 没有召回的轮次不该把命中率拉低。
        stale_days: 陈旧阈值(天)。None = 读配置
            ``AGENT_MEMORY_STALENESS_DAYS``;``<= 0`` = 不判定陈旧。
        now: 参照时间(测试用);None = ``datetime.utcnow()``。

    Returns:
        ``MemoryHealthSnapshot``。
    """
    if stale_days is None:
        stale_days = _configured_stale_days()
    if stale_days is not None and stale_days <= 0:
        # 0 / 负数 = 不判定陈旧(不猜阈值)。
        stale_days = None

    core_slots = len(core_blocks)
    conflict_slots = 0
    for block in core_blocks:
        try:
            version = int(getattr(block, "version", 1) or 1)
        except (TypeError, ValueError):
            version = 1
        if version >= CONFLICT_MIN_VERSION:
            conflict_slots += 1

    recall_hits = len(hits)
    stale_hits = 0
    stale_by_type: Dict[str, int] = {}
    if stale_days is not None:
        cutoff = (now or datetime.utcnow()) - timedelta(days=stale_days)
        for hit in hits:
            block = getattr(hit, "block", None)
            if not _is_stale(getattr(block, "created_at", None), cutoff):
                continue
            stale_hits += 1
            block_type = str(getattr(block, "block_type", "unknown") or "unknown")
            stale_by_type[block_type] = stale_by_type.get(block_type, 0) + 1

    return MemoryHealthSnapshot(
        core_slots=core_slots,
        conflict_slots=conflict_slots,
        recall_attempts=1 if recall_attempted else 0,
        recall_hits=recall_hits,
        stale_hits=stale_hits,
        stale_by_type=tuple(sorted(stale_by_type.items())),
    )


# ---------------------------------------------------------------------------
# 上报(本模块唯一有副作用的部分)
# ---------------------------------------------------------------------------


def observe_memory_health(snapshot: MemoryHealthSnapshot) -> None:
    """把快照上报到 Prometheus。

    **绝不抛异常** —— 观测失败不该把聊天带崩(H5:fail-to-degrade)。

    Args:
        snapshot: ``summarize_memory_health`` 的产物。
    """
    from lumen_core.metrics import (
        lumen_memory_conflict_slots_total,
        lumen_memory_core_slots_total,
        lumen_memory_recall_hit_count,
        lumen_memory_recall_hits_total,
        lumen_memory_recall_requests_total,
        lumen_memory_stale_hits_total,
    )

    try:
        if snapshot.recall_attempts > 0:
            lumen_memory_recall_requests_total.inc(snapshot.recall_attempts)
            # 直方图**每次请求都 observe** —— 含 0 命中,这样"召回为空"
            # 和"召回到很多"在分布上是两回事,不是一个平均值。
            lumen_memory_recall_hit_count.observe(snapshot.recall_hits)
        if snapshot.recall_hits > 0:
            lumen_memory_recall_hits_total.inc(snapshot.recall_hits)
        if snapshot.core_slots > 0:
            lumen_memory_core_slots_total.inc(snapshot.core_slots)
        if snapshot.conflict_slots > 0:
            lumen_memory_conflict_slots_total.inc(snapshot.conflict_slots)
        for block_type, count in snapshot.stale_by_type:
            if count > 0:
                lumen_memory_stale_hits_total.labels(block_type=block_type).inc(count)
    except Exception:  # noqa: BLE001
        logger.warning("记忆健康指标上报失败; ignored", exc_info=True)


def apply_memory_health_to_span(attributes: Mapping[str, Any], span: Any) -> None:
    """把健康快照写进 OTel span 的 attribute。

    **绝不抛异常** —— span 收尾失败不该把聊天带崩。

    Args:
        attributes: 扁平键值对(``MemoryHealthSnapshot.span_attributes()``)。
        span: OTel span;None = 什么都不做。
    """
    if span is None or not attributes:
        return
    try:
        for key, value in attributes.items():
            span.set_attribute(key, value)
    except Exception:  # noqa: BLE001
        logger.warning("记忆健康写入 span 失败; ignored", exc_info=True)


__all__ = [
    "CONFLICT_MIN_VERSION",
    "DEFAULT_STALE_DAYS",
    "MemoryHealthSnapshot",
    "apply_memory_health_to_span",
    "observe_memory_health",
    "summarize_memory_health",
]
