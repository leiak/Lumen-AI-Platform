from sqlalchemy import Computed, Index, Integer, String, Boolean, Text, Float
from sqlalchemy.orm import Mapped, mapped_column
from lumen_models.base import BaseModel


class ModelConfig(BaseModel):
    """AI model configuration"""
    __tablename__ = "model_configs"

    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="Config name")
    model_type: Mapped[str] = mapped_column(
        String(50), nullable=False, comment="ollama/openai/anthropic/zhipu/minimax"
    )
    model_name: Mapped[str] = mapped_column(
        String(100), nullable=False, comment="Model name like gpt-4o, qwen2.5"
    )
    base_url: Mapped[str | None] = mapped_column(
        String(500), nullable=True, comment="API base URL"
    )
    api_key: Mapped[str | None] = mapped_column(
        String(200), nullable=True, comment="API key (encrypted)"
    )
    api_version: Mapped[str | None] = mapped_column(
        String(50), nullable=True, comment="API version"
    )
    temperature: Mapped[float | None] = mapped_column(
        Float, default=0.7, comment="Default temperature"
    )
    max_tokens: Mapped[int | None] = mapped_column(
        Integer, default=4096, comment="Max output tokens"
    )
    timeout: Mapped[int | None] = mapped_column(
        Integer, default=120, comment="Request timeout in seconds"
    )
    is_default: Mapped[bool | None] = mapped_column(
        Boolean, default=False, comment="Is default model"
    )
    is_active: Mapped[bool | None] = mapped_column(
        Boolean, default=True, comment="Is active"
    )
    is_chat: Mapped[bool | None] = mapped_column(
        Boolean, default=True, comment="Usable as a chat model"
    )
    is_embedding: Mapped[bool | None] = mapped_column(
        Boolean, default=False, comment="Usable as an embedding model"
    )
    is_image_generation: Mapped[bool | None] = mapped_column(
        Boolean, default=False, comment="Usable as an image generation model"
    )
    is_tts: Mapped[bool | None] = mapped_column(
        Boolean, default=False, comment="M35: Usable as a TTS (text-to-speech) model"
    )
    is_subtitle_generation: Mapped[bool | None] = mapped_column(
        Boolean, default=False, comment="M35: Usable as a subtitle generation model"
    )
    is_video: Mapped[bool | None] = mapped_column(
        Boolean,
        default=False,
        comment="M36: Usable as a video generation model (Kling/Sora/Veo future)",
    )
    tenant_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="Tenant ID (null for global)"
    )
    description: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="Model description"
    )

    # Phase 1 Group A 3.4 (2026-09-04):VIRTUAL GENERATED 列,把
    # ``(tenant_id, model_type, model_name)`` 复合 UNIQUE 转成
    # ``(tenant_id, model_configs_dedup_key)`` —— active 行 =
    # ``<model_type>|<model_name>``,软删行 = NULL;UNIQUE on dedup 列
    # 实现"软删后 (type, model_name) 可复用"。VARCHAR(300) 留余量
    # (50 + 1 + 100 ≈ 151 字符)。
    model_configs_dedup_key: Mapped[str | None] = mapped_column(
        String(300),
        Computed(
            "CASE WHEN is_active = 1 "
            "THEN CONCAT_WS('|', model_type, model_name) "
            "ELSE NULL END",
            persisted=False,
        ),
        nullable=True,
        comment="Phase 1 3.4 dedup key for soft-delete UNIQUE",
    )

    # Phase 1 Group A 3.4:UNIQUE(tenant_id, model_type, model_name) 落在
    # dedup 列上,索引名沿用迁移脚本
    # ``ensure_model_configs_unique_dedup`` 的
    # ``uq_model_configs_tenant_type_name``,保证 create_tables() 建出来
    # 的库和 ensure_*() 迁移过的库是同一套 schema。
    __table_args__ = (
        Index(
            "uq_model_configs_tenant_type_name",
            "tenant_id",
            "model_configs_dedup_key",
            unique=True,
        ),
        # 基列查询索引(原 UNIQUE(tenant_id, model_type, model_name) 顺带服务查)
        Index(
            "ix_model_configs_type_name_lookup",
            "tenant_id",
            "model_type",
            "model_name",
        ),
    )
