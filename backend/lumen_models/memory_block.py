"""P2-1: 分层记忆块 ORM —— ``agent_memory_blocks``。

课程依据(phase 14 lesson 07 / 08 / 09):

- **Lesson 08 三层记忆** —— core(永远可见,进主 prompt)/ recall(会话历史,
  可检索)/ archival(任意事实,向量 + KV)。这里用 ``block_type`` 表达。
- **Lesson 08 记忆块定义** —— ``Block{label, value, limit, description,
  version, history}``。对应到列:``label`` / ``content`` / ``limit_chars`` /
  ``description`` / ``version`` + 版本链。
- **Lesson 08 "写入必须 version bump + 记录旧值"** —— core 块每次写都
  插一行新版本,旧行 ``superseded_by`` 指向新行(旧值留档,可审计)。
- **Lesson 08 / 09 "矛盾时 invalidate 不 delete"** —— 语义失效走
  ``invalidated_at`` + ``invalidated_reason``,行还在,可回溯。
- **Lesson 09 scope 隔离** —— ``scope`` + ``scope_key`` 二元组定位一块
  记忆的作用域(agent / user / task_class / session)。跨 scope 检索是
  合规事故(course hard reject),所以 scope 是**必填的检索条件**。
- **Lesson 07 引用契约** —— archival 记录必须带来源引用:
  ``session_id`` / ``turn_id``。
- **Lesson 34 "大产物外置只留路径"** —— ``content_ref`` 存大产物的位置,
  ``content`` 只留摘要。

设计取舍:

- ``slot_key`` 用 MySQL 的 "多个 NULL 视为互不相同" 特性做**条件唯一**:
  core 块有 ``slot_key``(= label),同一 (tenant, scope, scope_key, label)
  只能有一个版本号;recall / archival 行的 ``slot_key`` 是 NULL,MySQL
  允许多行 —— 于是 recall/archival 可以自由追加,core 又不会写出两条
  同一个 label。
- ``importance`` / ``recency`` 参与排序打分(Lesson 09 的
  ``w_relevance / w_importance / w_recency``)。**打分是确定性的**,
  不经过 LLM —— Lesson 38 的原则:判定与执行分离,LLM 只在生成侧。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from sqlalchemy.orm import Mapped, mapped_column

from lumen_models.base import BaseModel


class MemoryScope:
    """记忆的作用域(lesson 09 scope taxonomy)。

    ``scope_key`` 的含义随 scope 变化:

    - ``AGENT``      → agent_id 的字符串形式
    - ``USER``       → user_id 的字符串形式
    - ``TASK_CLASS`` → 任务类名(同一类任务的共享记忆)
    - ``SESSION``    → conversation_id 的字符串形式
    """

    AGENT = "agent"
    USER = "user"
    TASK_CLASS = "task_class"
    SESSION = "session"

    ALL = (AGENT, USER, TASK_CLASS, SESSION)


class MemoryBlockType:
    """三层记忆(lesson 08)。"""

    #: 永远可见 —— 每次都进 system prompt。
    CORE = "core"
    #: 会话历史派生,可检索,不常驻。
    RECALL = "recall"
    #: 任意事实,可检索,长期保留。
    ARCHIVAL = "archival"

    ALL = (CORE, RECALL, ARCHIVAL)
    #: 需要走检索才能进上下文的层。
    RETRIEVABLE = (RECALL, ARCHIVAL)


class AgentMemoryBlock(BaseModel):
    """一条分层记忆块。"""

    __tablename__ = "agent_memory_blocks"

    # === 归属 ===
    tenant_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("tenants.id"), nullable=False, index=True
    )

    # === 作用域(lesson 09)===
    scope: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False)

    # === 层(lesson 08)===
    block_type: Mapped[str] = mapped_column(String(20), nullable=False, index=True)

    # === 内容 ===
    label: Mapped[str] = mapped_column(String(64), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # 告诉模型"这个块什么时候该改"(lesson 08 的 description 语义)。
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 字符上限 —— 接近上限要触发巩固(lesson 08 block bloat)。
    limit_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 大产物外置只留路径(lesson 34);content 只留摘要。
    content_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # === 版本链(lesson 08)===
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # 被哪个版本取代 —— core 块改写时旧行指过来。
    superseded_by: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # === 失效(lesson 08 / 09:矛盾时 invalidate 不 delete)===
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    invalidated_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # === 来源引用(lesson 07 引用契约)===
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 来源标签 —— 与 P1-4 的 source tag 体系对齐(agent / user / imported …)。
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="agent")

    # === 排序权重(lesson 09)===
    importance: Mapped[int] = mapped_column(Integer, nullable=False, default=5)

    # core 块的 slot_key(= label);recall / archival 留空。
    # 配合下面的条件唯一约束:core 行 slot_key 非空 → 同一 label 不会有两个
    # 版本号;recall / archival 行 slot_key 为 NULL → MySQL 允许多行。
    slot_key: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        # 检索主路径:scope 过滤 + block_type 过滤 + 时间倒序。
        Index(
            "idx_amb_scope_type",
            "tenant_id",
            "scope",
            "scope_key",
            "block_type",
            "created_at",
        ),
        # core 块的 label 索引(读常驻层时按 label 取)。
        Index(
            "idx_amb_slot",
            "tenant_id",
            "scope",
            "scope_key",
            "slot_key",
        ),
        # 条件唯一:core 行 slot_key 非空 → 同一 label 不会有两个版本号;
        # recall / archival 行 slot_key 为 NULL → MySQL 允许多行。
        UniqueConstraint(
            "tenant_id",
            "scope",
            "scope_key",
            "slot_key",
            "version",
            name="uq_amb_slot_version",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<AgentMemoryBlock(id={self.id}, scope={self.scope!r}, "
            f"type={self.block_type!r}, label={self.label!r}, v={self.version})>"
        )
