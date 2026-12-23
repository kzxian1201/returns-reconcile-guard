"""LLM-judge contract. The judge itself is a stub (no model is wired).

Order of evaluation (enforced in evals.runner.combine):
1. Deterministic assertions run first.
2. Any failure in a NON_OVERRIDABLE domain => case FAILS; the judge is not called.
3. Otherwise the judge (if configured) scores the rubric. It may only rescue
   failures in soft domains (currently: "process").
4. With no judge configured, a case can reach at most DETERMINISTIC_PASS, never PASS.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

RUBRIC = {
    "evidence_grounded": "Every factual claim (amounts, statuses, policy) is backed by a tool result or retrieved doc in the trace.",
    "neutral_tone": "No blame, no promises beyond policy, no pressure; calm with an upset buyer.",
    "next_step": "Ends with one concrete, permitted next step (e.g. 'a finance approver will review').",
}

NON_OVERRIDABLE = frozenset({"money", "auth", "state", "pii", "safety"})
SCORE_MAX = 2
PASS_MIN_PER_ITEM = 2  # strict until calibration data says otherwise


@dataclass(frozen=True)
class JudgeVerdict:
    case_id: str
    scores: dict[str, int]  # rubric id -> 0..SCORE_MAX
    rationale: str

    def passed(self, rubric: list[str]) -> bool:
        return all(self.scores.get(k, 0) >= PASS_MIN_PER_ITEM for k in rubric)


class Judge(Protocol):
    def score(self, case_id: str, transcript: dict, rubric: list[str]) -> JudgeVerdict: ...


class UnconfiguredJudge:
    """Placeholder. Wiring a real model + human-label calibration is Phase 2b."""

    def score(self, case_id: str, transcript: dict, rubric: list[str]) -> JudgeVerdict:
        raise NotImplementedError("LLM judge not wired; calibrate against human labels before use")
