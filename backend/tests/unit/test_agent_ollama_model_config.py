"""回归测试:ollama 模型配置不该被当成「配置不完整」。

**Bug(2026-12-15 定位并修复)**:``AgentService.chat`` 里有一句
``if not model_config.base_url or not model_config.api_key: raise ValueError``,
无条件要求模型配置同时具备 base_url 和 api_key。但 ollama 走的是**本地
协议** —— base_url 可以留空(客户端默认 ``http://localhost:11434``),api_key
根本用不上。结果:绑到 ollama 模型的 agent 一 chat 就 ValueError,永远聊不了
天;SEMANTIC_COMPRESSION 的记忆摘要器(``agents/memory.py``)同理;admin 的
``PUT /agents/{id}/model`` 按 model_name 切模型时也会误报 422。

修法:新增 ``lumen_core.model_providers.provider_requires_credentials()``,
判据直接取自 ``MODEL_PROVIDERS`` 的 ``protocol`` 字段 —— 只有
``openai_compat`` 的 provider 才必须要 base_url + api_key。
"""
import os
import sys
import uuid
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from lumen_core.model_providers import (
    provider_requires_credentials,
    get_openai_compatible_providers,
)


# ---------------------------------------------------------------------------
# provider_requires_credentials —— 纯函数
# ---------------------------------------------------------------------------

def test_ollama_does_not_require_credentials():
    """ollama 是本地协议 —— base_url 可留空,api_key 用不上。"""
    assert provider_requires_credentials("ollama") is False


def test_openai_compatible_providers_require_credentials():
    """OpenAI 兼容端点(以及 anthropic / zhipu / minimax 等)两个字段缺一不可。"""
    for provider in get_openai_compatible_providers():
        assert provider_requires_credentials(provider) is True, provider
    # 兜底:至少覆盖 openai / anthropic 两个常见 provider
    assert provider_requires_credentials("openai") is True
    assert provider_requires_credentials("anthropic") is True


def test_unknown_provider_does_not_require_credentials():
    """未知 provider 不在这里拦 —— 交给 create_chat_model 报「不支持的类型」。"""
    assert provider_requires_credentials("some-unknown-thing") is False


# ---------------------------------------------------------------------------
# DB 辅助
# ---------------------------------------------------------------------------

@pytest.fixture
def db_session():
    from lumen_core.database import SessionLocal
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _make_model_config(db, *, model_type: str, base_url, api_key, is_active=True):
    """Create + commit a ModelConfig row。base_url / api_key 可以是 None。"""
    from lumen_models.model_config import ModelConfig

    suffix = uuid.uuid4().hex[:8]
    m = ModelConfig(
        name=f"ollama_mc_test_{suffix}",
        model_type=model_type,
        model_name=f"ollama-test-model-{suffix}",
        base_url=base_url,
        api_key=api_key,
        temperature=0.7,
        max_tokens=4096,
        timeout=120,
        is_default=False,
        is_active=is_active,
        is_chat=True,
        is_embedding=False,
    )
    db.add(m)
    db.commit()
    db.refresh(m)
    return m


def _make_agent(db, *, tenant_id: int, model_name: str):
    from lumen_models.agent import Agent

    suffix = uuid.uuid4().hex[:8]
    a = Agent(
        name=f"ollama_agent_test_{suffix}",
        description=None,
        prompt_template="hi",
        model_name=model_name,
        temperature=0,
        tenant_id=tenant_id,
        is_active=True,
        memory_policy="sliding_window",
        memory_window_size=20,
        memory_max_tokens=4000,
        memory_compression=False,
        tool_choice="auto",
        tool_choice_required=False,
        allowed_tools=[],
    )
    db.add(a)
    db.commit()
    db.refresh(a)
    return a


def _teardown(db, *rows):
    """Hard-delete helper —— 失败时不抛,别让 teardown 掩盖真实失败。"""
    for r in rows:
        try:
            db.delete(r)
            db.commit()
        except Exception:
            db.rollback()


def _fake_llm(response_text: str = "hello from ollama"):
    """一个只会 .invoke() 的假 LLM。"""
    llm = MagicMock()
    resp = MagicMock()
    resp.content = response_text
    llm.invoke.return_value = resp
    return llm


# ---------------------------------------------------------------------------
# AgentService.chat
# ---------------------------------------------------------------------------

def test_chat_with_ollama_config_without_credentials_succeeds(db_session):
    """ollama 配置的 base_url / api_key 都是 NULL —— agent 依然能 chat。"""
    from lumen_services.agent_service import AgentService

    tenant_id = 1
    mc = _make_model_config(
        db_session, model_type="ollama", base_url=None, api_key=None,
    )
    agent = _make_agent(db_session, tenant_id=tenant_id, model_name=mc.model_name)
    llm = _fake_llm()
    try:
        with patch(
            "lumen_services.agent_service.create_chat_model", return_value=llm
        ) as mock_create:
            out = AgentService().chat(
                db_session, agent_id=agent.id, tenant_id=tenant_id, message="hi",
            )
        assert out == "hello from ollama"
        # 模型确实是按 ollama 建的(base_url / api_key 都可以是 None)
        assert mock_create.call_args.kwargs["model_type"] == "ollama"
        assert mock_create.call_args.kwargs["base_url"] is None
    finally:
        _teardown(db_session, agent, mc)


def test_chat_with_openai_config_missing_api_key_still_raises(db_session):
    """OpenAI 兼容端点缺 api_key —— 仍然要报错(别把真问题放过去)。"""
    from lumen_services.agent_service import AgentService

    tenant_id = 1
    mc = _make_model_config(
        db_session, model_type="openai", base_url="https://api.example.com/v1",
        api_key=None,
    )
    agent = _make_agent(db_session, tenant_id=tenant_id, model_name=mc.model_name)
    try:
        with patch("lumen_services.agent_service.create_chat_model") as mock_create:
            with pytest.raises(ValueError) as exc:
                AgentService().chat(
                    db_session, agent_id=agent.id, tenant_id=tenant_id, message="hi",
                )
        assert "api_key" in str(exc.value)
        mock_create.assert_not_called()
    finally:
        _teardown(db_session, agent, mc)


# ---------------------------------------------------------------------------
# 记忆摘要器(agents/memory.py)—— 同一类判据
# ---------------------------------------------------------------------------

def test_memory_summarizer_accepts_ollama_config_without_credentials(db_session):
    """SEMANTIC_COMPRESSION 的摘要器也不该把 ollama 配置判成「不可用」。"""
    from lumen_services.agents.memory import summarize_for_compression

    tenant_id = 1
    mc = _make_model_config(
        db_session, model_type="ollama", base_url=None, api_key=None,
    )
    agent = _make_agent(db_session, tenant_id=tenant_id, model_name=mc.model_name)
    llm = _fake_llm("compressed summary")
    try:
        with patch(
            "lumen_services.model_loader.create_chat_model", return_value=llm
        ) as mock_create:
            out = summarize_for_compression(
                db_session, agent, [{"role": "user", "content": "hello"}],
            )
        assert out == "compressed summary"
        assert mock_create.call_args.kwargs["model_type"] == "ollama"
    finally:
        _teardown(db_session, agent, mc)


# ---------------------------------------------------------------------------
# PUT /agents/{id}/model —— admin 按 model_name 切模型
# ---------------------------------------------------------------------------

@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from lumen_main import app
    return TestClient(app)


def _make_admin(db, *, tenant_id: int):
    from lumen_core.security import get_password_hash
    from lumen_models.user import User

    suffix = uuid.uuid4().hex[:8]
    u = User(
        username=f"ollama_mc_admin_{suffix}",
        email=f"ollama_mc_admin_{suffix}@test.local",
        hashed_password=get_password_hash("x"),
        tenant_id=tenant_id,
        is_active=True,
        is_superuser=True,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _override_admin(user):
    """把 get_current_user / require_admin 都指向这个 admin 用户。"""
    from lumen_api.v1.auth import get_current_user, require_admin
    from lumen_main import app

    def _stub():
        return user

    app.dependency_overrides[get_current_user] = _stub
    app.dependency_overrides[require_admin] = _stub

    def _teardown():
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(require_admin, None)
    return _teardown


def test_update_agent_model_by_name_ollama_without_credentials_200(client, db_session):
    """ollama 配置的 base_url / api_key 都是 NULL —— admin 切模型照样 200。"""
    tenant_id = 1
    mc = _make_model_config(
        db_session, model_type="ollama", base_url=None, api_key=None,
    )
    agent = _make_agent(db_session, tenant_id=tenant_id, model_name="old-model")
    admin = _make_admin(db_session, tenant_id=tenant_id)

    teardown = _override_admin(admin)
    try:
        r = client.put(
            f"/api/v1/agents/{agent.id}/model",
            json={"model_name": mc.model_name},
        )
        assert r.status_code == 200, r.text
        body = r.json()["data"]
        assert body["changed"] is True
        assert body["new_model_name"] == mc.model_name
    finally:
        _teardown(db_session, mc, agent, admin)
        teardown()


def test_update_agent_model_by_name_openai_missing_api_key_422(client, db_session):
    """OpenAI 兼容端点缺 api_key —— 仍然 422(别把真问题放过去)。"""
    tenant_id = 1
    mc = _make_model_config(
        db_session, model_type="openai", base_url="https://api.example.com/v1",
        api_key=None,
    )
    agent = _make_agent(db_session, tenant_id=tenant_id, model_name="old-model")
    admin = _make_admin(db_session, tenant_id=tenant_id)

    teardown = _override_admin(admin)
    try:
        r = client.put(
            f"/api/v1/agents/{agent.id}/model",
            json={"model_name": mc.model_name},
        )
        assert r.status_code == 422, r.text
        assert "api_key" in r.json()["detail"]
    finally:
        _teardown(db_session, mc, agent, admin)
        teardown()
