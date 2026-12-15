"""Tests for SkillTestRunner (M17).

``SkillTestRunner.test_run`` 是 **async**(MCP 工具调用要走真实 HTTP,
KB 检索要走真实检索流水线),所以这里的用例都是 ``async def``。
"""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch


def _make_skill(type: str, type_config: dict, content: str = None):
    from lumen_core.database import SessionLocal
    from lumen_models.skill_marketplace import SkillMarketplace
    import uuid
    db = SessionLocal()
    s = SkillMarketplace(
        name=f"tr-{type}-{uuid.uuid4().hex[:6]}",
        category="code",
        content=content,
        type=type,
        type_config=type_config,
        is_verified=1,
    )
    db.add(s); db.commit(); db.refresh(s)
    db.close()
    return s


@pytest.mark.asyncio
async def test_test_run_prompt_returns_preview():
    from lumen_services.skill_test_runner import SkillTestRunner
    from lumen_core.database import SessionLocal
    s = _make_skill("prompt", type_config=None, content="be nice")
    db = SessionLocal()
    try:
        result = await SkillTestRunner.test_run(db, 1, s, {})
        assert result.error is None
        assert result.type == "prompt"
        assert result.result == {"preview": "be nice"}
        assert result.latency_ms >= 0
    finally:
        db.close()


@pytest.mark.asyncio
async def test_test_run_script_succeeds():
    from lumen_services.skill_test_runner import SkillTestRunner
    from lumen_core.database import SessionLocal
    s = _make_skill("script", type_config={
        "code": "def main(x): return x * 2", "timeout": 5,
    })
    db = SessionLocal()
    try:
        result = await SkillTestRunner.test_run(db, 1, s, {"x": 7})
        assert result.error is None
        assert result.type == "script"
        assert result.result == 14
    finally:
        db.close()


@pytest.mark.asyncio
async def test_test_run_script_security_error_returns_error():
    from lumen_services.skill_test_runner import SkillTestRunner
    from lumen_core.database import SessionLocal
    s = _make_skill("script", type_config={
        "code": "import os", "timeout": 5,
    })
    db = SessionLocal()
    try:
        result = await SkillTestRunner.test_run(db, 1, s, {})
        assert result.error is not None
        assert result.result is None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_test_run_kb_returns_chunks():
    """KB 分支复用 workflow 的 KnowledgeRetrievalNode —— 租户隔离 /
    hybrid / rerank / score_threshold 都在 node 里,不在这里抄一遍。"""
    from lumen_core.workflow.entities import NodeRunResult
    from lumen_services.skill_test_runner import SkillTestRunner
    from lumen_core.database import SessionLocal
    s = _make_skill("knowledge_retrieval", type_config={
        "kb_id": 1, "top_k": 3, "score_threshold": 0.5,
        "query_template": "What is {{topic}}?",
    })
    db = SessionLocal()
    try:
        mock_node = MagicMock()
        mock_node.run = AsyncMock(return_value=NodeRunResult(
            node_id=f"skill_{s.id}",
            output_values={
                "chunks": [
                    {"chunk_id": 1, "content": "chunk1", "score": 0.9},
                    {"chunk_id": 2, "content": "chunk2", "score": 0.8},
                ],
                "merged_text": "chunk1\n\n---\n\nchunk2",
                "count": 2,
                "error": None,
            },
        ))
        with patch(
            "lumen_core.workflow.nodes.knowledge_retrieval.KnowledgeRetrievalNode",
            return_value=mock_node,
        ):
            result = await SkillTestRunner.test_run(db, 1, s, {"topic": "Python"})
        assert result.error is None
        assert result.type == "knowledge_retrieval"
        assert len(result.result) == 2
        assert result.result[0]["content"] == "chunk1"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_test_run_kb_node_error_surfaces_as_error():
    """node 返回 error(比如 KB 不存在 / 跨租户)→ 冒泡成 result.error。"""
    from lumen_core.workflow.entities import NodeRunResult
    from lumen_services.skill_test_runner import SkillTestRunner
    from lumen_core.database import SessionLocal
    s = _make_skill("knowledge_retrieval", type_config={
        "kb_id": 999999, "top_k": 3, "score_threshold": 0.5,
        "query_template": "What is {{topic}}?",
    })
    db = SessionLocal()
    try:
        mock_node = MagicMock()
        mock_node.run = AsyncMock(return_value=NodeRunResult(
            node_id=f"skill_{s.id}",
            output_values={
                "chunks": [], "merged_text": "", "count": 0,
                "error": "KB 999999 not found or inactive",
            },
        ))
        with patch(
            "lumen_core.workflow.nodes.knowledge_retrieval.KnowledgeRetrievalNode",
            return_value=mock_node,
        ):
            result = await SkillTestRunner.test_run(db, 1, s, {"topic": "x"})
        assert result.error == "KB 999999 not found or inactive"
        assert result.result is None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_test_run_tool_returns_mcp_result():
    from lumen_services.skill_test_runner import SkillTestRunner
    from lumen_core.database import SessionLocal
    s = _make_skill("tool", type_config={
        "mcp_server": "demo-mcp", "tool_name": "list_workflows",
    })
    db = SessionLocal()
    try:
        # MCPService.execute_tool 是 async —— 用 AsyncMock。
        mock_mcp = MagicMock()
        mock_mcp.execute_tool = AsyncMock(return_value={
            "workflows": [{"id": 1, "name": "wf1"}],
        })
        with patch(
            "lumen_services.mcp_service.MCPService",
            return_value=mock_mcp,
        ):
            result = await SkillTestRunner.test_run(db, 1, s, {"page": 1})
        assert result.error is None
        assert result.type == "tool"
        assert result.result == {"workflows": [{"id": 1, "name": "wf1"}]}
    finally:
        db.close()


@pytest.mark.asyncio
async def test_test_run_handles_executor_exception():
    from lumen_services.skill_test_runner import SkillTestRunner
    from lumen_core.database import SessionLocal
    s = _make_skill("script", type_config={
        "code": "def main(x): return x", "timeout": 5,
    })
    db = SessionLocal()
    try:
        with patch(
            "lumen_core.sandbox.script_sandbox.ScriptSandbox.execute",
            side_effect=RuntimeError("kaboom"),
        ):
            result = await SkillTestRunner.test_run(db, 1, s, {"x": 1})
        assert result.error == "kaboom"
        assert result.result is None
        assert result.latency_ms >= 0
    finally:
        db.close()
