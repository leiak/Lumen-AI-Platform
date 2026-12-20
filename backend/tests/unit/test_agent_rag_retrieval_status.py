"""Regression tests for the KB-retrieval status contract (2026-12-19 incident).

**事故**:agent 问「存在性判定」,答了一篇毫不相干的数学科普。原因不是
检索质量,是**检索超时被静默吞掉**:

- Ollama 的 embedding 模型空闲 5 分钟就被卸载,下次调用要重新加载 ——
  本机实测冷加载 33~43 秒(热的时候 0.8~2 秒);
- ``agent_rag`` 里每个 KB 的检索硬超时 30 秒 → 超时;
- 超时被 ``except Exception`` 吞成 ``chunks = []`` → 上层拿到的和
  「知识库里确实没有相关内容」**完全一样**;
- 模型在零资料的情况下用自己的先验知识作答。

修法:超时/异常要能被上层看见(``status="failed"``),超时时间可配,
超时不再是 warning 而是 error + 指标。

这些测试锁住三件事:

1. 超时 → ``failed``(不是 ``empty``);
2. 真的没命中 → ``empty``;
3. 超时**不省时间** —— ``ThreadPoolExecutor`` 退出时会 join worker,
   所以「超时」只是丢弃结果,请求照样等 embedding 跑完(30 秒的帽子
   配 43 秒的冷加载 = 白等 + 白丢)。
"""
import time
import uuid
from unittest.mock import MagicMock

import pytest

from lumen_core.database import SessionLocal
from lumen_models.agent import Agent, AgentKnowledgeBase
from lumen_models.knowledge import KnowledgeBase
from lumen_models.tenant import Tenant


@pytest.fixture
def db_session():
    """A fresh SQLAlchemy session; tenant id=1 must exist."""
    db = SessionLocal()
    try:
        tenant = db.query(Tenant).filter(Tenant.id == 1).first()
        if not tenant:
            tenant = Tenant(id=1, name="Default Tenant", code="default")
            db.add(tenant)
            db.commit()
            db.refresh(tenant)
        yield db
    finally:
        db.close()


def _make_agent_with_kb(db_session, status="active"):
    """Create an Agent bound to one KB."""
    suffix = uuid.uuid4().hex[:6]
    agent = Agent(
        name=f"status-agent-{suffix}",
        prompt_template="You are a test agent",
        model_name="gpt-4o",
        temperature=0,
        tenant_id=1,
        kb_retrieval_config={"top_k": 3, "rrf_k": 30},
    )
    db_session.add(agent)
    db_session.flush()
    kb = KnowledgeBase(
        name=f"KB-{suffix}",
        description="",
        tenant_id=1,
        status=status,
        embedding_model_config_id=None,
    )
    db_session.add(kb)
    db_session.flush()
    agent.knowledge_bases.append(AgentKnowledgeBase(knowledge_base_id=kb.id))
    db_session.commit()
    db_session.refresh(agent)
    return agent, kb


def _patch_store(monkeypatch, similarity_search):
    """Patch VectorStoreFactory.get_store to return a fake store."""
    fake_store = MagicMock()
    fake_store.similarity_search.side_effect = similarity_search
    monkeypatch.setattr(
        "lumen_services.agent_rag.VectorStoreFactory.get_store",
        lambda kb_id, mcid, db: fake_store,
    )
    return fake_store


def test_timeout_is_reported_as_failed_not_empty(db_session, monkeypatch):
    """检索超时 → status='failed'(上层据此告诉用户「检索失败」)。"""
    from lumen_services.agent_rag import (
        RETRIEVAL_STATUS_FAILED,
        build_agent_kb_context_with_citations_status,
    )

    agent, _kb = _make_agent_with_kb(db_session)
    # 模拟「embedding 模型冷加载 33 秒」—— 这里用 2 秒代替,把超时压到 1 秒。
    _patch_store(monkeypatch, lambda *a, **k: (time.sleep(2), [])[1])
    monkeypatch.setattr(
        "lumen_services.agent_rag.settings.AGENT_KB_RETRIEVAL_TIMEOUT_SECONDS", 1
    )

    text, citations, status = build_agent_kb_context_with_citations_status(
        agent.id, "q", db_session
    )
    assert status == RETRIEVAL_STATUS_FAILED
    assert text is None
    assert citations == []


def test_no_hit_is_reported_as_empty(db_session, monkeypatch):
    """检索正常但没命中 → status='empty'(不是 failed)。"""
    from lumen_services.agent_rag import (
        RETRIEVAL_STATUS_EMPTY,
        build_agent_kb_context_with_citations_status,
    )

    agent, _kb = _make_agent_with_kb(db_session)
    _patch_store(monkeypatch, lambda *a, **k: [])

    text, citations, status = build_agent_kb_context_with_citations_status(
        agent.id, "q", db_session
    )
    assert status == RETRIEVAL_STATUS_EMPTY
    assert text is None
    assert citations == []


def test_hit_is_reported_as_ok(db_session, monkeypatch):
    """命中 → status='ok' + 引用清单照常返回。"""
    from lumen_services.agent_rag import (
        RETRIEVAL_STATUS_OK,
        build_agent_kb_context_with_citations_status,
    )

    agent, kb = _make_agent_with_kb(db_session)
    chunk = {
        "id": "v1",
        "text": "存在性判定太脆",
        "metadata": {"kb_id": kb.id, "filename": "a.txt", "chunk_index": 0},
    }
    _patch_store(monkeypatch, lambda *a, **k: [chunk])

    text, citations, status = build_agent_kb_context_with_citations_status(
        agent.id, "存在性判定", db_session
    )
    assert status == RETRIEVAL_STATUS_OK
    assert text is not None and "存在性判定太脆" in text
    assert citations and citations[0]["citation_id"] == "知识#1"


def test_legacy_two_tuple_api_still_works(db_session, monkeypatch):
    """老调用方(``build_agent_kb_context_with_citations``)签名不变。"""
    from lumen_services.agent_rag import build_agent_kb_context_with_citations

    agent, kb = _make_agent_with_kb(db_session)
    chunk = {
        "id": "v1",
        "text": "hello",
        "metadata": {"kb_id": kb.id, "filename": "a.txt", "chunk_index": 0},
    }
    _patch_store(monkeypatch, lambda *a, **k: [chunk])

    result = build_agent_kb_context_with_citations(agent.id, "q", db_session)
    assert isinstance(result, tuple) and len(result) == 2
    text, citations = result
    assert text is not None
    assert len(citations) == 1


def test_store_exception_is_reported_as_failed(db_session, monkeypatch):
    """检索抛异常 → status='failed'(不是 empty)。

    这条锁住一个二层的静默坑:``_retrieve_kb_chunks`` 以前 catch 掉
    异常返回 ``[]``,于是上层看到「空 chunks」→ status='empty' →
    告诉用户「文档中未找到」—— 而真相是检索挂了(2026-12-20 实测:
    embedding 构造失败,但用户被告知「文档中未找到」)。
    """
    from lumen_services.agent_rag import (
        RETRIEVAL_STATUS_FAILED,
        build_agent_kb_context_with_citations_status,
    )

    agent, _kb = _make_agent_with_kb(db_session)

    def _boom(*a, **k):
        raise RuntimeError("embed constructor blew up")

    _patch_store(monkeypatch, _boom)

    text, citations, status = build_agent_kb_context_with_citations_status(
        agent.id, "q", db_session
    )
    assert status == RETRIEVAL_STATUS_FAILED
    assert text is None
    assert citations == []


def test_timeout_does_not_save_time(db_session, monkeypatch):
    """超时**不省时间** —— executor 退出时 join worker。

    这条锁住一个反直觉的事实:``with ThreadPoolExecutor(...)`` 在退出时
    ``shutdown(wait=True)``,所以即使 ``future.result(timeout=1)`` 早就
    抛了 TimeoutError,请求仍然要等 embedding 跑完。超时帽子的唯一效果
    是**丢弃本来已经算出来的结果** —— 30 秒的帽子配 43 秒的冷加载,
    等于白等 + 白丢(2026-12-19 事故的形态)。
    """
    from lumen_services.agent_rag import build_agent_kb_context_with_citations_status

    agent, _kb = _make_agent_with_kb(db_session)
    _patch_store(monkeypatch, lambda *a, **k: (time.sleep(2), [])[1])
    monkeypatch.setattr(
        "lumen_services.agent_rag.settings.AGENT_KB_RETRIEVAL_TIMEOUT_SECONDS", 1
    )

    t0 = time.time()
    build_agent_kb_context_with_citations_status(agent.id, "q", db_session)
    elapsed = time.time() - t0
    # 超时在 1 秒触发,但函数仍等 worker 跑完(≥2 秒)。
    assert elapsed >= 2.0


def test_timeout_counter_is_incremented(db_session, monkeypatch):
    """超时会上报 ``lumen_kb_retrieval_total{outcome="timeout"}``。"""
    from lumen_core.metrics import lumen_kb_retrieval_total, reset_metrics_for_test
    from lumen_services.agent_rag import build_agent_kb_context_with_citations_status

    reset_metrics_for_test()
    agent, _kb = _make_agent_with_kb(db_session)
    _patch_store(monkeypatch, lambda *a, **k: (time.sleep(2), [])[1])
    monkeypatch.setattr(
        "lumen_services.agent_rag.settings.AGENT_KB_RETRIEVAL_TIMEOUT_SECONDS", 1
    )

    build_agent_kb_context_with_citations_status(agent.id, "q", db_session)

    samples = lumen_kb_retrieval_total.collect()[0].samples
    # 注意:prometheus_client 的 Counter 每个 label 集还会多出一条
    # ``*_created`` 样本(值是时间戳),只取计数那条。
    by_outcome = {
        s.labels["outcome"]: s.value
        for s in samples
        if s.name == "lumen_kb_retrieval_total"
    }
    assert by_outcome.get("timeout") == 1
    assert by_outcome.get("failed") == 1
    reset_metrics_for_test()
