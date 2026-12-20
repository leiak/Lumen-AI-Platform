"""Agent prompt template rendering — single source of truth for agent personas.

Two chat pipelines exist in this product and both must show the agent the
**same** persona, otherwise the same agent behaves differently depending on
which page the user typed in:

- **Pipeline A** — ``lumen_services/agent_service.py::AgentService.chat``
  (the "AI Agent" page, ``POST /api/v1/agents/{id}/chat``);
- **Pipeline B** — ``lumen_services/chat_features.py::ChatFeatureService.prepare``
  (the main chat page, ``POST /api/v1/chat/stream``).

Before 2026-12-20 pipeline B never injected ``agents.prompt_template`` at
all (zero references in ``chat_features.py``). The observable symptom: with
an agent bound to a knowledge base, the two pipelines answered the very same
question differently — pipeline A said "文档中未找到" when retrieval came
back empty, pipeline B improvised from the model's priors.

The templates in the DB carry a ``{{query}}`` placeholder, e.g.::

    你是 Lumen AI Platform 的产品答疑助手。
    ...
    用户问题:{{query}}

Pipeline A used to splice the raw template in, so the model literally saw
``{{query}}`` instead of the user's question. This module renders the
placeholder so both pipelines feed the model the same text.
"""
from __future__ import annotations

from typing import Optional

#: 支持的占位符写法 —— ``{{query}}``(推荐)和 ``{query}``(历史遗留)。
_QUERY_PLACEHOLDERS = ("{{query}}", "{query}")


def render_agent_prompt_template(
    template: Optional[str], query: str
) -> str:
    """Render an agent's ``prompt_template`` with the actual user question.

    Args:
        template: Raw ``agents.prompt_template`` text. ``None`` / empty
            returns an empty string.
        query: The user's question for this turn.

    Returns:
        The rendered persona text. The original text is returned unchanged
        (minus surrounding whitespace) when it carries no placeholder.
    """
    if not template:
        return ""
    text = template
    for placeholder in _QUERY_PLACEHOLDERS:
        if placeholder in text:
            text = text.replace(placeholder, query)
    return text.strip()
