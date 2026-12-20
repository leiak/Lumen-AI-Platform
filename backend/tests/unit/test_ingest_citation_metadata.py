"""Regression tests for ingest metadata → citation rendering.

**问题(2026-12-19)**:知识库 ingest 写进 ES 的 metadata 只有
``{chunk_id, document_id, tenant_id, kb_id, doc_type}`` —— **没有**
``filename``、**没有** ``chunk_index``。于是引用渲染出来长这样:

    [Source: 产品使用手册 | Document: Unknown Document | Chunk #?]

用户点引用跳过去根本不知道是哪篇文档的第几段,溯源链断在第一环。

修法:ingest 时把 ``filename`` / ``chunk_index`` 一起写进 metadata。
"""
import inspect

import pytest


class TestIngestMetadata:
    def test_process_document_task_writes_filename_and_chunk_index(self):
        """ingest 写进向量库的 metadata 必须带 filename / chunk_index。"""
        from lumen_tasks import document_tasks

        src = inspect.getsource(document_tasks.process_document_task)
        assert '"filename": doc.filename' in src, (
            "process_document_task 的 metadatas 必须写 filename —— "
            "少了它,引用会渲染成 'Document: Unknown Document'。"
        )
        assert '"chunk_index"' in src, (
            "process_document_task 的 metadatas 必须写 chunk_index —— "
            "少了它,引用会渲染成 'Chunk #?'。"
        )

    def test_chunk_index_falls_back_to_enumeration_index(self):
        """chunk_index 为 None 时退回批次内下标,不能是 None。"""
        from lumen_tasks import document_tasks

        src = inspect.getsource(document_tasks.process_document_task)
        assert '"chunk_index"' in src
        # chunk_index 缺失 / 为 None 时退回批次内下标 —— 不能写进 None。
        assert "else i" in src


class TestCitationRendering:
    """metadata 有 filename / chunk_index 时,引用要显示得出来。"""

    def _render(self, metadata):
        from lumen_services.agent_rag import _render_context_markdown_with_citations

        chunk = {"id": "v1", "text": "chunk body", "metadata": metadata}
        kb = type("KB", (), {"id": metadata.get("kb_id"), "name": "产品使用手册"})()
        text, citations = _render_context_markdown_with_citations(
            [chunk], [kb], {metadata.get("kb_id"): "产品使用手册"}
        )
        return text, citations

    def test_filename_and_chunk_index_are_shown(self):
        text, citations = self._render(
            {"kb_id": 505, "filename": "测试测试.txt", "chunk_index": 3}
        )
        assert "Document: 测试测试.txt" in text
        assert "Chunk #3" in text
        assert "产品使用手册 · 测试测试.txt" == citations[0]["title"]

    def test_missing_metadata_falls_back_to_unknown(self):
        """老数据(没有 filename / chunk_index)仍然能渲染,只是信息缺失。"""
        text, _citations = self._render({"kb_id": 505})
        assert "Document: Unknown Document" in text
        assert "Chunk #?" in text
