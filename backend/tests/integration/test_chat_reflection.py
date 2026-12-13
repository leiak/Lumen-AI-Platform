"""End-to-end test: /chat/stream 的情节记忆写路径(P2-3b)。

钉住运行时接线的最后一环 —— **回合结束后真的把教训写进了情节记忆**:

1. 工具执行失败 → 回合结束 → 总结一条教训写进 ``agent_reflections``;
2. 教训落在请求指定的 ``task_class`` 作用域里(同类任务共享);
3. 这一回合算一次试次(TTL 按试次计数,不按墙钟);
4. 成功回合不产生教训(但照样记试次)。

模型调用整个被 mock 掉 —— 这里测的是接线,不是模型。
"""

from __future__ import annotations

import os
import sys
import uuid

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))


@pytest.fixture(autouse=True)
def _dispose_engine_after_test():
    """跟其它集成测试一致 —— 用完 dispose,别把 InnoDB 锁留给下一个。"""
    yield
    from lumen_core.database import engine
    import gc

    gc.collect()
    engine.dispose()


@pytest.fixture(scope="module", autouse=True)
def _ensure_tables():
    """建表 —— 幂等。"""
    from lumen_core.database import ensure_agent_reflections_tables

    ensure_agent_reflections_tables()


@pytest.fixture
def client():
    """裸 FastAPI 测试客户端。"""
    from lumen_main import app

    return TestClient(app)


@pytest.fixture
def auth_client(client):
    """已登录的客户端 —— admin/admin123(默认种子账号)。"""
    response = client.post(
        "/api/v1/auth/login",
        data={"username": "admin", "password": "admin123"},
    )
    assert response.status_code == 200, f"login failed: {response.text}"
    token = response.json().get("data", {}).get("access_token")
    assert token, f"no access_token in login response: {response.text}"
    client.headers["Authorization"] = f"Bearer {token}"
    return client


@pytest.fixture
def task_class():
    """独享的任务类名 —— 避免跟别的测试串。"""
    return f"test-chat-reflect-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def cleanup(task_class):
    """清掉本次写进情节记忆的行(dev DB 不能留垃圾)。"""
    yield
    from lumen_core.database import SessionLocal
    from lumen_models.reflection import AgentReflection, AgentReflectionCounter

    db = SessionLocal()
    try:
        db.query(AgentReflection).filter(
            AgentReflection.task_class.startswith(task_class)
        ).delete(synchronize_session=False)
        db.query(AgentReflectionCounter).filter(
            AgentReflectionCounter.scope_key.startswith(task_class)
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _fake_stream(tool_step=None, chunks=("好的",), capture=None):
    """伪造 ``ChatService.stream_chat_messages`` —— 一个异步生成器。"""

    async def _stream(self, messages, **kwargs):  # noqa: ANN001
        if capture is not None:
            capture.append(list(messages))
        on_tool_step = kwargs.get("on_tool_step")
        if on_tool_step is not None and tool_step is not None:
            on_tool_step(tool_step)
        for chunk in chunks:
            yield chunk

    return _stream


def _rows(task_class):
    """读这个任务类下的教训。"""
    from lumen_core.database import SessionLocal
    from lumen_models.reflection import AgentReflection

    db = SessionLocal()
    try:
        return (
            db.query(AgentReflection)
            .filter(AgentReflection.task_class == task_class)
            .all()
        )
    finally:
        db.close()


def _trial_seq(task_class):
    """读这个任务类的试次计数。"""
    from lumen_core.database import SessionLocal
    from lumen_models.reflection import AgentReflectionCounter

    db = SessionLocal()
    try:
        row = (
            db.query(AgentReflectionCounter)
            .filter(AgentReflectionCounter.scope_key == task_class)
            .first()
        )
        return int(row.trial_seq) if row is not None else 0
    finally:
        db.close()


def test_工具失败会写下一条教训(auth_client, task_class, cleanup, monkeypatch):
    """回合里工具报错 → 收尾时总结一条教训进情节记忆。"""
    from lumen_services import chat_service

    monkeypatch.setattr(
        chat_service.ChatService,
        "stream_chat_messages",
        _fake_stream(
            tool_step={
                "index": 0,
                "name": "skill_24_text2sql",
                "call_id": "call-1",
                "args": {"sql": "select 1"},
                "ok": False,
                "error": "TypeError: unexpected keyword argument 'order_total'",
                "duration_ms": 12,
                "result_preview": "",
            }
        ),
    )

    res = auth_client.post(
        "/api/v1/chat/stream",
        json={
            "message": "查一下本月销售额",
            "task_class": task_class,
            "stream": True,
        },
    )
    assert res.status_code == 200, res.text

    rows = _rows(task_class)
    assert len(rows) == 1, f"应当写入一条教训,实际 {len(rows)} 条"
    row = rows[0]
    assert row.scope == "task_class"
    assert row.failure_kind == "tool_error"
    assert "skill_24_text2sql" in row.content
    # 教训本身不能含密钥 —— 内容由确定性模板生成,天然满足。
    assert "sk-" not in row.content


def test_成功回合不产生教训但照样记试次(auth_client, task_class, cleanup, monkeypatch):
    from lumen_services import chat_service

    monkeypatch.setattr(
        chat_service.ChatService,
        "stream_chat_messages",
        _fake_stream(tool_step=None, chunks=("本月销售额 120 万",)),
    )

    res = auth_client.post(
        "/api/v1/chat/stream",
        json={
            "message": "查一下本月销售额",
            "task_class": task_class,
            "stream": True,
        },
    )
    assert res.status_code == 200, res.text

    assert _rows(task_class) == [], "成功回合不该产生教训"
    assert _trial_seq(task_class) == 1, "成功也是一次试次 —— 否则教训永不过期"


def test_外部故障不写教训(auth_client, task_class, cleanup, monkeypatch):
    """网络抖动跟 agent 行为无关 —— 按课程要求不反思。"""
    from lumen_services import chat_service

    monkeypatch.setattr(
        chat_service.ChatService,
        "stream_chat_messages",
        _fake_stream(
            tool_step={
                "index": 0,
                "name": "skill_30_http",
                "call_id": "call-1",
                "args": {},
                "ok": False,
                "error": "Read timed out",
                "duration_ms": 30000,
                "result_preview": "",
            }
        ),
    )

    res = auth_client.post(
        "/api/v1/chat/stream",
        json={
            "message": "查一下本月销售额",
            "task_class": task_class,
            "stream": True,
        },
    )
    assert res.status_code == 200, res.text

    assert _rows(task_class) == [], "外部故障不该进情节记忆"
    assert _trial_seq(task_class) == 1, "试次照样记"


def test_下一轮同类任务能读到上一轮的教训(
    auth_client, task_class, cleanup, monkeypatch
):
    """写 → 读闭环:教训进了 prompt,同类任务下次就能避开同样的错。"""
    from lumen_services import chat_service

    # 第一轮:工具失败 → 写进一条教训。
    monkeypatch.setattr(
        chat_service.ChatService,
        "stream_chat_messages",
        _fake_stream(
            tool_step={
                "index": 0,
                "name": "skill_24_text2sql",
                "call_id": "call-1",
                "args": {},
                "ok": False,
                "error": "TypeError: unexpected keyword argument 'order_total'",
                "duration_ms": 12,
                "result_preview": "",
            }
        ),
    )
    res = auth_client.post(
        "/api/v1/chat/stream",
        json={"message": "查一下本月销售额", "task_class": task_class, "stream": True},
    )
    assert res.status_code == 200, res.text
    assert len(_rows(task_class)) == 1

    # 第二轮:同类任务 —— 教训应该被拼进 prompt。
    captured = []
    monkeypatch.setattr(
        chat_service.ChatService,
        "stream_chat_messages",
        _fake_stream(tool_step=None, chunks=("120 万",), capture=captured),
    )
    res = auth_client.post(
        "/api/v1/chat/stream",
        json={
            "message": "再查一下本月销售额",
            "task_class": task_class,
            "stream": True,
        },
    )
    assert res.status_code == 200, res.text

    assert captured, "模型压根没被调用"
    system_text = "\n".join(str(getattr(m, "content", "")) for m in captured[0])
    assert "【以往教训】" in system_text
    assert "skill_24_text2sql" in system_text


def test_别的任务类读不到这条教训(auth_client, task_class, cleanup, monkeypatch):
    """作用域隔离 —— 教训按任务类共享,不跨任务类扩散。"""
    from lumen_services import chat_service

    monkeypatch.setattr(
        chat_service.ChatService,
        "stream_chat_messages",
        _fake_stream(
            tool_step={
                "index": 0,
                "name": "skill_24_text2sql",
                "call_id": "call-1",
                "args": {},
                "ok": False,
                "error": "TypeError: boom",
                "duration_ms": 12,
                "result_preview": "",
            }
        ),
    )
    res = auth_client.post(
        "/api/v1/chat/stream",
        json={"message": "查一下本月销售额", "task_class": task_class, "stream": True},
    )
    assert res.status_code == 200, res.text

    captured = []
    monkeypatch.setattr(
        chat_service.ChatService,
        "stream_chat_messages",
        _fake_stream(tool_step=None, chunks=("120 万",), capture=captured),
    )
    res = auth_client.post(
        "/api/v1/chat/stream",
        json={
            "message": "再查一下本月销售额",
            "task_class": f"{task_class}-别的类",
            "stream": True,
        },
    )
    assert res.status_code == 200, res.text

    assert captured, "模型压根没被调用"
    system_text = "\n".join(str(getattr(m, "content", "")) for m in captured[0])
    assert "【以往教训】" not in system_text
