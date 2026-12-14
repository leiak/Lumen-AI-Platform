from datetime import datetime

from sqlalchemy import Integer, String, Text, DateTime, ForeignKey, JSON, Index
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func
from lumen_models.base import Base


class MCPServer(Base):
    """MCP Server configuration stored in database"""
    __tablename__ = "mcp_servers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    url: Mapped[str] = mapped_column(String(500), nullable=False)
    auth_token: Mapped[str | None] = mapped_column(String(500), nullable=True)  # Encrypted
    status: Mapped[str | None] = mapped_column(String(20), default="disconnected")  # connected, disconnected, error
    capabilities: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # Server capabilities
    config: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # Additional config
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_mcp_tenant_name", "tenant_id", "name", unique=True),
    )

    def __repr__(self):
        return f"<MCPServer(id={self.id}, name={self.name}, status={self.status})>"


class MCPTool(Base):
    """MCP Tool definition stored in database"""
    __tablename__ = "mcp_tools"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    server_id: Mapped[int] = mapped_column(Integer, ForeignKey("mcp_servers.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_schema: Mapped[dict] = mapped_column(JSON, nullable=False)  # JSON Schema for tool input
    output_schema: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # JSON Schema for tool output
    is_enabled: Mapped[int | None] = mapped_column(Integer, default=1)  # 1= enabled, 0=disabled
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_mcp_tool_tenant_server", "tenant_id", "server_id"),
        Index("idx_mcp_tool_name", "tenant_id", "name", unique=True),
    )

    def __repr__(self):
        return f"<MCPTool(id={self.id}, name={self.name})>"


class MCPToolExecution(Base):
    """MCP Tool execution log for debugging and analytics"""
    __tablename__ = "mcp_tool_executions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[int] = mapped_column(Integer, ForeignKey("tenants.id"), nullable=False, index=True)
    tool_id: Mapped[int] = mapped_column(Integer, ForeignKey("mcp_tools.id"), nullable=False)
    server_id: Mapped[int] = mapped_column(Integer, ForeignKey("mcp_servers.id"), nullable=False)
    input_data: Mapped[dict] = mapped_column(JSON, nullable=False)
    output_data: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str | None] = mapped_column(String(20), default="pending")  # pending, success, error
    execution_time_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("idx_mcp_exec_tenant_tool", "tenant_id", "tool_id"),
        Index("idx_mcp_exec_created", "created_at"),
    )

    def __repr__(self):
        return f"<MCPToolExecution(id={self.id}, tool_id={self.tool_id}, status={self.status})>"
