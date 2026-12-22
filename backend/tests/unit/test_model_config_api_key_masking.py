"""模型配置的 API Key 脱敏 + 租户过滤回归测试。

⚠️ 2026-12-22 隔离审查 P0-2:

``GET /models/`` 之前把**明文** ``api_key`` 回给任何已认证用户。模型
配置是全局资源(``tenant_id=NULL``,平台管理员维护),读取权限却是
「任何已认证用户」—— 于是同租户的普通用户能拿到平台级 LLM 供应商的
API Key 明文。

修法:

1. ``ModelConfigResponse`` 不再回传明文 ``api_key``(``exclude=True``),
   只给 ``api_key_masked``(****后 4 位);
2. ``list_models`` / ``get_model`` 显式按
   「本租户的 + 全局内置的」过滤 —— 目前所有配置都是 ``tenant_id=NULL``,
   所以行为不变,但将来出现租户私有配置时不会漏。
"""

from __future__ import annotations

from datetime import datetime
from unittest.mock import MagicMock

import pytest


def _fake_row(api_key: str | None = "sk-supersecret1234", tenant_id: int | None = None):
    """构造一个「长得像 ORM row」的假对象。"""
    row = MagicMock()
    row.id = 7
    row.name = "fake-openai"
    row.model_type = "openai"
    row.model_name = "gpt-4o"
    row.base_url = "https://api.example.com"
    row.api_key = api_key
    # ORM row 上**没有** api_key_masked 这个列 —— 显式置 None,
    # 免得 MagicMock 自动造一个属性出来(那会被 from_attributes 当成真值)。
    row.api_key_masked = None
    row.api_version = None
    row.temperature = 0.7
    row.max_tokens = 4096
    row.timeout = 120
    row.is_default = False
    row.is_active = True
    row.is_chat = True
    row.is_embedding = False
    row.is_image_generation = False
    row.is_tts = False
    row.is_subtitle_generation = False
    row.is_video = False
    row.is_verifier = False
    row.description = None
    row.tenant_id = tenant_id
    row.created_at = datetime(2026, 1, 1)
    row.updated_at = datetime(2026, 1, 1)
    return row


# ---------------------------------------------------------------------------
# mask_api_key
# ---------------------------------------------------------------------------

def test_mask_api_key_hides_all_but_last_four():
    from lumen_schemas.model_config import mask_api_key

    assert mask_api_key("sk-supersecret1234") == "********1234"
    assert "supersecret" not in (mask_api_key("sk-supersecret1234") or "")


def test_mask_api_key_short_and_empty():
    from lumen_schemas.model_config import mask_api_key

    assert mask_api_key(None) is None
    assert mask_api_key("") is None
    # 长度 <= 4 —— 全遮
    assert mask_api_key("abc") == "***"
    assert mask_api_key("abcd") == "****"


# ---------------------------------------------------------------------------
# 响应模型
# ---------------------------------------------------------------------------

def test_response_model_drops_plaintext_api_key():
    from lumen_schemas.model_config import ModelConfigResponse

    parsed = ModelConfigResponse.model_validate(_fake_row())
    dumped = parsed.model_dump(mode="json")

    assert "api_key" not in dumped, "响应里不该再有明文 api_key"
    assert dumped["api_key_masked"] == "********1234"


def test_response_model_jsonable_encoder_drops_plaintext_api_key():
    """FastAPI 序列化走 jsonable_encoder —— 那里也不能漏。"""
    from fastapi.encoders import jsonable_encoder
    from lumen_schemas.model_config import ModelConfigResponse

    encoded = jsonable_encoder(ModelConfigResponse.model_validate(_fake_row()))
    assert "api_key" not in encoded
    assert encoded["api_key_masked"] == "********1234"


def test_response_model_without_api_key():
    from lumen_schemas.model_config import ModelConfigResponse

    parsed = ModelConfigResponse.model_validate(_fake_row(api_key=None))
    assert parsed.api_key_masked is None


# ---------------------------------------------------------------------------
# endpoint 层
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_list_models_response_has_no_plaintext_api_key():
    from lumen_api.v1.models import list_models

    db = MagicMock()
    query = MagicMock()
    db.query.return_value = query
    query.filter.return_value = query
    query.count.return_value = 1
    query.order_by.return_value = query
    query.slice.return_value.all.return_value = [_fake_row()]

    result = await list_models(
        page=1, page_size=10,
        current_user=MagicMock(tenant_id=1), db=db,
    )

    dumped = result.data[0].model_dump(mode="json")
    assert "api_key" not in dumped
    assert dumped["api_key_masked"] == "********1234"


@pytest.mark.asyncio
async def test_list_models_filters_by_tenant_or_global():
    """查询必须带上「本租户 + 全局内置」的谓词。"""
    from lumen_api.v1.models import list_models
    from lumen_models.model_config import ModelConfig

    db = MagicMock()
    query = MagicMock()
    db.query.return_value = query
    query.filter.return_value = query
    query.count.return_value = 0
    query.order_by.return_value = query
    query.slice.return_value.all.return_value = []

    await list_models(
        page=1, page_size=10,
        current_user=MagicMock(tenant_id=1), db=db,
    )

    # 收集所有 filter 调用的参数,断言里面出现了 tenant_id 谓词
    seen = []
    for call in query.filter.call_args_list:
        seen.extend(call.args)

    tenant_predicates = [arg for arg in seen if "tenant_id" in str(arg)]
    assert tenant_predicates, (
        f"list_models 的查询里没有 tenant_id 谓词 —— 租户隔离漏了: {seen}"
    )
    # 并且要能看到 ModelConfig.tenant_id
    assert any("model_configs.tenant_id" in str(arg) for arg in seen), (
        f"tenant_id 谓词不是挂在 ModelConfig 上的: {seen}"
    )
    assert ModelConfig is not None
