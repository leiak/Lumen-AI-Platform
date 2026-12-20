"""Agent RAG context builder.

M21: per-KB top-k similarity_search → RRF fusion → markdown context.

Sync (matches existing AgentService.chat). Per-KB failures degrade
silently (log warning, skip). KB search_weights are NOT used here —
those are for RetrievalPipeline. We use plain vector_store.similarity_search.

M27: when called inside a ``/chat/stream`` request, the embedding
context is already set (the endpoint installs one when the trace_id is
generated). When called from a code path that hasn't set one (e.g.
direct dashboard probe), we install a fresh context so KB retrieval
embedding calls still get logged.

M27.1 (2026-06-15): fixed ContextVar propagation across the
per-KB ThreadPoolExecutor. ``contextvars`` don't auto-propagate to
worker threads in stdlib executors; we capture the parent context
with ``copy_context().run(...)`` so each per-KB thread sees the
active EmbeddingCallContext (otherwise the LoggingEmbeddings wrapper
in each thread is transparent and writes zero rows).
"""
from __future__ import annotations

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from lumen_schemas.citations import CITATION_SNIPPET_CHARS
from lumen_core.config import settings
from lumen_core.embedding_call_context import (
    EmbeddingCallContext,
    get_embedding_context,
    set_embedding_context,
    reset_embedding_context,
)
from lumen_core.metrics import lumen_kb_retrieval_total
from lumen_models.agent import Agent
from lumen_models.knowledge import KnowledgeBase
from lumen_models.user import User
from lumen_tools.vector_store_factory import VectorStoreFactory

logger = logging.getLogger(__name__)

#: 检索状态 —— 区分「知识库里没有相关内容」和「检索本身失败了」。
#:
#: 这两个状态**必须**分开:2026-12-19 之前两者都返回空上下文,
#: 上层无法区分,于是「检索超时」被当成「知识库里没有」,模型在完全
#: 没有资料的情况下按自己的先验知识作答(用户看到的是一篇毫不相干的
#: 长文)。上层据此决定要不要明确告诉用户「没检索到 / 检索失败」。
RETRIEVAL_STATUS_OK = "ok"
RETRIEVAL_STATUS_EMPTY = "empty"
RETRIEVAL_STATUS_FAILED = "failed"


def _rrf_fuse(
    per_kb_chunks: Dict[int, List[Any]],
    rrf_k: int = 30,
    top_n: int = 10,
) -> List[Any]:
    """Reciprocal Rank Fusion across KBs.

    Each chunk is a dict (per VectorStoreBase.similarity_search contract) with
    a unique `"id"` key (str). Returns top_n chunks sorted by fused RRF
    score desc.
    """
    scores: Dict[str, float] = {}
    chunks_by_id: Dict[str, Any] = {}
    for kb_id, chunks in per_kb_chunks.items():
        for rank, chunk in enumerate(chunks, 1):
            cid = chunk["id"]
            scores[cid] = scores.get(cid, 0.0) + 1.0 / (rrf_k + rank)
            if cid not in chunks_by_id:
                chunks_by_id[cid] = chunk
    sorted_ids = sorted(scores.keys(), key=lambda cid: scores[cid], reverse=True)
    return [chunks_by_id[cid] for cid in sorted_ids[:top_n]]


def _retrieve_kb_chunks_with_ctx(
    parent_ctx,
    kb: KnowledgeBase,
    query: str,
    top_k: int,
    tenant_id: int,
    db: Session,
) -> List[Any]:
    """M27.1: ThreadPoolExecutor worker wrapper.

    Stdlib executors don't propagate the parent's ContextVar to
    workers. Rather than wrestle with ``contextvars.copy_context()``
    (which has re-entrancy issues across multiple submits), we pass
    the EmbeddingCallContext as a regular arg and install it
    locally for the duration of the retrieval. Inside, the existing
    ``_retrieve_kb_chunks`` refines it with the per-KB
    ``knowledge_base_id`` and runs as before.
    """
    token = None
    if parent_ctx is not None:
        token = set_embedding_context(parent_ctx)
    try:
        return _retrieve_kb_chunks(
            kb, query, top_k, tenant_id, db,  # type: ignore[arg-type]
        )
    finally:
        if token is not None:
            reset_embedding_context(token)


def _retrieve_kb_chunks(
    kb: KnowledgeBase, query: str, top_k: int, tenant_id: int, db: Session
) -> List[Any]:
    """Retrieve top_k chunks for a single KB.

    M27: this is the inner loop that issues the actual ``embed_query``
    via the LoggingEmbeddings proxy. We refine the per-call context's
    ``knowledge_base_id`` field so the row points at the specific KB
    being searched (the outer ``build_agent_kb_context`` only knows
    the agent, not which of its bound KBs).

    ⚠️ 失败时**抛异常**,不返回 []。外层要靠异常区分「检索失败」和
    「知识库里没有相关内容」—— 返回 [] 会让上层以为只是没命中。
    """
    # Best-effort: tag the embedding row with this specific KB id.
    # The outer caller already set the context with agent_id/tenant_id,
    # but knowledge_base_id is per-KB. If no context is set, skip — the
    # wrapper will just no-op the row.
    ctx = get_embedding_context()
    own_token = None
    if ctx is not None:
        own_token = set_embedding_context(ctx._replace(
            call_id=str(uuid.uuid4()),
            knowledge_base_id=kb.id,  # type: ignore[arg-type]
            extra={**(ctx.extra or {}), "kb_name": kb.name},
        ))
    try:
        store = VectorStoreFactory.get_store(
            kb.id,  # type: ignore[arg-type]
            kb.embedding_model_config_id,  # type: ignore[arg-type]
            db,
        )
        chunks = store.similarity_search(
            query,
            k=top_k,
            filter_expr=f"tenant_id == {tenant_id} and kb_id == {kb.id}",
        )
        return chunks or []
    except Exception as e:  # noqa: BLE001
        # ⚠️ 这里**不能**吞异常返回 [] —— 外层要靠异常把「检索失败」和
        # 「知识库里没有相关内容」分开(2026-12-19 事故的核心)。吞掉
        # 的话,上层看到的就是空 chunks → status="empty" → 上层告诉
        # 用户「文档中未找到」,而真相是检索挂了。
        #
        # 外层(``build_agent_kb_context_with_citations_status`` 的
        # executor 循环)接住异常,记 ``outcome="error"`` 并把 status
        # 置成 ``failed``。
        logger.error(
            "[agent_rag] KB %s retrieval raised: %s", kb.id, e, exc_info=True
        )
        raise
    finally:
        if own_token is not None:
            reset_embedding_context(own_token)


def _render_context_markdown(
    chunks: List[Any],
    kbs: List[KnowledgeBase],
    kb_id_to_name: Dict[int, str],
) -> str:
    """Render fused chunks into markdown string for LLM system prompt.

    M31: Q&A entries (FAQ) carry ``source_type="faq"`` in their
    chunk metadata and get a distinct source label
    (``Q&A: <category>``) so the LLM can tell a hand-curated
    Q&A hit from a generic document chunk. The category falls
    back to "未分类" if the entry was created without one.

    P2-2:每段前面加了 ``[知识#N]`` 引用号 —— 模型回答里带这个号,
    前端就能点开溯源(引用契约,lesson 07)。原来的 ``[Source: ...]``
    标签保持不变,只是前面多了个引用号。
    """
    text, _ = _render_context_markdown_with_citations(chunks, kbs, kb_id_to_name)
    return text


def _render_context_markdown_with_citations(
    chunks: List[Any],
    kbs: List[KnowledgeBase],
    kb_id_to_name: Dict[int, str],
) -> Tuple[str, List[Dict[str, Any]]]:
    """渲染 KB 上下文 **并**产出引用清单。

    Args:
        chunks: RRF 融合后的 chunk 列表。
        kbs: 本轮参与的 KB。
        kb_id_to_name: kb_id → KB 名。

    Returns:
        ``(markdown, citations)`` —— citations 里每条带 ``citation_id``
        (``知识#N``)、``ref_id``(chunk id)、``title``、``snippet``。
    """
    if not chunks:
        return "", []
    n_kbs = len(
        {
            (c.get("metadata") or {}).get("kb_id")
            for c in chunks
            if c.get("metadata")
        }
    )
    n_kbs = n_kbs or len(kbs)
    lines = [
        "## Knowledge Context",
        f"The following context was retrieved from {n_kbs} knowledge base(s):",
        "引用哪一段就在回答里标注对应编号(例如 [知识#1]),便于溯源。",
        "",
    ]
    citations: List[Dict[str, Any]] = []
    for idx, chunk in enumerate(chunks, 1):
        # 从 chunk metadata 取 kb_id 和 doc info
        meta = chunk.get("metadata") or {}
        kb_id = meta.get("kb_id")
        kb_name = kb_id_to_name.get(kb_id, "Unknown KB")  # type: ignore[arg-type]
        # M31: branch on source_type. FAQ hits get
        # ``[Source: <KB> | Q&A: <category>] <question preview>``
        # — the preview is the first 30 chars of the question,
        # which the FAQService writes into chunk_metadata at
        # create time. Document hits keep the legacy
        # ``Document: <filename> | Chunk #<idx>`` shape so
        # any existing test / prompt relying on it is
        # unaffected.
        if meta.get("source_type") == "faq":
            category = meta.get("question_category") or "未分类"
            q_preview = (meta.get("question_preview") or "").strip() or "(no question)"
            source_label = f"[Source: {kb_name} | Q&A: {category}] {q_preview}"
            title = f"{kb_name} · Q&A:{category}"
        else:
            doc_filename = (
                meta.get("filename") or meta.get("source") or "Unknown Document"
            )
            chunk_idx = meta.get("chunk_index", "?")
            source_label = (
                f"[Source: {kb_name} | Document: {doc_filename} | Chunk #{chunk_idx}]"
            )
            title = f"{kb_name} · {doc_filename}"
        # P2-2:引用号 —— 正文里的标记就是它,前端按这个精确匹配。
        citation_id = f"知识#{idx}"
        lines.append(f"[{citation_id}] {source_label}")
        chunk_text = chunk.get("text") or ""
        lines.append(chunk_text)
        citations.append(
            {
                "citation_id": citation_id,
                "kind": "knowledge",
                "ref_id": str(chunk.get("id") or ""),
                "title": title,
                "snippet": chunk_text[:CITATION_SNIPPET_CHARS],
            }
        )
        lines.append("")
        lines.append("---")
        lines.append("")
    return "\n".join(lines).rstrip(), citations


def build_agent_kb_context(
    agent_id: int,
    query: str,
    db: Session,
    user: Optional[User] = None,
) -> Optional[str]:
    """Build RAG context string from agent's bound KBs.

    None = no active KB / all KBs returned 0 results / agent not found.

    M38.2.x v2: pass ``user`` to enable per-KB ``kb.read`` (which
    implies ``document.read``) gating. KBs the user has no read
    access to are silently skipped — the agent still gets context
    from the remaining accessible KBs. ``user is None`` keeps the
    pre-M38.2 behaviour (widget visitor / cron / fixture) of "see
    everything" for backwards compatibility.

    P2-2:需要引用清单(给前端溯源)请用
    :func:`build_agent_kb_context_with_citations`;这里只返回正文。
    """
    text, _ = build_agent_kb_context_with_citations(
        agent_id, query, db, user=user
    )
    return text


def build_agent_kb_context_with_citations(
    agent_id: int,
    query: str,
    db: Session,
    user: Optional[User] = None,
) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """同 :func:`build_agent_kb_context`,但**同时**返回引用清单。

    P2-2(引用契约):模型回答里带 ``[知识#N]`` 就能反查回这一段原文 ——
    前端点开角标要显示的就是清单里的 ``snippet``。

    Returns:
        ``(markdown, citations)``;没有可用 KB 时是 ``(None, [])``。

    需要区分「没检索到」和「检索失败」时用
    :func:`build_agent_kb_context_with_citations_status`。
    """
    text, citations, _status = build_agent_kb_context_with_citations_status(
        agent_id, query, db, user=user
    )
    return text, citations


def build_agent_kb_context_with_citations_status(
    agent_id: int,
    query: str,
    db: Session,
    user: Optional[User] = None,
) -> Tuple[Optional[str], List[Dict[str, Any]], str]:
    """同 :func:`build_agent_kb_context_with_citations`,并**额外**返回检索状态。

    Returns:
        ``(markdown, citations, status)`` —— ``status`` 取值:

        - ``"ok"``:至少一个 KB 检索到了片段;
        - ``"empty"``:KB 都正常返回,但没有命中任何片段(知识库里确实
          没有相关内容);
        - ``"failed"``:至少一个 KB 超时 / 异常,且**没有**拿到任何片段
          —— 检索本身失败,和「知识库里没有」是两回事。

    为什么要分:上层要据此决定是「告诉用户文档中未找到」还是「告诉用户
    检索失败、暂时答不了」。2026-12-19 之前两者都返回空上下文,于是
    检索超时被静默降级成「没找到」,模型拿不到资料就用自己的先验知识
    胡编。
    """
    agent = db.get(Agent, agent_id)
    if agent is None:
        return None, [], RETRIEVAL_STATUS_EMPTY

    cfg = agent.kb_retrieval_config or {"top_k": 3, "rrf_k": 30}
    if cfg is None:
        cfg = {}
    top_k = int(cfg.get("top_k", 3))  # type: ignore[arg-type]
    rrf_k = int(cfg.get("rrf_k", 30))  # type: ignore[arg-type]

    # 读 active KBs
    active_kbs = [
        b.knowledge_base
        for b in agent.knowledge_bases
        if b.knowledge_base and b.knowledge_base.status == "active"
    ]
    if not active_kbs:
        return None, [], RETRIEVAL_STATUS_EMPTY

    # M38.2.x v2: per-KB RBAC 过滤。``user is None`` 走 graceful open
    # (widget visitor / cron / 老 fixture 不传 user 不破)。
    if user is not None:
        # 延迟 import 避免和 permission_service 的循环依赖
        from lumen_services.permission_service import PermissionService

        svc = PermissionService()
        active_kbs = [
            kb for kb in active_kbs
            if svc.check(db, user, "kb.read", kb.workspace_id)
        ]
        if not active_kbs:
            return None, [], RETRIEVAL_STATUS_EMPTY

    # M27: install an EmbeddingCallContext if the caller hasn't already.
    # The /chat/stream endpoint installs one (with the trace_id from the
    # LLM context); calling sites that hit this directly (debug page,
    # tests, future ad-hoc retrievals) get a fresh context so their
    # embed_query calls still write rows. The local context is reset on
    # function exit; an outer context set by the endpoint is left alone.
    own_token = None
    if get_embedding_context() is None:
        own_token = set_embedding_context(EmbeddingCallContext(
            call_id=str(uuid.uuid4()),
            trace_id=str(uuid.uuid4()),
            parent_call_id=None,
            call_type="kb_retrieval",
            call_index=0,
            tenant_id=agent.tenant_id,
            agent_id=agent_id,
            extra={"top_k": top_k, "rrf_k": rrf_k},
        ))

    try:
        # M27.1: stdlib ``ThreadPoolExecutor`` workers don't inherit
        # the parent's ContextVar state. The LoggingEmbeddings wrapper
        # inside ``_retrieve_kb_chunks`` reads the context to write
        # observability rows — without an active context there, the
        # wrapper is transparent and zero rows are written.
        #
        # Solution: capture the parent's EmbeddingCallContext here
        # (if any) and pass it explicitly to each worker as a regular
        # argument. The worker installs the context locally for the
        # duration of the retrieval — no ContextVar inheritance
        # magic, no re-entrancy issues, and the per-KB refine that
        # ``_retrieve_kb_chunks`` does still works.
        #
        # See M27 chat smoke test 2026-06-15 — first run hit the
        # "no embedding rows" bug (no propagation at all); second
        # run hit "cannot enter context: ... is already entered"
        # (shared snapshot re-entrancy). Pass-as-arg is the
        # simplest fix that avoids both.

        parent_emb_ctx = get_embedding_context()

        # 并发 per-KB similarity_search
        per_kb_chunks: Dict[int, List[Any]] = {}
        # 失败明细 —— 超时 / 异常的 KB。用来把「检索失败」和「没检索到」
        # 分开(2026-12-19 事故的核心)。
        failures: List[Tuple[int, str]] = []
        timeout_seconds = max(
            1, int(settings.AGENT_KB_RETRIEVAL_TIMEOUT_SECONDS)
        )
        with ThreadPoolExecutor(max_workers=min(4, len(active_kbs))) as executor:
            def _run_in_worker(kb):
                return _retrieve_kb_chunks_with_ctx(
                    parent_emb_ctx, kb, query, top_k, agent.tenant_id, db,  # type: ignore[arg-type]
                )

            futures = {
                executor.submit(_run_in_worker, kb): kb
                for kb in active_kbs
            }
            for future in futures:
                kb = futures[future]
                try:
                    # ⚠️ 这个 timeout **不省时间** —— ``with
                    # ThreadPoolExecutor(...)`` 退出时 ``shutdown(wait=True)``
                    # 会 join worker,所以即使这里提前抛 TimeoutError,
                    # 请求仍然要等 embedding 跑完。超时的唯一效果是**丢弃
                    # 已经算出来的结果**(2026-12-19 事故:embedding 32.75s
                    # 跑完了,却因为超过 30s 的帽子被扔掉)。所以超时值必须
                    # 配得比冷加载上界大。
                    chunks = future.result(timeout=timeout_seconds)
                except TimeoutError:
                    # 超时是**硬信号**,不是 warning —— 上层要靠它告诉
                    # 用户「知识库没检索成功」,而不是让模型在零资料的
                    # 情况下自由发挥。
                    logger.error(
                        "[agent_rag] KB %s retrieval timed out after %ss "
                        "(agent_id=%s) — 知识库检索超时,上下文按「未取到」处理",
                        kb.id, timeout_seconds, agent_id,
                    )
                    failures.append((kb.id, "timeout"))
                    lumen_kb_retrieval_total.labels(outcome="timeout").inc()
                    chunks = []
                except Exception as e:  # noqa: BLE001
                    logger.error(
                        "[agent_rag] KB %s retrieval failed: %s (agent_id=%s)",
                        kb.id, e, agent_id,
                    )
                    failures.append((kb.id, "error"))
                    lumen_kb_retrieval_total.labels(outcome="error").inc()
                    chunks = []
                if chunks:
                    per_kb_chunks[kb.id] = chunks
    finally:
        if own_token is not None:
            reset_embedding_context(own_token)

    if not per_kb_chunks:
        # 一条都没拿到:有失败记录 → 「检索失败」;没有 → 「确实没命中」。
        if failures:
            lumen_kb_retrieval_total.labels(outcome="failed").inc()
            return None, [], RETRIEVAL_STATUS_FAILED
        lumen_kb_retrieval_total.labels(outcome="empty").inc()
        return None, [], RETRIEVAL_STATUS_EMPTY

    # RRF 融合
    fused = _rrf_fuse(per_kb_chunks, rrf_k=rrf_k, top_n=10)
    if not fused:
        lumen_kb_retrieval_total.labels(outcome="empty").inc()
        return None, [], RETRIEVAL_STATUS_EMPTY

    # 拼 markdown + 引用清单
    kb_id_to_name = {kb.id: kb.name for kb in active_kbs}
    lumen_kb_retrieval_total.labels(outcome="ok").inc()
    text, citations = _render_context_markdown_with_citations(
        fused, active_kbs, kb_id_to_name
    )
    return text, citations, RETRIEVAL_STATUS_OK
