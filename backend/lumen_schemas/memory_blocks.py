"""Pydantic schemas for the tiered agent memory endpoints (P2-1).

对应端点在 ``lumen_api/v1/memory.py`` 下(``/memory/blocks`` 前缀)。
schema 单独放一个文件,是为了让前端 OpenAPI codegen 能直接拿到强类型
——跟 M40.1 把 ``MemoryMessage`` / ``MemoryWriteResponse`` 从 router 里
挪出来是同一个理由。
"""
from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field


class MemoryBlockRead(BaseModel):
    """一条记忆块(读模型)。

    ``version`` / ``superseded_by`` 暴露版本链:``superseded_by`` 非空的
    行是旧版本,留档可审计。``invalidated_at`` 非空表示这条记忆已被语义
    失效(**没有删除**)。
    """

    id: int
    scope: str
    scope_key: str
    block_type: str
    label: str
    content: str
    description: Optional[str] = None
    limit_chars: Optional[int] = None
    version: int = 1
    superseded_by: Optional[int] = None
    invalidated_at: Optional[datetime] = None
    invalidated_reason: Optional[str] = None
    session_id: Optional[str] = None
    turn_id: Optional[str] = None
    source: str = "agent"
    content_ref: Optional[str] = None
    importance: int = 5
    created_at: Optional[datetime] = None


class MemoryBlockWriteRequest(BaseModel):
    """写一条记忆。

    - ``block_type = "core"`` → **replace** 语义:同一个
      (scope, scope_key, label) 的旧版本被取代,version +1。
    - ``block_type = "recall" | "archival"`` → **append** 语义,永不覆盖。

    ``scope`` 必须是 agent / user / task_class / session 之一。``scope_key``
    的含义随 scope 变化,服务端会校验归属(见 router 里的
    ``resolve_scope``)—— 用户不能往别人的 agent / user scope 里写。
    """

    scope: str = Field(description="agent / user / task_class / session")
    scope_key: Optional[str] = Field(
        default=None,
        description=(
            "agent_id / user_id / 任务类名 / conversation_id。"
            "scope=user 时可省略(强制用当前用户),其它 scope 必填"
        ),
    )
    block_type: str = Field(default="archival", description="core / recall / archival")
    label: str = Field(description="块标签(core 层通常是 human / persona / task)")
    content: str = Field(description="块内容")
    description: Optional[str] = Field(default=None, description="何时该改这个块")
    limit_chars: Optional[int] = Field(default=None, ge=1, description="字符上限")
    source: str = Field(
        default="agent",
        description=(
            "来源标签 —— **已废弃(S2)**:服务端一律按 ``api`` 记录。"
            "写入者身份由服务端判定,不能由调用方自称(否则调用方可以"
            "自称 ``user`` 来抬高信任级别)。字段保留只为兼容旧客户端,"
            "传什么都会被忽略"
        ),
    )
    session_id: Optional[str] = None
    turn_id: Optional[str] = None
    content_ref: Optional[str] = Field(default=None, description="大产物外置只留路径")
    importance: int = Field(default=5, ge=1, le=10, description="重要度 1..10")


class MemoryBlockSearchHit(BaseModel):
    """一条召回结果。

    ``block_id`` 是引用契约里的那个号 —— 答案引用记忆时要带上它
    (course lesson 07:检索必须返回 record id)。
    """

    block_id: int
    score: float
    relevance: float
    importance: float
    recency: float
    block: MemoryBlockRead


class MemoryBlockInvalidateRequest(BaseModel):
    """失效一条记忆的请求(不删除行)。"""

    reason: str = Field(default="", description="失效原因,比如「与新事实矛盾」")


class MemoryBlockSearchResponse(BaseModel):
    """召回结果 + 引用提示。"""

    hits: List[MemoryBlockSearchHit] = Field(default_factory=list)
    total: int = 0
    #: 引用契约:模型回答里应该用这些 id 引用记忆。
    citation_ids: List[int] = Field(default_factory=list)
