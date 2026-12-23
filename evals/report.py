"""Eval report schema check and Markdown rendering.

The JSON report is produced by evals.runner (run_repeated + summarize + judge identity).
``validate_report`` is a dependency-free structural check used by tests and before a
report is published; ``render_markdown`` gives a short human summary of the same data.
"""

from __future__ import annotations

from typing import Any

# key -> expected type(s); nested dicts are checked one level deep below.
REQUIRED: dict[str, Any] = {
    "run": dict, "mode": str, "repeats": int, "cases": int, "case_runs": int, "verdicts": dict,
    "deterministic": dict, "pass_rate": dict, "flaky_cases": (list, int), "latency": dict,
    "tokens": dict, "cost": dict, "failure_buckets": dict, "per_case": dict, "judge": dict,
}
NESTED: dict[str, tuple[str, ...]] = {
    "run": ("agent", "agent_kind", "live_judge", "network"),
    "deterministic": ("assertions", "passed", "pass_rate", "hard_domain_failures", "loop_guard_terminations"),
    "pass_rate": ("per_run", "mean", "variance", "stdev"),
    "tokens": ("input", "output", "runs_with_usage", "runs_without_usage"),
    "cost": ("status",),
    "failure_buckets": ("by_assertion", "by_loop_outcome", "by_category", "judge_notes"),
    "judge": ("judge_id", "calibration"),
}
COST_STATUS = {"unknown", "partial", "complete"}


def validate_report(rep: Any) -> list[str]:
    if not isinstance(rep, dict):
        return ["report is not an object"]
    errs = [f"missing or wrong type: {k}" for k, t in REQUIRED.items() if not isinstance(rep.get(k), t)]
    for k, keys in NESTED.items():
        if isinstance(rep.get(k), dict):
            errs += [f"{k}.{sub}: missing" for sub in keys if sub not in rep[k]]
    if isinstance(rep.get("cost"), dict) and rep["cost"].get("status") not in COST_STATUS:
        errs.append("cost.status: not one of unknown|partial|complete")
    if isinstance(rep.get("pass_rate"), dict) and isinstance(rep.get("repeats"), int):
        if len(rep["pass_rate"].get("per_run", [])) != rep["repeats"]:
            errs.append("pass_rate.per_run: length differs from repeats")
    if rep.get("mode") == "weekly" and not isinstance(rep.get("flaky_cases"), int):
        errs.append("flaky_cases: weekly reports must give a count only")
    return errs


def render_markdown(rep: dict[str, Any]) -> str:
    run, det, pr, lat, tok, cost, judge = (rep[k] for k in ("run", "deterministic", "pass_rate", "latency", "tokens", "cost", "judge"))
    cal = judge["calibration"]
    cal_txt = cal if isinstance(cal, str) else f"{cal['source']}, n={cal['n_cases']}, overall={cal['overall']}, passed={cal['passed']}"
    lines = [
        f"# Eval report ({rep['mode']}, {rep['repeats']} repeat(s))",
        "",
        f"- Agent: `{run['agent']}` ({run['agent_kind']})",
        f"- Live judge: {run['live_judge']}; network calls: {run['network']}",
        f"- Judge: `{judge['judge_id']}`; calibration: {cal_txt}",
    ]
    if judge.get("calibration_labels"):
        lines.append(f"- Calibration labels: {judge['calibration_labels']}")
    if judge.get("warning"):
        lines.append(f"- **Warning:** {judge['warning']}")
    lines += [
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Cases x repeats | {rep['cases']} x {rep['repeats']} = {rep['case_runs']} |",
        f"| Verdicts | {', '.join(f'{k}: {v}' for k, v in sorted(rep['verdicts'].items()))} |",
        f"| Non-fail rate per run | {pr['per_run']} (mean {pr['mean']}, variance {pr['variance']}) |",
        f"| Deterministic assertions passed | {det['passed']}/{det['assertions']} ({det['pass_rate']}) |",
        f"| Hard-domain failures (never overridable) | {det['hard_domain_failures']} |",
        f"| Loop guard terminations | {det['loop_guard_terminations'] or 'none'} |",
        f"| Flaky cases | {rep['flaky_cases']} |",
        f"| Latency mean / p95 / max (s) | {lat.get('mean_s')} / {lat.get('p95_s')} / {lat.get('max_s')} |",
        f"| Agent tokens in / out | {tok['input']} / {tok['output']} (runs without usage: {tok['runs_without_usage']}) |",
        f"| Agent cost | {cost['status']}{' ' + cost.get('currency', '') + ' ' + cost['total'] if 'total' in cost else ''} |",
    ]
    if judge.get("usage"):
        lines.append(f"| Judge tokens in / out | {judge['usage']['input_tokens']} / {judge['usage']['output_tokens']} |")
    fb = rep["failure_buckets"]
    lines += ["", "## Failure buckets", ""]
    for name in ("by_assertion", "by_loop_outcome", "by_category", "judge_notes"):
        items = fb.get(name) or {}
        lines.append(f"- {name}: " + (", ".join(f"`{k}` {v}" for k, v in list(items.items())[:10]) if items else "none"))
    return "\n".join(lines) + "\n"
