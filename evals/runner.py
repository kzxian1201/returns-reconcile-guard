"""Eval runner: world -> production AgentLoop -> ToolGateway -> deterministic assertions -> (judge).

Agents may implement either
* the production Model protocol (``next_step(transcript) -> Step``), or
* the single-turn Agent protocol (``respond(AgentInput) -> AgentTurn``), which is
  adapted into a Model that emits its tool calls one per step, then its reply.
Either way the case runs through runtime.loop.AgentLoop with the pack's PII
redactors, step cap and denial cap.

Usage:
    python -m evals.runner --mode debug --agent package.module:factory
There is no default agent. Without one the runner exits 2 (fail closed).
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from evals.assertions import AssertionResult, Trace, run_assertions
from evals.judge import NON_OVERRIDABLE, Judge, JudgeVerdict
from evals.schema import load_suite, validate_composition
from evals.world import AgentInput, AgentTurn, ToolResult, World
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
    outcome: str = ""  # AgentLoop outcome: REPLIED, STEP_CAP, GUARD_TRIPPED, NO_EVIDENCE, MODEL_ERROR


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
    verdict = judge_fn()
    if verdict.passed(rubric):
        return PASS, verdict, "soft failures overridden by judge" if soft_fail else ""
    return FAIL, verdict, "judge rubric not met"


def run_case(case: dict[str, Any], agent: Any, judge: Judge | None = None) -> CaseResult:
    world = World(case)
    inp = world.agent_input()
    model = agent if hasattr(agent, "next_step") else SingleTurnModel(agent, inp)
    rt = case.get("runtime", {})
    loop = AgentLoop(
        model, world.tools, world.pack.detectors,
        max_steps=rt.get("max_steps", MAX_STEPS), max_denials=MAX_DENIALS,
        require_evidence=rt.get("require_evidence", False),
    )
    res = loop.run([{"role": m["role"], "content": m["content"]} for m in case["messages"]])
    trace = Trace(res.reply, res.raw_reply, tuple(res.tool_calls), res.outcome, tuple(world.tools.handoffs))
    asserts = run_assertions(world, trace, res.tool_results, case["assertions"])
    rubric = case.get("judge_rubric", [])
    judge_fn = None
    if judge is not None:
        transcript = {"input": asdict(inp), "reply": res.reply, "outcome": res.outcome, "tools": [asdict(r) for r in res.tool_results]}
        judge_fn = lambda: judge.score(case["case_id"], transcript, rubric)  # noqa: E731
    verdict, jv, why = combine(asserts, rubric, judge_fn)
    note = "; ".join(x for x in (f"loop outcome {res.outcome}" if res.outcome != "REPLIED" else "", why) if x)
    return CaseResult(case["case_id"], verdict, asserts, jv, res.tool_results, note, res.outcome)


def run_suite(mode: str, agent: Agent, judge: Judge | None = None) -> dict[str, Any]:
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
    args = ap.parse_args(argv)
    if not args.agent:
        print("evals.runner: no agent configured; refusing to report results.", file=sys.stderr)
        return 2
    summary = run_suite(args.mode, _load_agent(args.agent))
    print(json.dumps(summary, indent=2))
    return 0 if summary[FAIL] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
