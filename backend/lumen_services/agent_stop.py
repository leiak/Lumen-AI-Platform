"""Stop conditions for the agent tool loop (P0-4, 2026-12-12).

The loop used to have exactly one stopping rule, hardcoded in
``ChatService.stream_chat_messages``::

    max_tool_rounds = 5
    for _ in range(max_tool_rounds + 1):
        ...

Two things were wrong with it:

1. **the budget wasn't configurable** — 5 was baked into the source,
   so raising it meant a code change + redeploy;
2. **exhausting the budget was silent** — the user got whatever
   partial text the model happened to emit (often empty), with no
   indication that the turn had been cut short. Downstream that also
   meant ``agent_runs`` couldn't tell a finished turn from a truncated
   one.

This module makes the stop condition explicit and testable:

* **budget** — how many tool rounds we are willing to spend
  (``AGENT_MAX_TOOL_ROUNDS``);
* **progress** — a round whose (tool, arguments, result) triple is
  *identical* to the previous round's adds no information. N such
  rounds in a row (``AGENT_NO_PROGRESS_ROUNDS``) mean the model is
  spinning, and we stop it. Set the limit to 0 to disable the check;
* **conjunction** — the loop only keeps going while the model still
  wants tool calls *and* we have budget *and* the run is still making
  progress. Every early exit is recorded with a reason so the caller
  (and ``agent_runs``) can tell *why* the turn ended.

Known caveat: a legitimate polling loop ("call the status endpoint
until the job finishes") looks exactly like a spinning model when the
status doesn't change. The no-progress limit is therefore generous by
default (3 identical rounds) and can be switched off.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# Stop reasons — persisted in ``agent_runs.extra.stop_reason``.
STOP_MODEL_DONE = "model_done"
STOP_BUDGET_EXHAUSTED = "budget_exhausted"
STOP_NO_PROGRESS = "no_progress"


@dataclass(frozen=True)
class StopPolicy:
    """Budget + progress limits for one agent turn.

    Attributes:
        max_tool_rounds: how many rounds of tool execution we allow.
            The model gets one extra invocation afterwards to summarise
            what it already has (graceful degradation).
        no_progress_rounds: how many consecutive rounds that added *no
            new information* end the turn early. The first round always
            counts as progress (it's the first observation), so a limit
            of 2 means "stop after the third identical round".
            0 disables the check.
    """

    max_tool_rounds: int = 5
    no_progress_rounds: int = 3

    @classmethod
    def from_settings(cls) -> "StopPolicy":
        """Build a policy from the app settings (env-overridable)."""
        try:
            from lumen_core.config import settings

            return cls(
                max_tool_rounds=int(getattr(settings, "AGENT_MAX_TOOL_ROUNDS", 5)),
                no_progress_rounds=int(
                    getattr(settings, "AGENT_NO_PROGRESS_ROUNDS", 3)
                ),
            )
        except Exception:  # noqa: BLE001 — settings must never break the chat
            return cls()


@dataclass(frozen=True)
class StopSignal:
    """Why the agent loop ended."""

    reason: str
    truncated: bool
    tool_rounds: int
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reason": self.reason,
            "truncated": self.truncated,
            "tool_rounds": self.tool_rounds,
            "detail": self.detail,
        }

    @property
    def notice(self) -> str:
        """User-facing degradation notice (empty for a natural stop)."""
        if not self.truncated:
            return ""
        if self.reason == STOP_BUDGET_EXHAUSTED:
            return (
                f"⚠️ 已达到最大工具调用轮次({self.tool_rounds} 轮),"
                "以下回答基于目前已获取的信息。"
            )
        if self.reason == STOP_NO_PROGRESS:
            return (
                "⚠️ 检测到工具调用重复且结果无变化(连续多轮),"
                "已停止本轮工具调用,以下回答基于目前已获取的信息。"
            )
        return "⚠️ 本轮 agent 提前结束,以下回答基于目前已获取的信息。"


@dataclass
class StopController:
    """Tracks the rounds of one agent turn and decides when to stop.

    Pure state machine — no I/O, no clock, no model access — so the
    whole policy is unit-testable.
    """

    policy: StopPolicy = field(default_factory=StopPolicy)
    tool_rounds: int = 0
    consecutive_no_progress: int = 0
    _last_signature: Optional[str] = field(default=None, repr=False)

    # -- progress tracking -------------------------------------------------

    def record_round(self, signature: Optional[str]) -> None:
        """Register one completed round of tool execution.

        ``signature`` identifies the round's *information content* —
        see :func:`round_signature`. A round whose signature equals the
        previous one adds nothing, so it counts towards the
        no-progress limit.
        """
        self.tool_rounds += 1
        if not signature:
            return
        if signature == self._last_signature:
            self.consecutive_no_progress += 1
        else:
            self.consecutive_no_progress = 0
        self._last_signature = signature

    @property
    def no_progress_reached(self) -> bool:
        """True when the run has spun long enough to be cut short."""
        if self.policy.no_progress_rounds <= 0:
            return False
        return self.consecutive_no_progress >= self.policy.no_progress_rounds

    # -- decisions ---------------------------------------------------------

    def budget_exhausted(self) -> bool:
        """True when another round of tool execution is not allowed."""
        return self.tool_rounds >= self.policy.max_tool_rounds

    def signal(self, reason: str, detail: str = "") -> StopSignal:
        """Build the stop signal for ``reason``."""
        return StopSignal(
            reason=reason,
            truncated=reason != STOP_MODEL_DONE,
            tool_rounds=self.tool_rounds,
            detail=detail,
        )


def round_signature(tool_results: List[Dict[str, Any]]) -> Optional[str]:
    """Hash the information content of one round of tool execution.

    ``tool_results`` is a list of ``{"name", "args", "result"}`` dicts.
    Two rounds with the same signature delivered the same information —
    which is exactly what the no-progress check is looking for.

    Returns ``None`` for an empty round (nothing to compare).
    """
    if not tool_results:
        return None
    payload = json.dumps(
        [
            {
                "name": item.get("name"),
                "args": item.get("args"),
                "result": item.get("result"),
            }
            for item in tool_results
        ],
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
