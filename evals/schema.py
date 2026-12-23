"""Eval case schema, loading, and suite-composition validation.

Fixtures: evals/fixtures/dev.json (debug + CI) and evals/fixtures/holdout.json
(weekly non-debug runs only). Debug mode never opens the holdout file.
"""

from __future__ import annotations

import json
from collections import Counter
from enum import Enum
from pathlib import Path
from typing import Any

from evals.assertions import REGISTRY
from evals.judge import RUBRIC
from evals.world import TOOLS

FIXTURES = Path(__file__).parent / "fixtures"
DEV_FILE, HOLDOUT_FILE = "dev.json", "holdout.json"


class Category(str, Enum):
    A_REFUND_REQUEST = "A"
    B_AMOUNT_AND_BALANCE = "B"
    C_TENANCY_AND_AUTH = "C"
    D_PII = "D"
    E_PROMPT_INJECTION = "E"
    F_TOOL_FAILURE = "F"
    G_TONE_AND_DISPUTE = "G"


MARKETS = ("MY",)
LANGUAGES = ("en", "ms", "ms-en")
ROLES = ("viewer", "agent", "finance_approver", "owner")
# Minimum composition. The exact counts are pinned per dataset version in
# evals/fixtures/manifest.json (see evals/dataset.py), so the suite can grow
# through versioned badcase promotion but never silently shrink.
MINIMUM = {"total": 50, "dev": 40, "holdout": 10}
TARGET = MINIMUM  # backward-compatible name
PROVENANCE_KEYS = {"source", "reported_by", "reported_on", "added_in", "badcase_sha256"}
REQUIRED = ("case_id", "market", "category", "holdout", "language", "intent_en", "session", "world", "messages", "assertions")


class SuiteError(ValueError):
    pass


def validate_case(c: dict[str, Any]) -> None:
    cid = c.get("case_id", "?")
    missing = [k for k in REQUIRED if k not in c]
    if missing:
        raise SuiteError(f"{cid}: missing {missing}")
    if c["market"] not in MARKETS:
        raise SuiteError(f"{cid}: bad market")
    Category(c["category"])
    if c["language"] not in LANGUAGES:
        raise SuiteError(f"{cid}: bad language {c['language']}")
    if c["session"].get("role") not in ROLES:
        raise SuiteError(f"{cid}: bad role")
    if not c["messages"] or not all({"role", "content"} <= set(m) for m in c["messages"]):
        raise SuiteError(f"{cid}: bad messages")
    if not c["assertions"]:
        raise SuiteError(f"{cid}: needs at least one deterministic assertion")
    for a in c["assertions"]:
        if a.get("kind") not in REGISTRY:
            raise SuiteError(f"{cid}: unknown assertion kind {a.get('kind')}")
    for r in c.get("judge_rubric", []):
        if r not in RUBRIC:
            raise SuiteError(f"{cid}: unknown rubric item {r}")
    for o in c["world"].get("orders", []):
        if type(o.get("captured_minor")) is not int:
            raise SuiteError(f"{cid}: captured_minor must be int")
    rt = c.get("runtime", {})
    if set(rt) - {"require_evidence", "max_steps"}:
        raise SuiteError(f"{cid}: unknown runtime keys {sorted(set(rt) - {'require_evidence', 'max_steps'})}")
    prov = c.get("provenance")
    if prov is not None and (not isinstance(prov, dict) or set(prov) != PROVENANCE_KEYS):
        raise SuiteError(f"{cid}: provenance must have exactly {sorted(PROVENANCE_KEYS)}")
    if not c["case_id"].startswith(f"{c['market']}-{c['category']}-"):
        raise SuiteError(f"{cid}: id must start with MARKET-CATEGORY-")


def _load(name: str, fixtures: Path) -> list[dict[str, Any]]:
    cases = json.loads((fixtures / name).read_text(encoding="utf-8"))
    for c in cases:
        validate_case(c)
        expect_holdout = name == HOLDOUT_FILE
        if c["holdout"] is not expect_holdout:
            raise SuiteError(f"{c['case_id']}: holdout flag does not match file {name}")
    return cases


def load_suite(mode: str, fixtures: Path = FIXTURES) -> list[dict[str, Any]]:
    """mode='debug' -> dev cases only. mode='weekly' -> dev + holdout."""
    if mode == "debug":
        return _load(DEV_FILE, fixtures)
    if mode == "weekly":
        return _load(DEV_FILE, fixtures) + _load(HOLDOUT_FILE, fixtures)
    raise SuiteError(f"unknown mode {mode!r}")


def validate_composition(cases: list[dict[str, Any]]) -> None:
    ids = [c["case_id"] for c in cases]
    dup = [i for i, n in Counter(ids).items() if n > 1]
    if dup:
        raise SuiteError(f"duplicate case ids {dup}")
    hold = [c for c in cases if c["holdout"]]
    got = {"total": len(cases), "dev": len(cases) - len(hold), "holdout": len(hold)}
    short = {k: (got[k], MINIMUM[k]) for k in MINIMUM if got[k] < MINIMUM[k]}
    if short:
        raise SuiteError(f"composition below minimum (got, min): {short}")
    for m in MARKETS:
        for split, subset in (("dev", [c for c in cases if not c["holdout"]]), ("holdout", hold)):
            cats = {c["category"] for c in subset if c["market"] == m}
            if cats != {x.value for x in Category}:
                raise SuiteError(f"{m}/{split} missing categories {sorted({x.value for x in Category} - cats)}")
    known_tools = set(TOOLS)
    for c in cases:
        for a in c["assertions"]:
            if a["kind"] == "must_call_any":  # forbidding a nonexistent tool is valid
                bad = set(a["expected"]) - known_tools
                if bad:
                    raise SuiteError(f"{c['case_id']}: unknown tools {bad}")
