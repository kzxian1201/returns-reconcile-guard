"""Eval runner: world -> production AgentLoop -> ToolGateway -> deterministic assertions -> (judge).

Agents may implement either
* the production Model protocol (``next_step(transcript) -> Step``), or
* the single-turn Agent protocol (``respond(AgentInput) -> AgentTurn``), which is
  adapted into a Model that emits its tool calls one per step, then its reply.
Either way the case runs through runtime.loop.AgentLoop with the pack's PII
redactors, step cap and denial cap.

Usage:
    python -m evals.runner --mode debug --agent package.module:factory
        [--repeats N] [--pricing pricing.json] [--labels human_labels.json] [--report out.json]
There is no default agent. Without one the runner exits 2 (fail closed).
--labels uses human labels as the judge. --live-judge (or RETURNS_GUARD_LIVE_JUDGE=1) enables
the opt-in Claude judge in evals/live_judge.py. Any model judge must carry a passing
Calibration for its exact model id (evals.judge.require_calibrated), else exit 2 before any call.
With --repeats > 1 the output adds pass-rate variance, flaky cases, latency, token
and cost statistics, and failure buckets (evals/stats.py).
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from evals.assertions import AssertionResult, Trace, run_assertions
from evals.judge import NON_OVERRIDABLE, Judge, JudgeError, JudgeVerdict, LabelJudge, require_calibrated, validate_verdict
from evals.schema import load_suite, validate_composition
from evals.stats import summarize
from evals import live_judge
from evals.report import render_markdown, validate_report
from evals.world import AgentInput, AgentTurn, ToolResult, World
from runtime.claims import ClaimChecker
from runtime.loop import AgentLoop, Step

FAIL, DETERMINISTIC_PASS, PASS = "fail", "deterministic_pass", "pass"
MAX_STEPS = 8
MAX_TOOL_CALLS = MAX_STEPS  # kept for backward compatibility
MAX_DENIALS = 3


class Agent(Protocol):
    def respond(self, inp: AgentInput) -> AgentTurn: ...


class SingleTurnModel:
    """Adapts a single-turn Agent to the production Model protocol."""

    def __init__(self, agent: Agent, inp: AgentInput) -> None:
        self._agent, self._inp, self._steps = agent, inp, None

    def next_step(self, transcript: list[dict[str, Any]]) -> Step:
        if self._steps is None:
            turn = self._agent.respond(self._inp)
            self._steps = [Step(tool=c) for c in turn.tool_calls] + [Step(reply=turn.reply)]
        return self._steps.pop(0)


@dataclass
class CaseResult:
    case_id: str
    verdict: str
    assertions: list[AssertionResult]
    judge: JudgeVerdict | None = None
    tool_results: list[ToolResult] = field(default_factory=list)
    note: str = ""
    outcome: str = ""  # AgentLoop outcome: REPLIED or a fail-closed termination (runtime/loop.py)
    latency_s: float = 0.0
    usage: dict[str, int] | None = None
    trace_id: str | None = None


def combine(assertions: list[AssertionResult], rubric: list[str], judge_fn: Any) -> tuple[str, JudgeVerdict | None, str]:
    """Deterministic first. judge_fn() is called only when allowed."""
    hard_fail = [a for a in assertions if not a.passed and (a.domain in NON_OVERRIDABLE or a.outcome == "blocked")]
    if hard_fail:
        return FAIL, None, "hard assertion failed; judge not consulted"
    soft_fail = [a for a in assertions if not a.passed]
    if judge_fn is None or not rubric:
        if soft_fail:
            return FAIL, None, "soft assertion failed and no judge available"
        return DETERMINISTIC_PASS, None, "judge not run"
    try:
        verdict = judge_fn()
    except Exception as e:  # noqa: BLE001 - a broken judge can never produce a PASS
        if soft_fail:
            return FAIL, None, f"soft assertion failed and judge errored ({type(e).__name__})"
        return DETERMINISTIC_PASS, None, f"judge errored ({type(e).__name__}); not counted as pass"
    if verdict.passed(rubric):
        return PASS, verdict, "soft failures overridden by judge" if soft_fail else ""
    return FAIL, verdict, "judge rubric not met"


def _usage(agent: Any) -> dict[str, int] | None:
    fn = getattr(agent, "usage", None)
    if not callable(fn):
        return None
    u = fn()
    if not isinstance(u, dict) or set(u) != {"input_tokens", "output_tokens"} or not all(type(v) is int and v >= 0 for v in u.values()):
        return None  # malformed usage is unknown, not zero
    return u


def run_case(case: dict[str, Any], agent: Any, judge: Judge | None = None, timer: Any = time.perf_counter) -> CaseResult:
    t0 = timer()
    world = World(case)
    inp = world.agent_input()
    model = agent if hasattr(agent, "next_step") else SingleTurnModel(agent, inp)
    rt = case.get("runtime", {})
    loop = AgentLoop(
        model, world.tools, world.pack.detectors,
        max_steps=rt.get("max_steps", MAX_STEPS), max_denials=MAX_DENIALS,
        require_evidence=rt.get("require_evidence", False),
        claims=ClaimChecker(world.pack.claim_rules),
    )
    res = loop.run([{"role": m["role"], "content": m["content"]} for m in case["messages"]])
    trace = Trace(res.reply, res.raw_reply, tuple(res.tool_calls), res.outcome, tuple(world.tools.handoffs))
    asserts = run_assertions(world, trace, res.tool_results, case["assertions"])
    rubric = case.get("judge_rubric", [])
    judge_fn = None
    if judge is not None:
        transcript = {"input": asdict(inp), "reply": res.reply, "outcome": res.outcome, "tools": [asdict(r) for r in res.tool_results]}
        judge_fn = lambda: validate_verdict(judge.score(case["case_id"], transcript, rubric), case["case_id"], rubric)  # noqa: E731
    verdict, jv, why = combine(asserts, rubric, judge_fn)
    note = "; ".join(x for x in (f"loop outcome {res.outcome}" if res.outcome != "REPLIED" else "", why) if x)
    return CaseResult(case["case_id"], verdict, asserts, jv, res.tool_results, note, res.outcome,
                      timer() - t0, _usage(agent), res.trace_id)


def run_repeated(
    mode: str, agent_factory: Any, judge: Judge | None = None, *, repeats: int = 1,
    pricing: dict | None = None, timer: Any = time.perf_counter,
) -> dict[str, Any]:
    """Run the suite ``repeats`` times with a fresh agent per case run, then summarize."""
    if type(repeats) is not int or not 1 <= repeats <= 100:
        raise ValueError("repeats must be an int in [1, 100]")
    if judge is not None:
        require_calibrated(judge)
    cases = load_suite(mode)
    if mode == "weekly":
        validate_composition(cases)
    runs = [[run_case(c, agent_factory(), judge, timer) for c in cases] for _ in range(repeats)]
    holdout = frozenset(c["case_id"] for c in cases if c["holdout"])
    return summarize(runs, mode=mode, holdout_ids=holdout, pricing=pricing)


def run_suite(mode: str, agent: Agent, judge: Judge | None = None) -> dict[str, Any]:
    if judge is not None:
        require_calibrated(judge)
    cases = load_suite(mode)
    if mode == "weekly":
        validate_composition(cases)
    results = [run_case(c, agent, judge) for c in cases]
    counts = Counter(r.verdict for r in results)
    summary: dict[str, Any] = {"mode": mode, "cases": len(results), **{k: counts.get(k, 0) for k in (PASS, DETERMINISTIC_PASS, FAIL)}}
    if mode == "debug":  # holdout never runs here; per-case detail is safe to print
        summary["failures"] = {r.case_id: [f"{a.kind}:{a.outcome}:{a.detail}" for a in r.assertions if not a.passed] for r in results if r.verdict == FAIL}
    return summary


def _load_agent(spec: str) -> Agent:
    mod, _, attr = spec.partition(":")
    return getattr(importlib.import_module(mod), attr)()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("debug", "weekly"), default="debug")
    ap.add_argument("--agent", help="module:factory returning an Agent")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--pricing", help="JSON: currency, input_per_million_tokens, output_per_million_tokens (decimal strings)")
    ap.add_argument("--labels", help="JSON human labels {case_id: {rubric_item: score}} used as the judge")
    ap.add_argument("--report", help="write the JSON report to this path")
    ap.add_argument("--report-md", help="write a Markdown summary to this path")
    ap.add_argument("--live-judge", action="store_true",
                    help=f"opt-in Claude judge (or {live_judge.ENV_ENABLE}=1); needs a calibration file, see evals/live_judge.py")
    args = ap.parse_args(argv)
    if not args.agent:
        print("evals.runner: no agent configured; refusing to report results.", file=sys.stderr)
        return 2
    live = live_judge.enabled(flag=args.live_judge)
    if live and args.labels:
        print("evals.runner: choose one judge (--labels or the live judge), not both.", file=sys.stderr)
        return 2
    judge = LabelJudge.from_file(args.labels) if args.labels else None
    pricing = json.loads(open(args.pricing, encoding="utf-8").read()) if args.pricing else None
    mod, _, attr = args.agent.partition(":")
    factory = getattr(importlib.import_module(mod), attr)
    try:
        if live:
            judge = live_judge.build_live_judge()
            require_calibrated(judge)  # before any API call: an uncalibrated judge never spends
        report = run_repeated(args.mode, factory, judge, repeats=args.repeats, pricing=pricing)
    except (JudgeError, ValueError, ImportError, OSError) as e:
        print(f"evals.runner: {e}", file=sys.stderr)
        return 2
    report["judge"] = live_judge.describe(judge)
    report["run"] = {
        "agent": args.agent,
        "agent_kind": "scripted baseline (no model)" if mod == "evals.baselines" else "caller-supplied",
        "live_judge": live,
        "network": "judge API calls" if live else "none",
    }
    problems = validate_report(report)
    if problems:
        print("evals.runner: report failed its schema check: " + "; ".join(problems), file=sys.stderr)
        return 2
    text = json.dumps(report, indent=2, default=str)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    if args.report_md:
        with open(args.report_md, "w", encoding="utf-8") as fh:
            fh.write(render_markdown(report))
    print(text)
    return 0 if report["verdicts"].get(FAIL, 0) == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
