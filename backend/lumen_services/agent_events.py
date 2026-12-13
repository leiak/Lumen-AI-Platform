"""Agent SSE event payloads — the wire format of the transparency events.

P0-3 (2026-12-12): ``/chat/stream`` used to emit only
``{"content": ..., "done": bool}``. The frontend had no idea what the
agent was doing between "user sent" and "answer arrived" — a turn that
burned 40 s across 3 HTTP tool calls looked like a frozen page.

This module defines the *typed* event payloads so the backend and the
frontend share one vocabulary:

===============  ==========================================================
``type``         meaning
===============  ==========================================================
``content``      a chunk of the assistant's answer (text streaming)
``tool_call``    the model decided to call a tool — fired *before* exec
``tool_result``  the tool finished (ok / error / duration)
``step``         a generic agent step (currently the LLM round)
``done``         final event, carries metadata (sources / skills / ids)
===============  ==========================================================

Backward compatibility: every event keeps the legacy flat fields where
they existed (``content`` on text chunks, ``done`` on the last event),
so an old frontend that only knows ``parsed.content`` / ``parsed.done``
keeps working against a new backend.

Privacy: tool arguments and results are **truncated previews**, never
the full payload — the full version lives in the ``agent_steps`` table
(P0-2) where it is subject to the retention window.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

# Event type discriminators — keep in sync with frontend/types/chat.ts.
EVENT_CONTENT = "content"
EVENT_TOOL_CALL = "tool_call"
EVENT_TOOL_RESULT = "tool_result"
EVENT_STEP = "step"
EVENT_DONE = "done"

# Preview length caps (chars) for anything echoed back to the browser.
_ARGS_PREVIEW_LIMIT = 200
_RESULT_PREVIEW_LIMIT = 200
_ERROR_LIMIT = 300


def _text(value: Any, limit: int) -> Optional[str]:
    """Render ``value`` as a truncated one-line string.

    Returns ``None`` for empty values so the JSON payload stays clean
    (the frontend checks ``if (payload.error)``).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        try:
            value = repr(value)
        except Exception:  # noqa: BLE001 — repr of a hostile object may raise
            value = "<unrepresentable>"
    value = value.strip()
    if not value:
        return None
    if len(value) > limit:
        return value[:limit] + "…"
    return value


def build_tool_call_event(step: Dict[str, Any]) -> Dict[str, Any]:
    """Build the ``tool_call`` event from a tool-call descriptor.

    ``step`` is the dict produced right before the tool is executed:
    ``{"index", "name", "call_id", "args"}``.
    """
    args = step.get("args")
    args_preview = None
    if isinstance(args, dict) and args:
        args_preview = _text(
            ", ".join(f"{k}={args[k]!r}" for k in sorted(args.keys())),
            _ARGS_PREVIEW_LIMIT,
        )
    return {
        "type": EVENT_TOOL_CALL,
        "tool_call": {
            "index": step.get("index"),
            "name": step.get("name"),
            "call_id": step.get("call_id"),
            "args_preview": args_preview,
        },
    }


def build_tool_result_event(step: Dict[str, Any]) -> Dict[str, Any]:
    """Build the ``tool_result`` event from an executed-tool step dict.

    ``step`` is the dict produced by ``ChatService._execute_tool_call``:
    ``{"index", "name", "call_id", "args", "ok", "error", "duration_ms",
    "result_preview"}``.
    """
    return {
        "type": EVENT_TOOL_RESULT,
        "tool_result": {
            "index": step.get("index"),
            "name": step.get("name"),
            "call_id": step.get("call_id"),
            "ok": bool(step.get("ok", True)),
            "error": _text(step.get("error"), _ERROR_LIMIT),
            "duration_ms": step.get("duration_ms"),
            "result_preview": _text(step.get("result_preview"), _RESULT_PREVIEW_LIMIT),
            # P1-3:工具结果的接地校验结论(有才带)。前端可以据此显示
            # "结果未通过校验,已让模型重试"。
            "verification": step.get("verification"),
        },
    }


def build_step_event(step: Dict[str, Any]) -> Dict[str, Any]:
    """Build the generic ``step`` event from an LLM-step dict.

    ``step`` is the dict produced by ``ChatService._emit_llm_step``:
    ``{"index", "model", "ok", "error", "duration_ms", "messages_count",
    "content_chars", "content_preview", "tool_calls", "usage"}``.
    """
    usage = step.get("usage") or {}
    input_tokens = usage.get("input_tokens") if isinstance(usage, dict) else None
    output_tokens = usage.get("output_tokens") if isinstance(usage, dict) else None
    total_tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
    tool_calls = step.get("tool_calls") or []
    return {
        "type": EVENT_STEP,
        "step": {
            "kind": "llm",
            "index": step.get("index"),
            "model": step.get("model"),
            "ok": bool(step.get("ok", True)),
            "error": _text(step.get("error"), _ERROR_LIMIT),
            "duration_ms": step.get("duration_ms"),
            "content_chars": step.get("content_chars"),
            "tool_call_count": len(tool_calls) if isinstance(tool_calls, list) else 0,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
        },
    }
