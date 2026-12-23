"""Badcase -> versioned eval fixture.

    python scripts/badcase.py verify
    python scripts/badcase.py promote path/to/badcase.json [--split dev|holdout]

A badcase file has exactly: source (production|eval|manual), reported_by,
reported_on (ISO date), observed (free-form notes; never copied into fixtures),
case (an eval case without case_id/holdout/provenance; ids are assigned).
The case must be synthetic or redacted: the market pack's PII detectors run over
every string and any finding refuses the promotion.

Exit 0 = ok, 1 = refused or inconsistent.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.packs import load_pack  # noqa: E402
from evals.dataset import DatasetError, promote, verify_manifest  # noqa: E402
from evals.schema import FIXTURES  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("verify")
    pr = sub.add_parser("promote")
    pr.add_argument("path")
    pr.add_argument("--split", choices=("dev", "holdout"), default="dev")
    args = ap.parse_args(argv)
    if args.cmd == "verify":
        problems = verify_manifest(FIXTURES)
        print("\n".join(problems) if problems else "dataset manifest OK")
        return 1 if problems else 0
    bc = json.loads(Path(args.path).read_text(encoding="utf-8"))
    market = str(bc.get("case", {}).get("market", "")).lower()
    pack_dir = ROOT / "packs" / market
    if not market.isalpha() or not (pack_dir / "pack.json").is_file():
        print(f"refused: no pack for market {market!r}", file=sys.stderr)
        return 1
    try:
        case_id = promote(bc, load_pack(pack_dir).detectors, split=args.split, today=date.today(), fixtures=FIXTURES)
    except DatasetError as e:
        print(f"refused ({e.code}): {e}", file=sys.stderr)
        return 1
    print(f"promoted as {case_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
