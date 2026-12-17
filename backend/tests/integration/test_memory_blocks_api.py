"""API tests for the tiered agent memory endpoints (P2-1).

覆盖 ``/memory/blocks`` 这一组端点的契约:

- core 写入是 **replace** 语义(version +1,旧版本留档);
- recall / archival 写入是 **append** 语义(永不覆盖);
- 检索必须显式给 scope —— 没有"搜全部作用域"的入口;
- 失效是 idempotent 的,第二次调用返回 409;
- **scope 归属校验**:不能写别人的 user scope,也不能操作别人租户的 agent。
"""
import os
import sys
import uuid

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))


@pytest.fixture(autouse=True)
def _dispose_engine_after_test():
    """测试结束 dispose engine —— 别让 session 持有 InnoDB 锁。"""
    yield
    from lumen_core.database import engine
    import gc

    gc.collect()
    engine.dispose()


@pytest.fixture(scope="module")
def client():
    from lumen_main import app

    return TestClient(app)


@pytest.fixture
def auth_client(client):
    """带鉴权头的 client。

    **不走 ``/api/v1/auth/login``** —— 那个端点限流 10/min per IP,全量跑
    测时配额很容易被别的用例吃光,一 429 就把本模块所有用例打成 ERROR
    (setup error,不是断言失败)。这里直接签 JWT,和
    ``test_eval_datasets_router.py`` 同一套路。
    """
    from lumen_core.database import SessionLocal
    from lumen_core.security import create_access_token
    from lumen_models.user import User

    db = SessionLocal()
    try:
        user = db.query(User).filter(User.tenant_id == 1).first()
    finally:
        db.close()
    assert user is not None, "tenant 1 里没有用户,测试无法鉴权"
    token = create_access_token(data={"sub": user.username})
    client.headers["Authorization"] = f"Bearer {token}"
    return client


@pytest.fixture
def agent_id(auth_client):
    """造一个 agent,给 agent scope 的用例用。"""
    from lumen_core.database import SessionLocal
    from tests.conftest import make_agent

    db = SessionLocal()
    try:
        agent = make_agent(
            db, tenant_id=1, name=f"mem_test_{uuid.uuid4().hex[:6]}"
        )
        yield agent.id
    finally:
        try:
            db.delete(agent)
            db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()


@pytest.fixture
def cleanup_blocks():
    """清掉本文件写进 dev DB 的记忆块。"""
    yield
    from lumen_core.database import SessionLocal
    from lumen_models.memory_block import AgentMemoryBlock

    db = SessionLocal()
    try:
        db.query(AgentMemoryBlock).filter(
            AgentMemoryBlock.tenant_id == 1,
            AgentMemoryBlock.content_ref == "api-test",
        ).delete(synchronize_session=False)
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def _write(auth_client, **payload):
    return auth_client.post("/api/v1/memory/blocks", json=payload)


# ---------------------------------------------------------------------------
# 写
# ---------------------------------------------------------------------------


def test_write_core_block_returns_version_1(auth_client, agent_id, cleanup_blocks):
    resp = _write(
        auth_client,
        scope="agent",
        scope_key=str(agent_id),
        block_type="core",
        label="persona",
        content="你是门店运营助理",
        content_ref="api-test",
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["code"] == 200
    data = body["data"]
    assert data["version"] == 1
    assert data["block_type"] == "core"
    assert data["content"] == "你是门店运营助理"


def test_write_forces_source_api_regardless_of_client_value(
    auth_client, agent_id, cleanup_blocks
):
    """S2:``source`` 由服务端判定 —— 调用方不能自称写入者身份。

    老行为是原样透传 ``payload.source``,调用方可以自称 ``user`` 来
    抬高信任级别。现在一律记 ``api``。
    """
    resp = _write(
        auth_client,
        scope="task_class",
        scope_key=f"api-test-{uuid.uuid4().hex[:8]}",
        block_type="archival",
        label="fact",
        content="销售额 120 万",
        source="user",
        content_ref="api-test",
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["source"] == "api"


def test_write_core_block_twice_bumps_version(auth_client, agent_id, cleanup_blocks):
    scope_key = f"api-test-{uuid.uuid4().hex[:8]}"
    first = _write(
        auth_client,
        scope="task_class",
        scope_key=scope_key,
        block_type="core",
        label="persona",
        content="v1",
        content_ref="api-test",
    )
    second = _write(
        auth_client,
        scope="task_class",
        scope_key=scope_key,
        block_type="core",
        label="persona",
        content="v2",
        content_ref="api-test",
    )
    assert first.json()["data"]["version"] == 1
    assert second.json()["data"]["version"] == 2


def test_write_archival_appends_instead_of_overwriting(
    auth_client, agent_id, cleanup_blocks
):
    scope_key = f"api-test-{uuid.uuid4().hex[:8]}"
    for i in range(3):
        resp = _write(
            auth_client,
            scope="task_class",
            scope_key=scope_key,
            block_type="archival",
            label="fact",
            content=f"事实 {i}",
            content_ref="api-test",
        )
        assert resp.status_code == 200, resp.text
    listing = auth_client.get(
        "/api/v1/memory/blocks",
        params={"scope": "task_class", "scope_key": scope_key},
    )
    assert listing.status_code == 200
    rows = listing.json()["data"]
    assert len(rows) == 3
    assert {r["content"] for r in rows} == {"事实 0", "事实 1", "事实 2"}


def test_write_invalid_scope_returns_400(auth_client):
    resp = _write(
        auth_client,
        scope="everything",
        scope_key="x",
        block_type="core",
        label="persona",
        content="x",
    )
    assert resp.status_code == 400


def test_write_invalid_block_type_returns_400(auth_client, agent_id):
    resp = _write(
        auth_client,
        scope="agent",
        scope_key=str(agent_id),
        block_type="nonsense",
        label="x",
        content="y",
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# scope 归属校验(IDOR 防护)
# ---------------------------------------------------------------------------


def test_write_user_scope_for_other_user_returns_403(auth_client):
    resp = _write(
        auth_client,
        scope="user",
        scope_key="99999999",
        block_type="archival",
        label="fact",
        content="x",
    )
    assert resp.status_code == 403


def test_write_user_scope_without_scope_key_uses_current_user(
    auth_client, cleanup_blocks
):
    resp = _write(
        auth_client,
        scope="user",
        block_type="archival",
        label="fact",
        content="用户自己的记忆",
        content_ref="api-test",
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["scope"] == "user"


def test_write_agent_scope_for_unknown_agent_returns_404(auth_client):
    resp = _write(
        auth_client,
        scope="agent",
        scope_key="99999999",
        block_type="archival",
        label="fact",
        content="x",
    )
    assert resp.status_code == 404


def test_write_session_scope_for_unknown_conversation_returns_404(auth_client):
    resp = _write(
        auth_client,
        scope="session",
        scope_key="99999999",
        block_type="archival",
        label="fact",
        content="x",
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 读 / 检索
# ---------------------------------------------------------------------------


def test_list_blocks_filters_by_scope(auth_client, agent_id, cleanup_blocks):
    scope_key = f"api-test-{uuid.uuid4().hex[:8]}"
    _write(
        auth_client,
        scope="task_class",
        scope_key=scope_key,
        block_type="archival",
        label="fact",
        content="销售额 120 万",
        content_ref="api-test",
    )
    resp = auth_client.get(
        "/api/v1/memory/blocks",
        params={"scope": "task_class", "scope_key": scope_key},
    )
    assert resp.status_code == 200
    rows = resp.json()["data"]
    assert len(rows) == 1
    assert rows[0]["content"] == "销售额 120 万"


def test_search_returns_block_ids_for_citation(auth_client, agent_id, cleanup_blocks):
    scope_key = f"api-test-{uuid.uuid4().hex[:8]}"
    _write(
        auth_client,
        scope="task_class",
        scope_key=scope_key,
        block_type="archival",
        label="fact",
        content="本月销售额 120 万",
        content_ref="api-test",
    )
    resp = auth_client.get(
        "/api/v1/memory/blocks/search",
        params={
            "scope": "task_class",
            "scope_key": scope_key,
            "query": "销售额",
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["total"] >= 1
    hit = data["hits"][0]
    assert hit["block_id"] > 0
    assert hit["relevance"] > 0
    assert hit["block_id"] in data["citation_ids"]


def test_search_does_not_leak_across_scope_keys(auth_client, agent_id, cleanup_blocks):
    scope_key = f"api-test-{uuid.uuid4().hex[:8]}"
    _write(
        auth_client,
        scope="task_class",
        scope_key=scope_key,
        block_type="archival",
        label="fact",
        content="销售额 120 万",
        content_ref="api-test",
    )
    resp = auth_client.get(
        "/api/v1/memory/blocks/search",
        params={
            "scope": "task_class",
            "scope_key": f"{scope_key}-other",
            "query": "销售额",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["total"] == 0


# ---------------------------------------------------------------------------
# 失效
# ---------------------------------------------------------------------------


def test_invalidate_keeps_row_and_second_call_conflicts(
    auth_client, agent_id, cleanup_blocks
):
    scope_key = f"api-test-{uuid.uuid4().hex[:8]}"
    created = _write(
        auth_client,
        scope="task_class",
        scope_key=scope_key,
        block_type="archival",
        label="fact",
        content="销售额 120 万",
        content_ref="api-test",
    ).json()["data"]

    first = auth_client.post(
        f"/api/v1/memory/blocks/{created['id']}/invalidate",
        json={"reason": "与新事实矛盾"},
    )
    assert first.status_code == 200, first.text
    assert first.json()["data"]["invalidated_at"] is not None
    assert first.json()["data"]["invalidated_reason"] == "与新事实矛盾"

    second = auth_client.post(
        f"/api/v1/memory/blocks/{created['id']}/invalidate",
        json={"reason": "再来一次"},
    )
    assert second.status_code == 409

    # 行还在(可审计)—— 只是不再被召回。
    listing = auth_client.get(
        "/api/v1/memory/blocks",
        params={"scope": "task_class", "scope_key": scope_key},
    )
    assert any(r["id"] == created["id"] for r in listing.json()["data"])


def test_invalidate_unknown_block_returns_404(auth_client):
    resp = auth_client.post(
        "/api/v1/memory/blocks/99999999/invalidate", json={"reason": "x"}
    )
    assert resp.status_code == 404
