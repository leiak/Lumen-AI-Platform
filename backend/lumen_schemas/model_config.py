from __future__ import annotations

from pydantic import BaseModel, Field, ConfigDict, field_validator, model_validator
from typing import Optional, Any, Dict, List
from datetime import datetime


def mask_api_key(raw: Optional[str]) -> Optional[str]:
    """把 API Key 脱敏成「****后 4 位」。

    ⚠️ 2026-12-22:``GET /models/`` 之前会把 **明文** ``api_key`` 回给
    任何已认证用户 —— 隔离审查 P0-2。模型配置是全局的(``tenant_id=NULL``),
    所以这不只是跨租户泄漏,而是「租户内任意普通用户都能拿到平台级的
    LLM 供应商密钥」。响应改成只回脱敏值。

    脱敏规则:保留末尾 4 位,其余一律 ``*``;长度不足 4 位就全遮。
    """
    if not raw:
        return None
    if len(raw) <= 4:
        return "*" * len(raw)
    return "*" * 8 + raw[-4:]


class ModelConfigBase(BaseModel):
    """Base schema with protected_namespaces disabled to allow model_type/model_name"""
    model_config = {"protected_namespaces": ()}

    name: str = Field(..., description="Config name")
    model_type: str = Field(..., description="ollama/openai/anthropic/zhipu/minimax")
    model_name: str = Field(..., description="Model name like qwen2.5, gpt-4o")
    base_url: Optional[str] = Field(None, description="API base URL")
    api_key: Optional[str] = Field(None, description="API key")
    api_version: Optional[str] = Field(None, description="API version")
    temperature: float = Field(0.7, ge=0, le=2, description="Default temperature")
    max_tokens: int = Field(4096, gt=0, description="Max output tokens")
    timeout: int = Field(120, gt=0, description="Request timeout")
    is_default: bool = Field(False, description="Is default model")
    is_chat: bool = Field(True, description="Usable as a chat model")
    is_embedding: bool = Field(False, description="Usable as an embedding model")
    is_image_generation: bool = Field(False, description="Usable as an image generation model")
    is_tts: bool = Field(False, description="M35: Usable as a TTS (text-to-speech) model")
    is_subtitle_generation: bool = Field(False, description="M35: Usable as a subtitle generation model")
    is_video: bool = Field(False, description="M36: Usable as a video generation model (Kling/Sora/Veo future)")
    is_verifier: bool = Field(False, description="P1-3: Usable as the tool-grounding verifier (critic) model")
    description: Optional[str] = Field(None, description="Model description")

    # Legacy rows inserted before the ORM `default=False` was applied (or
    # rows written via raw SQL scripts like `scripts/init_dev_db.py`) can
    # have `is_default = NULL` in MySQL. Pydantic's strict bool validator
    # rejects None, which made `GET /models/` return 500 and the admin
    # page render empty. Coerce None → False here so the response stays
    # `bool`-typed (frontend types are unaffected) and existing API
    # contracts hold. `is_default = False` means "not the default
    # model", which is semantically what a NULL already expressed.
    @field_validator("is_default", mode="before")
    @classmethod
    def _coerce_is_default(cls, v: Any) -> Any:
        return False if v is None else v

    # 跟 is_default 同套路:`model_configs.temperature/max_tokens/timeout` 三列
    # 允许 NULL(早期 row 没填),Pydantic 严格 float/int 校验 None 会让
    # `GET /models/` 整 endpoint 500 — workflow designer LLM 节点的 ModelSelector
    # 因此加载不出任何模型。None/0 都兜底成 Field 默认值(0.7 / 4096 / 120),
    # 响应保持类型对齐前端 TS,不改 schema 字段语义。
    # 2026-09-14 follow-up:dev DB 里 ``nomic-embed-text`` (id=4) 的
    # ``max_tokens=0`` 是 init_dev_db seed 时漏填字段导致的(inline
    # ``ModelConfig(...)`` 构造没设 max_tokens,column default 0),
    # 不是 NULL 触发 500 而是 0 撞 ``Field(gt=0)`` 触发 500 → 前端
    # agent 编辑下拉加载不到任何 model。把 0 一并兜底。
    # P1-3:``is_verifier`` 是后加的列 —— 老行 / 手写 SQL seed 的行可能是
    # NULL,严格 bool 校验会让整个 ``GET /models/`` 500。跟 is_default 同套路
    # 兜底成 False(语义上就是"不是校验器模型")。
    @field_validator("is_verifier", mode="before")
    @classmethod
    def _coerce_is_verifier(cls, v: Any) -> Any:
        return False if v is None else v

    @field_validator("temperature", "max_tokens", "timeout", mode="before")
    @classmethod
    def _coerce_optional_defaults(cls, v: Any, info: Any) -> Any:
        defaults = {"temperature": 0.7, "max_tokens": 4096, "timeout": 120}
        if v is None or (info.field_name in ("max_tokens", "timeout") and v == 0):
            # temperature=0 是合法值(精确模式)只兜 None;
            # max_tokens/timeout 不能 0 (Field gt=0) 兜 None + 0。
            return defaults[info.field_name]
        return v


class ModelConfigCreate(ModelConfigBase):
    pass


class ModelConfigUpdate(BaseModel):
    model_config = {"protected_namespaces": ()}

    name: Optional[str] = None
    model_type: Optional[str] = None
    model_name: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    api_version: Optional[str] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    timeout: Optional[int] = None
    is_default: Optional[bool] = None
    is_active: Optional[bool] = None
    is_chat: Optional[bool] = None
    is_embedding: Optional[bool] = None
    is_image_generation: Optional[bool] = None
    is_tts: Optional[bool] = None
    is_subtitle_generation: Optional[bool] = None
    is_video: Optional[bool] = None
    is_verifier: Optional[bool] = None
    description: Optional[str] = None


class ModelConfigResponse(ModelConfigBase):
    """模型配置的**响应**模型。

    ⚠️ 2026-12-22:不再回传明文 ``api_key``。

    模型配置是全局资源(``tenant_id=NULL``,平台管理员维护),但
    ``GET /models/`` 的读取权限是「任何已认证用户」—— 于是同租户的
    普通用户能拿到平台级 LLM 供应商的 API Key 明文。响应改成只给
    ``api_key_masked``(末尾 4 位)。

    ``api_key`` 字段保留在 schema 里但标成 ``exclude=True`` +
    ``writeOnly``:``exclude`` 让它在序列化时消失(响应里永远没有
    明文),``writeOnly`` 让 OpenAPI codegen 知道这是「只写」字段,
    生成的客户端类型不会把它当响应字段。
    """

    model_config = ConfigDict(from_attributes=True)

    api_key: Optional[str] = Field(
        None,
        exclude=True,
        json_schema_extra={"writeOnly": True},
        description="API key(仅写入;响应永不回传明文)",
    )
    api_key_masked: Optional[str] = Field(
        None, description="脱敏后的 API Key(仅后 4 位)"
    )

    id: int
    is_active: bool
    tenant_id: Optional[int]
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _fill_api_key_masked(self) -> "ModelConfigResponse":
        # 从 ORM row 读进来的明文只在内存里存在一瞬 —— 序列化时被
        # exclude 掉,只留脱敏值。
        if self.api_key_masked is None:
            self.api_key_masked = mask_api_key(self.api_key)
        return self


# --- M40.1 quick wins: 2 个 SingleResponse[dict] leak 补 schema ---

class OllamaModelInfo(BaseModel):
    """M13: POST /models/import-from-ollama 单条 model entry。

    字段对齐 ``lumen_api/v1/models.py`` ``import_from_ollama`` 返回的
    ``models_out`` 字典。``size`` / ``modified_at`` / ``family`` 三个字段
    可能为 None(Ollama 老版本 /api/tags / /api/show 不返回),前端可空。
    """
    name: str
    size: Optional[int] = None
    modified_at: Optional[str] = None
    family: Optional[str] = None
    capabilities: List[str] = Field(default_factory=list)
    is_embedding_capable: bool = False
    is_chat_capable: bool = False
    exists_in_db: bool = False
    existing_config_id: Optional[int] = None


class OllamaImportResponse(BaseModel):
    """M40.1: POST /models/import-from-ollama 强类型响应(替代 SingleResponse[dict])。

    reachable=False 时 ``models`` 是空 list,``error_message`` 描述失败原因;
    reachable=True 时 ``models`` 是每条 ollama tag 的 enriched info。
    """
    base_url: str
    reachable: bool
    models: List[OllamaModelInfo] = Field(default_factory=list)
    error_message: Optional[str] = None


class BulkCreateRowResult(BaseModel):
    """M40.1: POST /models/bulk-create 单条 row 结局。

    - ``created``: 新 row 写入成功,``config`` 是 ``ModelConfigResponse.model_dump(mode="json")`` 序列化结果。
    - ``skipped``: 已有 (model_type, model_name) 命中,``existing_config_id`` 返回旧 row id。
    - ``error``: 该 row 出意外(一般是 DB constraint),``error`` 含人类可读消息。
    """
    requested_model_name: str
    status: str  # "created" | "skipped" | "error"
    reason: Optional[str] = None
    existing_config_id: Optional[int] = None
    config: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class BulkCreateModelsResponse(BaseModel):
    """M40.1: POST /models/bulk-create 强类型响应(替代 SingleResponse[dict])。"""
    results: List[BulkCreateRowResult]
