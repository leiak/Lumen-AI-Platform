"""``/chat/stream`` 复用会话的归属校验回归测试(跨用户 IDOR)。

**漏洞(2026-12-22 隔离审查发现)**:

``lumen_api/v1/chat.py`` 在复用已有会话时,查询条件只有
``Conversation.id == conv_id`` + ``Conversation.tenant_id == 当前租户``。
租户内任意用户只要拿到别人的 ``conversation_id``,就能:

1. **写穿透** —— 往对方的会话里写 user message / assistant message;
2. **读穿透** —— 把对方的全部历史当成 LLM history 注入 prompt,
   模型可能把对方的私密内容复述出来;
3. **覆盖标题** —— 把对方会话的标题改成自己消息的前 50 字。

修法:补 ``Conversation.user_id == current_user.id``,并且**查不到就直接
终止** —— 只加 filter 但不判空等于没修(filter 命中不了时 ``existing``
是 ``None``,代码却继续拿请求里的 ``conv_id`` 往下走)。

外部 widget(``lumen_api/v1/external/chat.py``)走的是**另一套**路由
(``_verify_external_conv``),按 ``(app_id, visitor_id)`` 隔离,不受本次
改动影响。
"""

from __future__ import annotations

import os
import sys
import uuid

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))


VICTIM_PASSWORD = "victim-pass-123"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _dispose_engine_after_test():
    """跟其它集成测试一致 —— 用完 dispose,别把 InnoDB 锁留给下一个。"""
    yield
    from lumen_core.database import engine
    import gc

    gc.collect()
    engine.dispose()


@pytest.fixture
def client():
    from lumen_main import app

    return TestClient(app)


@pytest.fixture
def victim_user():
    """被攻击的「受害者」用户 —— 租户 1。"""
    from lumen_core.database import SessionLocal
    from lumen_core.security import get_password_hash
    from lumen_models.tenant import Tenant
    from lumen_models.user import User

    db = SessionLocal()
    u = None
    try:
        tenant = db.query(Tenant).filter(Tenant.id == 1).first()
        if not tenant:
            tenant = Tenant(id=1, name="Default Tenant", code="default")
            db.add(tenant)
            db.commit()
            db.refresh(tenant)

        suffix = uuid.uuid4().hex[:8]
        u = User(
            username=f"idor_victim_{suffix}",
            email=f"idor_victim_{suffix}@test.local",
            hashed_password=get_password_hash(VICTIM_PASSWORD),
            tenant_id=1,
            is_active=True,
            is_superuser=True,
        )
        db.add(u)
        db.commit()
        db.refresh(u)
        yield u
    finally:
        try:
            if u is not None:
                db.delete(u)
                db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()


@pytest.fixture
def victim_conv(victim_user):
    """受害者自己的会话 + 里面一条消息。"""
    from lumen_core.database import SessionLocal
    from lumen_models.chat import Conversation, Message

    db = SessionLocal()
    try:
        conv = Conversation(
            title="受害者的私密会话",
            user_id=victim_user.id,
            tenant_id=victim_user.tenant_id,
        )
        db.add(conv)
        db.commit()
        db.refresh(conv)
        db.add(Message(
            conversation_id=conv.id, role="user", content="只有受害者知道的内容",
        ))
        db.commit()
        yield conv
    finally:
        try:
            # 删干净挂在这个会话上的日志,否则 conversations / messages
            # 的外键(llm_call_logs.conversation_id / message_id)会挡住删除。
            from lumen_models.agent_run import AgentRunRecord
            from lumen_models.llm_call_log import LLMCallLog

            db.query(LLMCallLog).filter(
                LLMCallLog.conversation_id == conv.id,
            ).delete(synchronize_session=False)
            db.query(AgentRunRecord).filter(
                AgentRunRecord.conversation_id == conv.id,
            ).delete(synchronize_session=False)
            db.query(Message).filter(
                Message.conversation_id == conv.id,
            ).delete(synchronize_session=False)
            db.query(Conversation).filter(
                Conversation.id == conv.id,
            ).delete(synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()


def _login(client, username: str, password: str) -> str:
    res = client.post(
        "/api/v1/auth/login",
        data={"username": username, "password": password},
    )
    assert res.status_code == 200, f"login failed: {res.text}"
    token = res.json().get("data", {}).get("access_token")
    assert token, f"no access_token in login response: {res.text}"
    return token


def _message_count(conv_id: int) -> int:
    from lumen_core.database import SessionLocal
    from lumen_models.chat import Message

    db = SessionLocal()
    try:
        return db.query(Message).filter(
            Message.conversation_id == conv_id,
        ).count()
    finally:
        db.close()


def _fake_inner(chunks=("好的",)):
    """伪造 inner chat model —— 只实现 astream。"""
    from unittest.mock import MagicMock

    inner = MagicMock()

    async def fake_astream(messages, **kwargs):  # noqa: ANN001
        for c in chunks:
            chunk = MagicMock()
            chunk.content = c
            chunk.tool_calls = []
            chunk.response_metadata = {}
            chunk.usage_metadata = None
            yield chunk

    inner.astream = fake_astream
    return inner


# ---------------------------------------------------------------------------
# 测试
# ---------------------------------------------------------------------------

def test_chat_stream_rejects_other_users_conversation(client, victim_conv):
    """同租户的另一用户传别人的 conversation_id → 拒绝,且不写入。"""
    # 攻击者 = 种子 admin(与受害者同租户、不同 user_id)
    attacker_token = _login(client, "admin", "admin123")

    before = _message_count(victim_conv.id)

    res = client.post(
        "/api/v1/chat/stream",
        headers={"Authorization": f"Bearer {attacker_token}"},
        json={
            "message": "窃取你的历史记录",
            "conversation_id": victim_conv.id,
            "stream": True,
        },
    )
    assert res.status_code == 200, res.text
    assert "无权访问" in res.text or "not accessible" in res.text, (
        f"应当拒绝跨用户复用会话,实际响应: {res.text[:600]}"
    )

    # 关键:受害者的会话里一条消息都不能多
    after = _message_count(victim_conv.id)
    assert after == before, (
        f"受害者的会话被写入了({before} → {after})—— 写穿透没堵住"
    )


def test_chat_stream_allows_own_conversation(
    client, victim_user, victim_conv, monkeypatch, agent_trace_cleanup
):
    """正向对照:会话主人自己用同一个 conversation_id → 正常放行。"""
    from lumen_services import chat_service
    from lumen_services.model_loader import LoggingChatModel

    monkeypatch.setattr(
        chat_service,
        "create_chat_model",
        lambda **kwargs: LoggingChatModel(
            _fake_inner(), model_type="openai", model_name="fake-model",
        ),
    )

    victim_token = _login(client, victim_user.username, VICTIM_PASSWORD)
    before = _message_count(victim_conv.id)

    res = client.post(
        "/api/v1/chat/stream",
        headers={"Authorization": f"Bearer {victim_token}"},
        json={
            "message": "自己的会话当然是能用的",
            "conversation_id": victim_conv.id,
            "stream": True,
        },
    )
    assert res.status_code == 200, res.text
    assert "无权访问" not in res.text, (
        f"会话主人自己用却被拒了 —— 归属校验写过头了: {res.text[:600]}"
    )

    after = _message_count(victim_conv.id)
    # 至少多一条(user message);助手回复也会落一条,所以不写死 +1。
    assert after >= before + 1, (
        f"会话主人的消息应该写进自己的会话({before} → {after})"
    )
