"""Route ordering helper — static paths must be registered before dynamic ones.

Why
---
Starlette matches routes **in registration order** (first match wins). It does
*not* prefer static segments over parameterized ones the way a naive reading of
the FastAPI docs might suggest. So if a router declares::

    @router.get("/{agent_id}")     # line 200
    @router.get("/count")          # line 609

then a request to ``GET /agents/count`` is matched by ``/{agent_id}`` and dies
with a 422 ``int_parsing`` error instead of reaching the count endpoint.

This is exactly what happened across the API (2026-12-27 pre-launch audit):
``GET /api/v1/agents/count`` and ``GET /api/v1/knowledge/count`` both returned
422 ``int_parsing`` because their ``/{id}`` sibling was declared first — the
two endpoints that actually need a count in the UI (agent list badge,
knowledge base badge).

Rather than reordering declarations by hand in every router file (easy to
regress the next time someone appends a route at the bottom of a file), this
module reorders a router's routes programmatically: comparing the path
segment by segment, a **static** segment always sorts before a
**parameterized** one.

The sort is stable, so routes that cannot shadow each other keep their
original relative order.
"""
from __future__ import annotations

from typing import Any, Tuple

from fastapi import APIRouter


def _sort_key(route: Any) -> Tuple[int, Tuple[int, ...]]:
    """Sort key for a route: static segments before parameterized ones.

    The path is compared **segment by segment** rather than by counting
    parameters, because two paths of equal length can still shadow each other
    when the parameter sits at a different position::

        /workflows/runs/{run_id}   must win over
        /workflows/{workflow_id}/runs

    for the request ``/workflows/runs/123``.
    """
    path = getattr(route, "path", "") or ""
    segments = [s for s in path.split("/") if s]
    flags = tuple(1 if s.startswith("{") else 0 for s in segments)
    return (len(segments), flags)


def sort_static_first(router: APIRouter) -> APIRouter:
    """Reorder ``router.routes`` so static paths are matched before dynamic ones.

    Returns the same router for chaining. Idempotent.
    """
    router.routes.sort(key=_sort_key)
    return router
