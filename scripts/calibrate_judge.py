"""Calibrate the opt-in live judge against a labelled set and write its calibration file.

    python scripts/calibrate_judge.py --live-judge \
        [--labels evals/calibration/sample_labels_v1.json] [--out artifacts/calibration/<model>.json]

This makes one Messages API call per labelled item (24 for the sample set), so it needs
credentials and spends tokens; it never runs unless --live-judge is passed. The model id
comes from RETURNS_GUARD_JUDGE_MODEL (default claude-opus-5-5). Output goes to artifacts/
(git-ignored). Point RETURNS_GUARD_JUDGE_CALIBRATION at it to unlock the live judge.

Exit 0 = calibration passed, 1 = ran but failed the gate, 2 = refused / not run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals import live_judge  # noqa: E402
from evals.judge import JudgeError, calibrate  # noqa: E402

DEFAULT_LABELS = ROOT / "evals" / "calibration" / "sample_labels_v1.json"


def main(argv: list[str] | None = None, client: object = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live-judge", action="store_true", help="required: this makes billed API calls")
    ap.add_argument("--labels", default=str(DEFAULT_LABELS))
    ap.add_argument("--out")
    args = ap.parse_args(argv)
    if not args.live_judge:
        print("calibrate_judge: pass --live-judge to make real API calls; nothing was run.", file=sys.stderr)
        return 2
    try:
        labeled, provenance = live_judge.load_labeled(args.labels)
    except (OSError, JudgeError, KeyError) as e:
        print(f"calibrate_judge: {e}", file=sys.stderr)
        return 2
    env = {k: v for k, v in os.environ.items() if k != live_judge.ENV_CALIBRATION}
    judge = live_judge.build_live_judge(env, client=client)
    model_id = judge.judge_id.removeprefix("model:")
    cal = calibrate(judge, labeled)
    record = live_judge.calibration_record(cal, model_id, {**provenance, "labels_file": Path(args.labels).name,
                                                            "usage": judge.usage()})
    out = Path(args.out) if args.out else ROOT / "artifacts" / "calibration" / f"{model_id}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: record[k] for k in ("model_id", "n_cases", "overall", "per_item", "passed", "labels_source")}, indent=2))
    print(f"wrote {out}")
    return 0 if cal.passed else 1


if __name__ == "__main__":
    sys.exit(main())
