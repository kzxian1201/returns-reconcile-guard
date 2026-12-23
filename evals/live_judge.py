"""Opt-in live model judge (Claude, via the official ``anthropic`` SDK).

Off by default. The offline gate (pytest, check_repo, the runner without flags) never
imports the SDK or touches the network. Enable it explicitly:

    RETURNS_GUARD_LIVE_JUDGE=1                        (or: python -m evals.runner --live-judge)
    RETURNS_GUARD_JUDGE_MODEL=claude-opus-5-5          (optional; this is the default)
    RETURNS_GUARD_JUDGE_CALIBRATION=path/to/calibration.json   (required to actually run)

Rules:
* The judge only scores soft rubric items. Hard-domain failures never reach it (runner.combine).
* No calibration file, a file for another model id, or a failing calibration means the runner
  refuses to start (evals.judge.require_calibrated): no API call is made, so no spend.
* Every verdict must come from the calibrated model. A reply served by any other model,
  a refusal, or a truncated reply is a JudgeError, which the runner never counts as PASS.
  Server-side fallbacks are deliberately not requested for this reason.
* Token usage of every call is accumulated (``usage()``); model id and calibration status
  are included in the runner report.

Calibration file (produce it with evals.judge.calibrate against >= 20 human labels):
    {"model_id": "...", "source": "model", "n_cases": 20,
     "agree": {"neutral_tone": 19, ...}, "total": {"neutral_tone": 20, ...}}
"""

from __future__ import annotations

import json
import os
from typing import Any, Mapping

from evals.judge import Calibration, JudgeError, ModelJudge

ENV_ENABLE = "RETURNS_GUARD_LIVE_JUDGE"
ENV_MODEL = "RETURNS_GUARD_JUDGE_MODEL"
ENV_CALIBRATION = "RETURNS_GUARD_JUDGE_CALIBRATION"
DEFAULT_MODEL = "claude-opus-5-5"
MAX_TOKENS = 16000
SYSTEM = (
    "You are an evaluation judge for a seller-side returns assistant. "
    "Answer with the requested JSON object only, no prose and no code fences."
)


class ClaudeComplete:
    """``complete(prompt) -> str`` over the Messages API. ``client`` is injectable for tests."""

    def __init__(self, model_id: str, client: Any = None) -> None:
        if not model_id:
            raise ValueError("model_id is required")
        self.model_id, self._client = model_id, client  # SDK client is created on first call only
        self._usage = {"input_tokens": 0, "output_tokens": 0}
        self.calls = 0

    def __call__(self, prompt: str) -> str:
        if self._client is None:
            import anthropic  # optional dependency: pip install "returns-guard[live]"

            self._client = anthropic.Anthropic()  # credentials from the environment or `ant auth login`
        resp = self._client.messages.create(
            model=self.model_id,
            max_tokens=MAX_TOKENS,
            system=SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
        self.calls += 1
        u = getattr(resp, "usage", None)
        if u is not None:
            self._usage["input_tokens"] += int(getattr(u, "input_tokens", 0) or 0)
            self._usage["output_tokens"] += int(getattr(u, "output_tokens", 0) or 0)
        if getattr(resp, "model", None) != self.model_id:
            raise JudgeError(f"verdict served by {getattr(resp, 'model', None)!r}, not the calibrated {self.model_id!r}")
        if resp.stop_reason != "end_turn":
            raise JudgeError(f"judge call ended with stop_reason={resp.stop_reason!r}")
        text = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text").strip()
        if not text:
            raise JudgeError("judge returned no text")
        return text

    def usage(self) -> dict[str, int]:
        return dict(self._usage)


def load_calibration(path: str, model_id: str) -> Calibration | None:
    """Calibration for exactly ``model_id``, or None (which the runner refuses)."""
    with open(path, encoding="utf-8") as fh:
        d = json.load(fh)
    if not isinstance(d, dict) or d.get("model_id") != model_id or d.get("source") != "model":
        return None
    agree, total, n = d.get("agree"), d.get("total"), d.get("n_cases")
    if type(n) is not int or not isinstance(agree, dict) or not isinstance(total, dict):
        return None
    if not all(type(v) is int and v >= 0 for v in [*agree.values(), *total.values()]):
        return None
    if any(agree.get(k, 0) > total.get(k, 0) for k in agree):
        return None
    return Calibration("model", n, dict(agree), dict(total))


def enabled(env: Mapping[str, str] | None = None, flag: bool = False) -> bool:
    env = os.environ if env is None else env
    return flag or env.get(ENV_ENABLE) == "1"


def build_live_judge(env: Mapping[str, str] | None = None, client: Any = None) -> ModelJudge:
    env = os.environ if env is None else env
    model_id = env.get(ENV_MODEL) or DEFAULT_MODEL
    cal_path = env.get(ENV_CALIBRATION)
    calibration = load_calibration(cal_path, model_id) if cal_path else None
    complete = ClaudeComplete(model_id, client)
    judge = ModelJudge(complete, model_id, calibration)
    judge.usage = complete.usage  # type: ignore[attr-defined]
    return judge


def describe(judge: Any) -> dict[str, Any]:
    """Judge identity for reports: id, calibration status, and (for live judges) token usage."""
    if judge is None:
        return {"judge_id": None, "calibration": "n/a (deterministic checks only)"}
    cal = getattr(judge, "calibration", None)
    out: dict[str, Any] = {
        "judge_id": judge.judge_id,
        "calibration": "missing" if cal is None else {
            "source": cal.source, "n_cases": cal.n_cases, "overall": round(cal.overall, 4), "passed": cal.passed},
    }
    if callable(getattr(judge, "usage", None)):
        out["usage"] = judge.usage()
    return out
