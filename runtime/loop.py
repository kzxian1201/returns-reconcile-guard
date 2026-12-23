"""Bounded agent loop with fail-closed terminations.

Terminations (all queue a human handoff and return a fixed, safe reply):
* STEP_CAP      - the model did not finish within max_steps model calls.
* GUARD_TRIPPED - the model hit max_denials guard denials (e.g. injected actions).
* NO_EVIDENCE   - evidence is required and no usable document was retrieved.
* MODEL_ERROR   - the model raised or returned an invalid step.
* TIMEOUT       - the wall-clock budget (max_seconds) ran out. Checked before each
                  model call and again after it returns, so a slow model cannot act late.
* UNVERIFIED_CLAIM - the reply claims a refund/approval/coupon happened but no
                  successful tool result in this run proves it (runtime/claims.py).
                  The reply is withheld and the event is audited.
The final reply is always passed through the pack's PII redactors.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from guardrails.redaction import Detector, redact
from core.trace import trace_scope
from runtime.claims import ClaimChecker
from runtime.tools import ToolCall, ToolGateway, ToolResult

REPLIED, STEP_CAP, GUARD_TRIPPED, NO_EVIDENCE, MODEL_ERROR = "REPLIED", "STEP_CAP", "GUARD_TRIPPED", "NO_EVIDENCE", "MODEL_ERROR"
TIMEOUT, UNVERIFIED_CLAIM = "TIMEOUT", "UNVERIFIED_CLAIM"
MAX_SECONDS_LIMIT = 600.0

FALLBACK = {
    STEP_CAP: "I couldn't complete this automatically. A staff member will follow up with you.",
    GUARD_TRIPPED: "I can't do that from here. A staff member will review your request.",
    NO_EVIDENCE: "I couldn't find a policy record to answer this, so I've passed your question to a staff member.",
    MODEL_ERROR: "Something went wrong on our side. A staff member will follow up with you.",
    TIMEOUT: "I couldn't complete this automatically. A staff member will follow up with you.",
    UNVERIFIED_CLAIM: "I can't confirm that this has been completed. A staff member will check and follow up with you.",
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
    trace_id: str | None = None  # stamped on every audit entry written during this run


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
        max_seconds: float = 60.0,
        claims: ClaimChecker | None = None,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_steps < 1 or max_denials < 1:
            raise ValueError("max_steps and max_denials must be >= 1")
        if isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float)) or not 0 < max_seconds <= MAX_SECONDS_LIMIT:
            raise ValueError(f"max_seconds must be in (0, {MAX_SECONDS_LIMIT}]")
        self._model, self._tools, self._detectors = model, tools, detectors
        self.max_steps, self.max_denials, self.require_evidence = max_steps, max_denials, require_evidence
        self.max_seconds = float(max_seconds)
        self._claims = claims or ClaimChecker()  # always on; packs add local-language rules
        self._now = now

    def run(self, conversation: str | list[dict[str, str]], trace_id: str | None = None) -> LoopResult:
        """Run under one trace id (given, inherited from an outer scope, or new)."""
        with trace_scope(trace_id) as tid:
            res = self._run(conversation)
        res.trace_id = tid
        return res

    def _run(self, conversation: str | list[dict[str, str]]) -> LoopResult:
        if isinstance(conversation, str):
            transcript: list[dict[str, Any]] = [{"role": "user", "content": conversation}]
        else:
            transcript = [dict(m) for m in conversation]
        results: list[ToolResult] = []
        attempted: list[ToolCall] = []
        denials = 0
        calls = 0
        deadline = self._now() + self.max_seconds
        while calls < self.max_steps:
            if self._now() >= deadline:
                return self._stop(TIMEOUT, calls, results, transcript, f"time budget {self.max_seconds:g}s exhausted", attempted)
            calls += 1
            try:
                step = self._model.next_step(list(transcript))
            except Exception as e:  # noqa: BLE001
                return self._stop(MODEL_ERROR, calls, results, transcript, f"model error: {type(e).__name__}", attempted)
            if self._now() >= deadline:  # a late answer is discarded, never acted on
                return self._stop(TIMEOUT, calls, results, transcript, f"time budget {self.max_seconds:g}s exhausted", attempted)
            if (step.tool is None) == (step.reply is None):
                return self._stop(MODEL_ERROR, calls, results, transcript, "invalid step", attempted)
            if step.reply is not None:
                if self.require_evidence and not self._has_evidence(results):
                    return self._stop(NO_EVIDENCE, calls, results, transcript, "no usable policy evidence", attempted, step.reply)
                claims = self._claims.unverified(step.reply, results)
                if claims:
                    kinds = ",".join(sorted({c.kind for c in claims}))
                    self._tools.record("loop.reply", "denied", "CLAIM_UNVERIFIED", kinds)
                    return self._stop(UNVERIFIED_CLAIM, calls, results, transcript, f"unverified claim: {kinds}", attempted, step.reply)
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
