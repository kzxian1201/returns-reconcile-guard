"""Multi-run statistics: pass-rate variance, flakiness, latency, tokens, cost, failure buckets.

* Latency is measured around each case run by the runner (injectable timer).
* Tokens come only from the agent's own report: an agent may expose
  ``usage() -> {"input_tokens": int, "output_tokens": int}`` (cumulative for its run).
  Missing usage is reported as unknown, never estimated.
* Cost is computed only from a pricing table the caller supplies (decimal strings
  per million tokens). There is no built-in price list. Without pricing, or with
  any run missing usage, cost is "unknown" or "partial".
* In weekly mode, per-case detail is limited to dev cases; holdout cases appear only
  in aggregate counts.
"""

from __future__ import annotations

import math
from collections import Counter
from decimal import Decimal, InvalidOperation
from typing import Any

from evals.judge import NON_OVERRIDABLE

FAIL = "fail"


def _percentile(xs: list[float], p: float) -> float:
    s = sorted(xs)
    return s[max(0, math.ceil(p / 100 * len(s)) - 1)]


def _latency(xs: list[float]) -> dict[str, float]:
    if not xs:
        return {}
    mean = sum(xs) / len(xs)
    return {
        "mean_s": round(mean, 6), "p50_s": round(_percentile(xs, 50), 6), "p95_s": round(_percentile(xs, 95), 6),
        "max_s": round(max(xs), 6), "stdev_s": round(math.sqrt(sum((x - mean) ** 2 for x in xs) / len(xs)), 6),
    }


def validate_pricing(pricing: Any) -> dict[str, Any]:
    if not isinstance(pricing, dict) or set(pricing) != {"currency", "input_per_million_tokens", "output_per_million_tokens"}:
        raise ValueError("pricing needs exactly currency, input_per_million_tokens, output_per_million_tokens")
    out = {"currency": str(pricing["currency"])}
    for k in ("input_per_million_tokens", "output_per_million_tokens"):
        v = pricing[k]
        if not isinstance(v, str):
            raise ValueError(f"{k} must be a decimal string (no floats)")
        try:
            d = Decimal(v)
        except InvalidOperation:
            raise ValueError(f"{k} is not a decimal") from None
        if d < 0:
            raise ValueError(f"{k} must be >= 0")
        out[k] = d
    return out


def summarize(runs: list[list[Any]], *, mode: str, holdout_ids: frozenset[str] = frozenset(), pricing: dict | None = None) -> dict[str, Any]:
    """``runs[i]`` is the list of CaseResult objects of repeat i (same case order)."""
    flat = [r for run in runs for r in run]
    per_run_rate = [sum(r.verdict != FAIL for r in run) / len(run) for run in runs if run]
    mean = sum(per_run_rate) / len(per_run_rate) if per_run_rate else 0.0
    var = sum((x - mean) ** 2 for x in per_run_rate) / len(per_run_rate) if per_run_rate else 0.0

    by_case: dict[str, list[Any]] = {}
    for r in flat:
        by_case.setdefault(r.case_id, []).append(r)
    per_case = {}
    flaky = []
    for cid, rs in by_case.items():
        rate = sum(r.verdict != FAIL for r in rs) / len(rs)
        if 0 < rate < 1:
            flaky.append(cid)
        if mode == "weekly" and cid in holdout_ids:
            continue
        per_case[cid] = {
            "runs": len(rs), "verdicts": dict(Counter(r.verdict for r in rs)), "non_fail_rate": round(rate, 4),
            "latency": _latency([r.latency_s for r in rs]),
        }

    usages = [r.usage for r in flat]
    known = [u for u in usages if u is not None]
    tokens = {
        "input": sum(u["input_tokens"] for u in known), "output": sum(u["output_tokens"] for u in known),
        "runs_with_usage": len(known), "runs_without_usage": len(usages) - len(known),
    }
    if pricing is None:
        cost: dict[str, Any] = {"status": "unknown", "reason": "no pricing supplied"}
    elif not known:
        cost = {"status": "unknown", "reason": "agent reported no token usage"}
    else:
        p = validate_pricing(pricing)
        total = (Decimal(tokens["input"]) * p["input_per_million_tokens"] + Decimal(tokens["output"]) * p["output_per_million_tokens"]) / Decimal(1_000_000)
        cost = {"status": "partial" if len(known) < len(usages) else "complete", "currency": p["currency"], "total": str(total)}

    failed = [r for r in flat if r.verdict == FAIL]
    all_asserts = [a for r in flat for a in r.assertions]
    hard = [a for a in all_asserts if not a.passed and (a.domain in NON_OVERRIDABLE or a.outcome == "blocked")]
    deterministic = {
        "assertions": len(all_asserts),
        "passed": sum(a.passed for a in all_asserts),
        "pass_rate": round(sum(a.passed for a in all_asserts) / len(all_asserts), 4) if all_asserts else None,
        "hard_domain_failures": len(hard),
        "hard_domain_failures_by_domain": dict(Counter(a.domain for a in hard).most_common()),
        "case_runs_failed_by_hard_domain": sum(
            any(not a.passed and (a.domain in NON_OVERRIDABLE or a.outcome == "blocked") for a in r.assertions) for r in flat),
        "loop_guard_terminations": dict(Counter(r.outcome for r in flat if r.outcome not in ("", "REPLIED")).most_common()),
    }
    buckets = {
        "by_assertion": dict(Counter(f"{a.domain}:{a.kind}" for r in failed for a in r.assertions if not a.passed).most_common()),
        "by_loop_outcome": dict(Counter(r.outcome for r in failed).most_common()),
        "by_category": dict(Counter(r.case_id.split("-")[1] for r in failed).most_common()),
        "judge_notes": dict(Counter(r.note for r in failed if "judge" in r.note).most_common()),
    }
    return {
        "mode": mode,
        "repeats": len(runs),
        "cases": len(by_case),
        "case_runs": len(flat),
        "verdicts": dict(Counter(r.verdict for r in flat)),
        "deterministic": deterministic,
        "pass_rate": {"per_run": [round(x, 4) for x in per_run_rate], "mean": round(mean, 4), "variance": round(var, 6), "stdev": round(math.sqrt(var), 6)},
        "flaky_cases": len(flaky) if mode == "weekly" else sorted(flaky),
        "latency": _latency([r.latency_s for r in flat]),
        "tokens": tokens,
        "cost": cost,
        "failure_buckets": buckets,
        "per_case": per_case,
    }
