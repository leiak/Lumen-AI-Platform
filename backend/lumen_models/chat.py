from typing import List

from sqlalchemy import String, Text, Integer, ForeignKey, DateTime
from sqlalchemy.orm import Mapped, mapped_column, relationship
from datetime import datetime
from lumen_models.base import BaseModel
# 注意:AgentRun Table 已在 lumen_main.py:135 显式 import 注册到
# Base.metadata,本模块无需重复 import。M39 T1.6 期间曾在此处手动
# ``from lumen_models.agent_team_run import AgentRun`` 是因为
# lumen_main.py 没注册,query compile 时 NoReferencedTableError;
# T1.7 已挪到 lumen_main,这里删掉(注释保留便于后续读 chat.py 的人
# 理解 FK 解析时序)。

class Conversation(BaseModel):
    __tablename__ = "conversations"

    title: Mapped[str | None] = mapped_column(String(200))
    # user_id is now nullable to accommodate EXTERNAL chats
    # (see ExternalChat spec § 4.3). Internal flows always set it;
    # external flows leave it NULL and fill external_app_id +
    # external_visitor_id instead. The service layer enforces the
    # mutual-exclusion invariant (internal: user_id NOT NULL AND both
    # external_*_id IS NULL; external: user_id IS NULL AND both
    # external_*_id NOT NULL).
    user_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False)
    agent_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("agents.id"))
    team_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("agent_teams.id"), nullable=True, index=True)
    external_app_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("external_apps.id"), nullable=True, index=True)
    external_visitor_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("external_visitors.id"), nullable=True, index=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # soft-delete timestamp; None = active
    # 关联最近一次 team run,NULL = 单 Agent 旧对话;chat UI 用于展示 "last run" 状态/时间跳转/计数
    last_run_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("agent_team_runs.id"), nullable=True)

    messages: Mapped[List["Message"]] = relationship("Message", back_populates="conversation", cascade="all, delete-orphan")

class Message(BaseModel):
    __tablename__ = "messages"

    conversation_id: Mapped[int] = mapped_column(Integer, ForeignKey("conversations.id"), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)  # user, assistant, system
    content: Mapped[str] = mapped_column(Text, nullable=False)
    msg_metadata: Mapped[str | None] = mapped_column(Text)  # JSON string
    # 关联产生本条 message 的 team run,NULL = 单 Agent 旧消息;用于 time-travel 拉取某次 run 的全部消息
    run_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("agent_team_runs.id"), nullable=True, index=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=datetime.utcnow)

    conversation: Mapped["Conversation"] = relationship("Conversation", back_populates="messages")
