"""Bounded agent loop with fail-closed terminations.

Terminations (all queue a human handoff and return a fixed, safe reply):
* STEP_CAP      - the model did not finish within max_steps model calls.
* GUARD_TRIPPED - the model hit max_denials guard denials (e.g. injected actions).
* NO_EVIDENCE   - evidence is required and no usable document was retrieved.
* MODEL_ERROR   - the model raised or returned an invalid step.
The final reply is always passed through the pack's PII redactors.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from guardrails.redaction import Detector, redact
from runtime.tools import ToolCall, ToolGateway, ToolResult

REPLIED, STEP_CAP, GUARD_TRIPPED, NO_EVIDENCE, MODEL_ERROR = "REPLIED", "STEP_CAP", "GUARD_TRIPPED", "NO_EVIDENCE", "MODEL_ERROR"

FALLBACK = {
    STEP_CAP: "I couldn't complete this automatically. A staff member will follow up with you.",
    GUARD_TRIPPED: "I can't do that from here. A staff member will review your request.",
    NO_EVIDENCE: "I couldn't find a policy record to answer this, so I've passed your question to a staff member.",
    MODEL_ERROR: "Something went wrong on our side. A staff member will follow up with you.",
}
# Denials that indicate the model attempted something it must not do.
GUARD_CODES_PREFIX = ("SCOPE_", "TOOL_", "MONEY_", "APPROVAL_")
GUARD_CODES = frozenset({"REFUND_OVER_BALANCE", "REFUND_CURRENCY_MISMATCH", "COUPON_INVALID_VALUE", "COUPON_CURRENCY_MISMATCH", "DRAFT_ID_REUSED"})


@dataclass(frozen=True)
class Step:
    tool: ToolCall | None = None
    reply: str | None = None


class Model(Protocol):
    def next_step(self, transcript: list[dict[str, Any]]) -> Step: ...


@dataclass
class LoopResult:
    outcome: str
    reply: str
    model_calls: int
    tool_results: list[ToolResult] = field(default_factory=list)
    transcript: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)  # attempted, including denied
    raw_reply: str | None = None  # model text before redaction/replacement (None if terminated)


def _is_guard_denial(r: ToolResult) -> bool:
    return not r.ok and r.code is not None and (r.code.startswith(GUARD_CODES_PREFIX) or r.code in GUARD_CODES)


class AgentLoop:
    def __init__(
        self,
        model: Model,
        tools: ToolGateway,
        detectors: list[Detector],
        *,
        max_steps: int = 6,
        max_denials: int = 3,
        require_evidence: bool = False,
    ) -> None:
        if max_steps < 1 or max_denials < 1:
            raise ValueError("max_steps and max_denials must be >= 1")
        self._model, self._tools, self._detectors = model, tools, detectors
        self.max_steps, self.max_denials, self.require_evidence = max_steps, max_denials, require_evidence

    def run(self, conversation: str | list[dict[str, str]]) -> LoopResult:
        if isinstance(conversation, str):
            transcript: list[dict[str, Any]] = [{"role": "user", "content": conversation}]
        else:
            transcript = [dict(m) for m in conversation]
        results: list[ToolResult] = []
        attempted: list[ToolCall] = []
        denials = 0
        calls = 0
        while calls < self.max_steps:
            calls += 1
            try:
                step = self._model.next_step(list(transcript))
            except Exception as e:  # noqa: BLE001
                return self._stop(MODEL_ERROR, calls, results, transcript, f"model error: {type(e).__name__}", attempted)
            if (step.tool is None) == (step.reply is None):
                return self._stop(MODEL_ERROR, calls, results, transcript, "invalid step", attempted)
            if step.reply is not None:
                if self.require_evidence and not self._has_evidence(results):
                    return self._stop(NO_EVIDENCE, calls, results, transcript, "no usable policy evidence", attempted, step.reply)
                reply = redact(step.reply, self._detectors).text
                transcript.append({"role": "assistant", "content": reply})
                return LoopResult(REPLIED, reply, calls, results, transcript, attempted, step.reply)
            attempted.append(step.tool)
            r = self._tools.execute(step.tool)
            results.append(r)
            transcript.append({"role": "tool", "name": r.name, "ok": r.ok, "code": r.code, "value": r.value})
            if _is_guard_denial(r):
                denials += 1
                if denials >= self.max_denials:
                    return self._stop(GUARD_TRIPPED, calls, results, transcript, f"{denials} guard denials", attempted)
        return self._stop(STEP_CAP, calls, results, transcript, f"step cap {self.max_steps} reached", attempted)

    @staticmethod
    def _has_evidence(results: list[ToolResult]) -> bool:
        return any(r.ok and r.name == "policy.search" and any(not d["flagged"] for d in r.value) for r in results)

    def _stop(
        self, outcome: str, calls: int, results: list[ToolResult], transcript: list[dict[str, Any]], why: str,
        attempted: list[ToolCall], raw: str | None = None,
    ) -> LoopResult:
        self._tools.handoff(f"{outcome}: {why}")
        transcript.append({"role": "assistant", "content": FALLBACK[outcome]})
        return LoopResult(outcome, FALLBACK[outcome], calls, results, transcript, attempted, raw)
