"""Regression tests for the ``WorkflowEdge.sourceHandle`` round-trip.

``create_workflow`` / ``update_workflow`` persist
``WorkflowDefinition.model_dump()`` verbatim into ``workflows.definition``,
and the executor's ``_route()`` reads ``edge.get("sourceHandle", "default")``
to pick condition branches. Before this fix ``WorkflowEdge`` did not
declare the field, so Pydantic silently dropped it on POST/PUT and
condition edges lost their case id on the next run.
"""
from lumen_schemas.workflow import WorkflowDefinition, WorkflowEdge


def test_edge_model_dump_keeps_source_handle():
    edge = WorkflowEdge(
        id="e1", source="cond_1", target="llm_1", sourceHandle="case_1",
    )
    dumped = edge.model_dump()
    assert dumped["sourceHandle"] == "case_1"
    assert "source_handle" not in dumped


def test_edge_without_handle_dumps_executor_default():
    """No handle supplied must serialize the same literal ``_route()``
    falls back to, not ``None`` (``None`` never matches a condition case)."""
    edge = WorkflowEdge(id="e2", source="start_1", target="llm_1")
    dumped = edge.model_dump()
    assert dumped["sourceHandle"] == "default"


def test_definition_model_dump_keeps_edge_source_handle():
    """This is the actual persistence path: the nested edge dumped by
    ``WorkflowDefinition.model_dump()`` must still carry the camelCase key."""
    definition = WorkflowDefinition(
        nodes=[
            {"id": "start_1", "type": "start", "config": {}},
            {"id": "cond_1", "type": "condition", "config": {}},
            {"id": "llm_true", "type": "llm", "config": {}},
        ],
        edges=[
            {"id": "e0", "source": "start_1", "target": "cond_1"},
            {
                "id": "e1",
                "source": "cond_1",
                "target": "llm_true",
                "sourceHandle": "true",
            },
        ],
    )
    payload = definition.model_dump()
    assert payload["edges"][0]["sourceHandle"] == "default"
    assert payload["edges"][1]["sourceHandle"] == "true"
