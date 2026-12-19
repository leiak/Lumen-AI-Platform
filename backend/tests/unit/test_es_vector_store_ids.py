"""ElasticsearchVectorStore 的 ``_id`` 唯一性 + "失败必须响亮" —— 回归测试。

背景(2026-12-19):产品答疑助手引用了知识库 505,问「file_path 指向?」
检索 0 结果,但 MySQL 里 chunk 的 ``embedding_status='ok'``。真因是 ES
``_id`` 冲突 + bulk 失败被静默吞掉:

1. 老实现用 ``es_{index}`` 当 ``_id``,而 index 是**本批次内**的下标 ——
   不是全局唯一。同一 KB 索引里,第二个文档的第 0 个 chunk 也拿到
   ``es_0``,把第一个文档的 ``es_0`` 直接**覆盖**;之后删第一个文档时
   ``delete_by_ids`` 按 vector_id 删,连带把第二个文档的向量也删了。
2. ``helpers.bulk(..., raise_on_error=False)`` 的 errors 被丢弃,调用方
   照样把 chunk 标成 ``ok`` —— "向量其实没入库"这件事被完全吞掉。

本文件锁住修法:``_id`` 优先取 metadata 里的 ``chunk_id``(MySQL
DocumentChunk.id,全局唯一),拿不到才退回 uuid4;任何失败路径都抛异常。
"""
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def es_store():
    """构造一个"已连接"的 ES store(不真连 ES)。"""
    from lumen_tools.es_vector_store import ElasticsearchVectorStore

    store = ElasticsearchVectorStore(
        collection_name="kb_505_mc_11",
        index_prefix="knowledge_kb",
        embeddings=MagicMock(),
        embedding_dim=768,
    )
    store._client = MagicMock()
    store._connected = True
    # create_index() 直接命中"索引已存在"
    store._client.indices.exists.return_value = True
    return store


# ──────────────────────────── _derive_doc_id ────────────────────────────


def test_derive_doc_id_uses_chunk_id(es_store):
    """metadata 带 chunk_id → ``chunk_<chunk_id>``(全局唯一)。"""
    assert es_store._derive_doc_id(0, {"chunk_id": 1444}) == "chunk_1444"
    # index 完全不参与 —— 这正是老 bug 的根因
    assert es_store._derive_doc_id(7, {"chunk_id": 1444}) == "chunk_1444"


def test_derive_doc_id_without_chunk_id_is_unique(es_store):
    """没有 chunk_id → uuid4 兜底,两批之间也不会撞。"""
    a = es_store._derive_doc_id(0, {})
    b = es_store._derive_doc_id(0, {})
    assert a != b
    assert a.startswith("es_")


def test_derive_doc_id_two_batches_do_not_collide(es_store):
    """回归:老实现两批都产出 ``es_0`` → 互相覆盖。"""
    batch1 = [es_store._derive_doc_id(i, {"chunk_id": 100 + i}) for i in range(3)]
    batch2 = [es_store._derive_doc_id(i, {"chunk_id": 200 + i}) for i in range(3)]
    assert not set(batch1) & set(batch2)
    # 同一个 chunk 重复 derive 也一致(幂等,便于按 id 删)
    assert es_store._derive_doc_id(0, {"chunk_id": 100}) == "chunk_100"


# ──────────────────────────── add_texts ────────────────────────────


def test_add_texts_raises_when_not_connected():
    """ES 没连上 → 抛异常,**不再**返回假 id。

    老实现返回 ``mock_0`` 这类假 id,调用方把 chunk 标成 ok,
    于是 MySQL 说"已向量化"但 ES 里查无此向量,检索永远 0 结果。
    """
    from lumen_tools.es_vector_store import ElasticsearchVectorStore

    store = ElasticsearchVectorStore(
        collection_name="kb_x",
        embeddings=MagicMock(),
        embedding_dim=768,
    )
    store._connected = False
    store._client = None

    with pytest.raises(RuntimeError, match="not connected"):
        store.add_texts(["hello"], [{"chunk_id": 1}])


def test_add_texts_raises_when_bulk_partially_fails(es_store):
    """bulk 部分失败 → 抛异常,不能把没入库的 id 当成功返回。"""
    es_store.embeddings.embed_query.return_value = [0.0] * 768

    with patch("lumen_tools.es_vector_store.helpers.bulk", return_value=(1, [{"error": "boom"}])):
        with pytest.raises(RuntimeError, match="bulk index failed"):
            es_store.add_texts(
                ["a", "b"],
                [{"chunk_id": 1}, {"chunk_id": 2}],
            )


def test_add_texts_raises_when_embedding_fails(es_store):
    """单条 embedding 失败 → 抛异常(老实现是 error_0 + 照样标 ok)。"""
    es_store.embeddings.embed_query.side_effect = RuntimeError("ollama down")

    with pytest.raises(RuntimeError, match="failed to embed chunk"):
        es_store.add_texts(["a"], [{"chunk_id": 1}])


def test_add_texts_uses_chunk_derived_ids(es_store):
    """正常路径:返回的 id 是 ``chunk_<chunk_id>``,且两批不撞。"""
    es_store.embeddings.embed_query.return_value = [0.0] * 768

    with patch("lumen_tools.es_vector_store.helpers.bulk", return_value=(2, [])) as mock_bulk:
        ids1 = es_store.add_texts(
            ["a", "b"],
            [{"chunk_id": 100}, {"chunk_id": 101}],
        )
        ids2 = es_store.add_texts(
            ["c"],
            [{"chunk_id": 200}],
        )

    assert ids1 == ["chunk_100", "chunk_101"]
    assert ids2 == ["chunk_200"]
    assert not set(ids1) & set(ids2)

    # _id 真的写进了 bulk action
    actions = mock_bulk.call_args_list[0].args[1]
    assert [a["_id"] for a in actions] == ["chunk_100", "chunk_101"]
