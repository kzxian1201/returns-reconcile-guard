"""Repository checks for CI.

    python scripts/check_repo.py            # dev CI: contract, isolation, text hygiene
    python scripts/check_repo.py --release  # also fail on any pack release blocker

Exit 0 = all checks pass, 1 = at least one failed.
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.packs import contract_violations, release_blockers  # noqa: E402

MARKET_AGNOSTIC_DIRS = ("core", "guardrails", "runtime")
FORBIDDEN_BRANDS = (
    "shopee", "lazada", "tiktok", "tokopedia", "zalora", "amazon", "temu", "shein",
    "grab", "foodpanda", "doubao", "volcengine", "vikingdb",
)
FORBIDDEN_LOCALE = (
    "malaysia", "malaysian", "singapore", "indonesia", "thailand", "philippines", "vietnam",
    "mykad", "nric", "ringgit", "myr", "sgd", "sst", "lhdn", "bahasa", "melayu",
    "abaikan", "arahan", "saya", "tolong",
)
FORBIDDEN_PATTERNS = [re.compile(rf"\b{re.escape(w)}\b", re.I) for w in FORBIDDEN_BRANDS + FORBIDDEN_LOCALE]
FORBIDDEN_PATTERNS += [re.compile(r"\+6[05]\b")]  # country calling codes
PACK_IMPORT = re.compile(r"^\s*(from|import)\s+packs\b", re.M)
TEXT_SUFFIXES = {".py", ".md", ".json", ".toml", ".csv", ".html", ".txt", ".cfg", ".ini", ".yml", ".yaml"}
NON_LATIN_SCRIPTS = re.compile(r"[\u0590-\u08ff\u0b80-\u0bff\u0e00-\u0e7f\u3000-\u9fff\uac00-\ud7af\uf900-\ufaff]")
RAW_INVISIBLE = re.compile(r"[\u00ad\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", ".github"}


def _files(root: Path, dirs: tuple[str, ...] | None = None, suffixes: set[str] | None = None) -> list[Path]:
    bases = [root / d for d in dirs] if dirs else [root]
    out = []
    for base in bases:
        if not base.exists():
            continue
        for p in base.rglob("*"):
            if p.is_file() and not (set(p.relative_to(root).parts) & SKIP_DIRS) and (suffixes is None or p.suffix in suffixes):
                out.append(p)
    return sorted(out)


def check_pack_contract(root: Path, today: date) -> list[str]:
    packs = root / "packs"
    dirs = [d for d in sorted(packs.iterdir()) if d.is_dir() and d.name not in SKIP_DIRS] if packs.exists() else []
    if not dirs:
        return ["no packs found"]
    errs = []
    for d in dirs:
        if not (d / "pack.json").is_file():
            errs.append(f"packs/{d.name}: missing pack.json")
            continue
        errs += [f"packs/{d.name}: {v}" for v in contract_violations(d, today)]
    return errs


def check_market_agnostic(root: Path) -> list[str]:
    errs = []
    for p in _files(root, MARKET_AGNOSTIC_DIRS, {".py"}):
        text = p.read_text(encoding="utf-8")
        rel = p.relative_to(root).as_posix()
        if PACK_IMPORT.search(text):
            errs.append(f"{rel}: imports packs/ (core must stay market-agnostic)")
        for i, line in enumerate(text.splitlines(), 1):
            for rx in FORBIDDEN_PATTERNS:
                m = rx.search(line)
                if m:
                    errs.append(f"{rel}:{i}: forbidden brand/locale string {m.group(0)!r}")
    return errs


def check_text_hygiene(root: Path) -> list[str]:
    errs = []
    for p in _files(root, None, TEXT_SUFFIXES):
        rel = p.relative_to(root).as_posix()
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            errs.append(f"{rel}: not UTF-8")
            continue
        if p.suffix == ".py" and not text.isascii():
            errs.append(f"{rel}: Python sources must be ASCII (write special characters as escapes)")
        if NON_LATIN_SCRIPTS.search(text):
            errs.append(f"{rel}: contains non-English script characters")
        stripped = text[1:] if text.startswith("\ufeff") and p.suffix == ".csv" else text
        if RAW_INVISIBLE.search(stripped):
            errs.append(f"{rel}: contains raw invisible characters (use escapes)")
    for p in _files(root, None, None):
        if p.suffix.lower() in {".zip", ".odt", ".env"} or p.name.startswith(".env"):
            errs.append(f"{p.relative_to(root).as_posix()}: reference/secret-like file inside the repo")
    return errs


def check_release(root: Path, today: date) -> list[str]:
    errs = []
    for d in sorted((root / "packs").iterdir()):
        if (d / "pack.json").is_file():
            errs += [f"packs/{d.name}: {b}" for b in release_blockers(d, today)]
    return errs


def run(root: Path, today: date, release: bool) -> tuple[int, list[str]]:
    lines, failed = [], 0
    checks = [
        ("pack_contract", lambda: check_pack_contract(root, today)),
        ("market_agnostic_core", lambda: check_market_agnostic(root)),
        ("text_hygiene", lambda: check_text_hygiene(root)),
    ]
    if release:
        checks.append(("release_gate", lambda: check_release(root, today)))
    for name, fn in checks:
        errs = fn()
        failed += bool(errs)
        lines.append(f"[{'FAIL' if errs else 'PASS'}] {name}")
        lines += [f"    {e}" for e in errs]
    if not release:
        blockers = check_release(root, today)
        lines.append(f"[INFO] release_gate (not enforced without --release): {len(blockers)} blocker(s)")
        lines += [f"    {b}" for b in blockers]
    return (1 if failed else 0), lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--release", action="store_true", help="fail on unverified/expired fee packs and non-active packs")
    ap.add_argument("--today", help="override date (YYYY-MM-DD) for expiry checks")
    args = ap.parse_args(argv)
    today = date.fromisoformat(args.today) if args.today else date.today()
    code, lines = run(ROOT, today, args.release)
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main())
