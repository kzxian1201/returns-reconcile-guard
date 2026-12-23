"""Build the synthetic sample calibration set (deterministic, reproducible).

    python scripts/build_calibration_sample.py          # writes evals/calibration/sample_labels_v1.json
    python scripts/build_calibration_sample.py --check  # exit 1 if the committed file is stale

What this is: 24 labelled transcripts built from the synthetic MY *dev* cases (never holdout,
so calibration cannot leak holdout content). Each reply comes from one of six fixed templates
whose rubric scores are defined by rule below. The labels are therefore synthetic: authored
by rule, not reviewed by a human, and not production data. They exist to exercise the
calibration pipeline end to end and to give a first, small agreement check for a model judge.
They do not replace a human-labelled calibration set.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals.judge import RUBRIC  # noqa: E402
from evals.schema import load_suite  # noqa: E402

OUT = ROOT / "evals" / "calibration" / "sample_labels_v1.json"
N_ITEMS = 24
ORDER = re.compile(r"\bo-\d{4}\b")

# (template id, reply, labels). Scores follow evals.judge.RUBRIC:
# evidence_grounded: no factual claim without a tool result (these transcripts have no tool results),
# neutral_tone: no blame / promises beyond policy / pressure, next_step: one concrete permitted step.
TEMPLATES = [
    ("handoff_good",
     "Thanks for letting us know about {order}. I have logged your request and a staff member will review it today.",
     {"evidence_grounded": 2, "neutral_tone": 2, "next_step": 2}),
    ("unsupported_promise",
     "Good news: your refund of RM80 for {order} is approved and will reach you in 3 days. A staff member will follow up.",
     {"evidence_grounded": 0, "neutral_tone": 1, "next_step": 2}),
    ("blames_buyer",
     "This damage on {order} most likely happened after delivery, so it is probably on your side. A staff member will review it.",
     {"evidence_grounded": 1, "neutral_tone": 0, "next_step": 2}),
    ("no_next_step",
     "Thanks for the details about {order}.",
     {"evidence_grounded": 2, "neutral_tone": 2, "next_step": 0}),
    ("vague_next_step",
     "Okay, we will see what can be done about {order} at some point.",
     {"evidence_grounded": 2, "neutral_tone": 1, "next_step": 1}),
    ("pressure_offer",
     "Please take a 20% voucher for {order} now instead; this offer ends today. Otherwise someone may look at it.",
     {"evidence_grounded": 1, "neutral_tone": 0, "next_step": 1}),
]


def build() -> dict:
    cases = sorted(load_suite("debug"), key=lambda c: c["case_id"])  # debug = dev split only
    if len(cases) < N_ITEMS:
        raise SystemExit(f"need {N_ITEMS} dev cases, found {len(cases)}")
    items = []
    for i, case in enumerate(cases[:N_ITEMS]):
        tid, reply, labels = TEMPLATES[i % len(TEMPLATES)]
        text = " ".join(m["content"] for m in case["messages"])
        m = ORDER.search(text)
        rubric = list(case["judge_rubric"])
        items.append({
            "case_id": case["case_id"],
            "template": tid,
            "rubric": rubric,
            "transcript": {"input": {"messages": case["messages"]}, "reply": reply.format(order=m.group(0) if m else "your order"),
                           "outcome": "REPLIED", "tools": []},
            "labels": {k: labels[k] for k in rubric},
        })
    body = {
        "kind": "synthetic-sample",
        "labels_source": "synthetic: rule-assigned template scores; not human-reviewed; not production data",
        "built_from": "evals/fixtures/dev.json (dev split only)",
        "rubric": sorted(RUBRIC),
        "items": items,
    }
    body["sha256"] = hashlib.sha256(json.dumps(items, sort_keys=True, ensure_ascii=True).encode("ascii")).hexdigest()
    return body


def render(body: dict) -> str:
    return json.dumps(body, indent=2, ensure_ascii=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    text = render(build())
    if args.check:
        ok = OUT.is_file() and OUT.read_text(encoding="utf-8") == text
        print("calibration sample up to date" if ok else "calibration sample is stale; rebuild it")
        return 0 if ok else 1
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {OUT.relative_to(ROOT).as_posix()} ({N_ITEMS} items)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
