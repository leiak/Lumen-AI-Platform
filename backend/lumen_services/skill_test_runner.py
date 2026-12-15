"""SkillTestRunner — 5-type dry-run wrapper for test-run endpoint (M17)."""
import time
from typing import Any, Dict
from sqlalchemy.orm import Session
from lumen_models.skill_marketplace import SkillMarketplace
from lumen_services.skill_executors.prompt import PromptExecutor
from lumen_schemas.skill import SkillTestRunResult
from lumen_core.skill_errors import SkillExecutionError
import logging

logger = logging.getLogger(__name__)


class SkillTestRunner:
    """Dry-run a skill with sample input. Returns the result + latency.

    M17 supports all 5 skill types:
      - prompt:    render the system prompt (no execution)
      - script:    execute in RestrictedPython sandbox
      - http:      call HttpCaller (SSRF + allowlist still enforced)
      - knowledge_retrieval: query KB, return top-k chunks
      - tool:      call MCP tool, return result
    """

    @staticmethod
    async def test_run(
        db: Session,
        tenant_id: int,
        skill: SkillMarketplace,
        input_args: Dict[str, Any],
    ) -> SkillTestRunResult:
        start = time.time()
        try:
            result = await SkillTestRunner._dispatch(db, tenant_id, skill, input_args)
            latency_ms = int((time.time() - start) * 1000)
            return SkillTestRunResult(
                result=result, latency_ms=latency_ms, type=skill.type,
            )
        except Exception as e:
            latency_ms = int((time.time() - start) * 1000)
            logger.warning(f"SkillTestRunner failed for skill {skill.id}: {e}")
            return SkillTestRunResult(
                result=None, latency_ms=latency_ms, type=skill.type, error=str(e),
            )

    @staticmethod
    async def _dispatch(
        db: Session,
        tenant_id: int,
        skill: SkillMarketplace,
        input_args: Dict[str, Any],
    ) -> Any:
        # 每种 skill type 用**各自**的 config 类 —— 早期版本共用一个 ``cfg``
        # 变量,类型检查器看不出每支的 config 类型不同,运行时也容易拿错字段。
        if skill.type == "prompt":
            executor = PromptExecutor()
            content = executor.to_system_prompt(skill)
            return {"preview": content}

        if skill.type == "script":
            from lumen_core.sandbox.script_sandbox import ScriptSandbox
            from lumen_schemas.skill import ScriptTypeConfig
            script_cfg = ScriptTypeConfig(**(skill.type_config or {}))
            return ScriptSandbox.execute(script_cfg.code, input_args, script_cfg.timeout)

        if skill.type == "http":
            from lumen_core.sandbox.http_caller import HttpCaller
            from lumen_services.skill_executors.http import _resolve_allowed_domains
            from lumen_schemas.skill import HttpTypeConfig
            http_cfg = HttpTypeConfig(**(skill.type_config or {}))
            allowed = _resolve_allowed_domains()
            return HttpCaller.execute(http_cfg, input_args, allowed)

        if skill.type == "knowledge_retrieval":
            from lumen_core.workflow.nodes.knowledge_retrieval import (
                KnowledgeRetrievalNode,
            )
            from lumen_core.workflow.variable_pool import VariablePool
            from lumen_schemas.skill import KnowledgeRetrievalTypeConfig
            kb_cfg = KnowledgeRetrievalTypeConfig(**(skill.type_config or {}))
            # Build query from template
            query = kb_cfg.query_template
            for k, v in input_args.items():
                query = query.replace("{{" + k + "}}", str(v))
            if not query or query == kb_cfg.query_template:
                query = next(iter(input_args.values()), "")
            # 复用 workflow 的 KnowledgeRetrievalNode —— 租户隔离、KB 状态
            # 校验、hybrid + rerank + score_threshold 都在 node 里,自己再
            # 抄一遍迟早跟 node 走偏。
            node = KnowledgeRetrievalNode(
                node_id=f"skill_{skill.id}",
                config={
                    "kb_id": kb_cfg.kb_id,
                    "query": str(query),
                    "top_k": kb_cfg.top_k,
                    "score_threshold": kb_cfg.score_threshold,
                },
                pool=VariablePool(),
                db=db,
                tenant_id=tenant_id,
            )
            node_result = await node.run()
            error = node_result.output_values.get("error")
            if error:
                raise SkillExecutionError(str(error))
            return node_result.output_values.get("chunks", [])

        if skill.type == "tool":
            from lumen_services.mcp_service import MCPService
            from lumen_schemas.skill import ToolTypeConfig
            tool_cfg = ToolTypeConfig(**(skill.type_config or {}))
            mcp = MCPService()
            return await mcp.execute_tool(
                db=db,
                tenant_id=tenant_id,
                tool_name=tool_cfg.tool_name,
                input_data=input_args,
            )

        raise SkillExecutionError(f"Unsupported skill type: {skill.type}")
