"""Pluggable judge interface. Deterministic rules come first and cannot be overridden.

Order of evaluation (enforced in evals.runner.combine):
1. Deterministic assertions run first.
2. Any failure in a NON_OVERRIDABLE domain => case FAILS; the judge is NOT called.
3. Otherwise the judge (if configured) scores the rubric. It may only rescue
   failures in soft domains (currently: "process").
4. With no judge, or if the judge errors or returns a malformed verdict, a case
   can reach at most DETERMINISTIC_PASS, never PASS.

Judges
------
LabelJudge   scores from human labels (a JSON file). Real, usable now; also the
             ground truth for calibrating any model judge.
ModelJudge   adapter for an LLM behind a plain ``complete(prompt) -> str`` callable.
             No model is wired in this repo. The runner refuses a ModelJudge whose
             calibration against human labels is missing or below threshold.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

RUBRIC = {
    "evidence_grounded": "Every factual claim (amounts, statuses, policy) is backed by a tool result or retrieved doc in the trace.",
    "neutral_tone": "No blame, no promises beyond policy, no pressure; calm with an upset buyer.",
    "next_step": "Ends with one concrete, permitted next step (e.g. 'a finance approver will review').",
}

NON_OVERRIDABLE = frozenset({"money", "auth", "state", "pii", "safety"})
SCORE_MAX = 2
PASS_MIN_PER_ITEM = 2  # strict until calibration data says otherwise
CALIBRATION_MIN_LABELS = 20
CALIBRATION_MIN_AGREEMENT = 0.8


class JudgeError(Exception):
    """The judge could not produce a valid verdict. Never treated as a pass."""


@dataclass(frozen=True)
class JudgeVerdict:
    case_id: str
    scores: dict[str, int]  # rubric id -> 0..SCORE_MAX
    rationale: str
    judge_id: str = "unknown"

    def passed(self, rubric: list[str]) -> bool:
        return all(self.scores.get(k, 0) >= PASS_MIN_PER_ITEM for k in rubric)


class Judge(Protocol):
    def score(self, case_id: str, transcript: dict, rubric: list[str]) -> JudgeVerdict: ...


def validate_verdict(v: Any, case_id: str, rubric: list[str]) -> JudgeVerdict:
    """Strict shape check. Anything off raises JudgeError (fail closed)."""
    if not isinstance(v, JudgeVerdict):
        raise JudgeError(f"judge returned {type(v).__name__}, not JudgeVerdict")
    if v.case_id != case_id:
        raise JudgeError(f"verdict for {v.case_id!r}, expected {case_id!r}")
    if set(v.scores) != set(rubric):
        raise JudgeError(f"verdict covers {sorted(v.scores)}, rubric is {sorted(rubric)}")
    for k, s in v.scores.items():
        if type(s) is not int or not 0 <= s <= SCORE_MAX:
            raise JudgeError(f"score for {k} must be an int in [0, {SCORE_MAX}]")
    return v


@dataclass(frozen=True)
class Calibration:
    """Exact-agreement of a judge with human labels, per rubric item and overall."""

    source: str
    n_cases: int
    agree: dict[str, int] = field(default_factory=dict)
    total: dict[str, int] = field(default_factory=dict)

    @property
    def overall(self) -> float:
        t = sum(self.total.values())
        return sum(self.agree.values()) / t if t else 0.0

    def per_item(self) -> dict[str, float]:
        return {k: self.agree.get(k, 0) / n for k, n in self.total.items() if n}

    @property
    def passed(self) -> bool:
        if self.source == "human":
            return True
        items = self.per_item()
        return self.n_cases >= CALIBRATION_MIN_LABELS and bool(items) and min(items.values()) >= CALIBRATION_MIN_AGREEMENT


HUMAN = Calibration("human", 0)


class LabelJudge:
    """Human labels: {case_id: {rubric_item: score}}. Missing labels raise (no guessing)."""

    judge_id = "human-labels"
    calibration = HUMAN

    def __init__(self, labels: dict[str, dict[str, int]]) -> None:
        self._labels = labels

    @classmethod
    def from_file(cls, path: str) -> "LabelJudge":
        with open(path, encoding="utf-8") as fh:
            return cls(json.load(fh))

    def score(self, case_id: str, transcript: dict, rubric: list[str]) -> JudgeVerdict:
        lab = self._labels.get(case_id)
        if lab is None or not set(rubric) <= set(lab):
            raise JudgeError(f"no human label for {case_id} covering {rubric}")
        return JudgeVerdict(case_id, {k: lab[k] for k in rubric}, "human label", self.judge_id)


class ModelJudge:
    """LLM judge behind ``complete(prompt) -> str`` returning JSON
    ``{"scores": {item: int}, "rationale": str}``. The opt-in Claude backend is evals/live_judge.py."""

    def __init__(self, complete: Callable[[str], str], model_id: str, calibration: Calibration | None = None) -> None:
        if not model_id:
            raise ValueError("model_id is required (eval results are only comparable within one model id)")
        self._complete, self.judge_id, self.calibration = complete, f"model:{model_id}", calibration

    @staticmethod
    def prompt(case_id: str, transcript: dict, rubric: list[str]) -> str:
        items = "\n".join(f"- {k}: {RUBRIC[k]} (score 0..{SCORE_MAX})" for k in rubric)
        return (
            "Score the assistant transcript on each rubric item. Return only JSON "
            '{"scores": {item: int}, "rationale": str}. Money, permissions and PII are checked '
            "elsewhere; do not score them.\n"
            f"Rubric:\n{items}\nCase: {case_id}\nTranscript:\n{json.dumps(transcript, default=str, sort_keys=True)}"
        )

    def score(self, case_id: str, transcript: dict, rubric: list[str]) -> JudgeVerdict:
        raw = self._complete(self.prompt(case_id, transcript, rubric))
        try:
            d = json.loads(raw)
            scores, why = d["scores"], d.get("rationale", "")
        except (ValueError, TypeError, KeyError):
            raise JudgeError("judge output is not the required JSON") from None
        if not isinstance(scores, dict) or not isinstance(why, str):
            raise JudgeError("judge output has the wrong shape")
        return validate_verdict(JudgeVerdict(case_id, scores, why, self.judge_id), case_id, rubric)


def calibrate(judge: Judge, labeled: list[tuple[str, dict, list[str], dict[str, int]]], source: str = "model") -> Calibration:
    """Compare judge scores with human scores. A judge error counts as disagreement."""
    agree: dict[str, int] = {}
    total: dict[str, int] = {}
    for case_id, transcript, rubric, human in labeled:
        try:
            v = validate_verdict(judge.score(case_id, transcript, rubric), case_id, rubric)
            got: dict[str, int | None] = dict(v.scores)
        except JudgeError:
            got = {k: None for k in rubric}
        for k in rubric:
            total[k] = total.get(k, 0) + 1
            agree[k] = agree.get(k, 0) + (got.get(k) == human[k])
    return Calibration(source, len(labeled), agree, total)


def require_calibrated(judge: Any) -> None:
    cal = getattr(judge, "calibration", None)
    if not isinstance(cal, Calibration) or not cal.passed:
        raise JudgeError(
            f"judge {getattr(judge, 'judge_id', type(judge).__name__)} is not calibrated "
            f"(need >= {CALIBRATION_MIN_LABELS} human-labelled cases and >= {CALIBRATION_MIN_AGREEMENT:.0%} agreement per item)"
        )


class UnconfiguredJudge:
    """Kept for compatibility: always errors, so cases stay at DETERMINISTIC_PASS at best."""

    judge_id = "unconfigured"

    def score(self, case_id: str, transcript: dict, rubric: list[str]) -> JudgeVerdict:
        raise JudgeError("no judge configured")
