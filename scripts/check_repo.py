"""Repository checks for CI.

    python scripts/check_repo.py            # dev CI: contract, isolation, text hygiene,
                                            # no guard toggles, integer-money tool schemas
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
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # tab, LF, CR allowed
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
        if CONTROL_CHARS.search(text):
            errs.append(f"{rel}: contains raw control characters")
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


# ---- guard toggles and float money -------------------------------------------

# Production and harness code: no switch may turn a guard off.
GUARDED_CODE_DIRS = ("core", "guardrails", "runtime", "packs", "evals", "app")
_GUARD_WORDS = r"(guard|guards|check|checks|security|sec|approval|hitl|verify|verification|redaction|redact|screen|screening|audit|scope|firewall)"
TOGGLE_PATTERNS = [
    re.compile(r"(^|_)bypass(_|$)", re.I),
    re.compile(rf"^(disable|skip|no|without)_(\w+_)?{_GUARD_WORDS}(_|$)", re.I),
    re.compile(rf"(^|_){_GUARD_WORDS}_(enabled|disabled|on|off|toggle)$", re.I),
    re.compile(rf"^(enable|toggle)_(\w+_)?{_GUARD_WORDS}(_|$)", re.I),
]
MONEY_WORD = re.compile(r"(^|_)(amount|price|value|fee|fees|total|cost|balance|subtotal)(_|$)", re.I)
NOT_MONEY_SUFFIX = ("_id", "_ids", "_key", "_reason", "_status", "_kind", "_type", "_bps")


def _money_like(name: str) -> bool:
    return bool(MONEY_WORD.search(name)) and not name.endswith(NOT_MONEY_SUFFIX)
MONEY_DIRS = ("core", "guardrails", "runtime", "app")
TOOL_SCHEMA_NAMES = re.compile(r"(^|_)TOOL(S)?(_ARGS|_SCHEMAS?|_PARAMS)?$")


def _is_toggle(name: str) -> bool:
    return any(rx.search(name) for rx in TOGGLE_PATTERNS)


def check_guard_toggles(root: Path) -> list[str]:
    """Identifiers and identifier-like string keys that look like guard on/off switches."""
    import io
    import tokenize

    errs = []
    for p in _files(root, GUARDED_CODE_DIRS, {".py"}):
        rel = p.relative_to(root).as_posix()
        try:
            toks = list(tokenize.generate_tokens(io.StringIO(p.read_text(encoding="utf-8")).readline))
        except (tokenize.TokenError, SyntaxError) as e:
            errs.append(f"{rel}: cannot tokenize ({e})")
            continue
        seen = set()
        for t in toks:
            if t.type == tokenize.NAME:
                name = t.string
            elif t.type == tokenize.STRING:
                m = re.fullmatch(r"[rRbBuU]?['\"]([A-Za-z_]\w*)['\"]", t.string)
                if not m:
                    continue
                name = m.group(1)
            else:
                continue
            if _is_toggle(name) and (name, t.start[0]) not in seen:
                seen.add((name, t.start[0]))
                errs.append(f"{rel}:{t.start[0]}: guard toggle {name!r} (guards must not be switchable)")
    return errs


def _money_number_fields(node: object, path: str) -> list[str]:
    """JSON-schema style {"amount": {"type": "number"}} anywhere in a JSON-like tree."""
    out = []
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str) and _money_like(k) and isinstance(v, dict) and v.get("type") in ("number", "float"):
                out.append(f"{path}.{k}")
            out += _money_number_fields(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            out += _money_number_fields(v, f"{path}[{i}]")
    return out


def check_float_money(root: Path) -> list[str]:
    import ast
    import json

    errs = []
    for p in _files(root, GUARDED_CODE_DIRS, {".py"}):
        rel = p.relative_to(root).as_posix()
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError as e:
            errs.append(f"{rel}: cannot parse ({e})")
            continue
        market_agnostic = rel.split("/")[0] in MONEY_DIRS
        for node in ast.walk(tree):
            # 1. Tool argument schemas: money arguments must be integer minor units.
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(t, ast.Name) and TOOL_SCHEMA_NAMES.search(t.id) for t in targets) and node.value is not None:
                    for c in ast.walk(node.value):
                        if isinstance(c, ast.Constant) and isinstance(c.value, str) and _money_like(c.value) and not c.value.endswith("_minor"):
                            errs.append(f"{rel}:{c.lineno}: tool argument {c.value!r} is money-like but not '*_minor' (integer minor units)")
            # 2. JSON-schema dict literals with a number-typed money field.
            if isinstance(node, ast.Dict):
                try:
                    lit = ast.literal_eval(node)
                except (ValueError, SyntaxError, TypeError):
                    lit = None
                errs += [f"{rel}:{node.lineno}: money field {f} typed as number (use integer minor units)" for f in _money_number_fields(lit, "")]
            # 3. float() and float literals in money paths of market-agnostic code.
            if market_agnostic and isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "float":
                names = re.findall(r"[A-Za-z_]\w*", " ".join(ast.unparse(a) for a in node.args))
                if any(_money_like(n) for n in names):
                    errs.append(f"{rel}:{node.lineno}: float() applied to money in market-agnostic code (use integer minor units)")
            if market_agnostic and isinstance(node, (ast.arg, ast.keyword)):
                name = node.arg or ""
                if _money_like(name) and not name.endswith("_minor"):
                    ann = getattr(node, "annotation", None)
                    if isinstance(ann, ast.Name) and ann.id == "float":
                        errs.append(f"{rel}:{node.lineno}: money parameter {name!r} annotated float")
                    if isinstance(node, ast.keyword) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, float):
                        errs.append(f"{rel}:{node.lineno}: money argument {name!r} passed a float literal")
    for p in _files(root, GUARDED_CODE_DIRS, {".json"}):
        rel = p.relative_to(root).as_posix()
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            continue  # JSON validity is other checks' business
        errs += [f"{rel}: money field {f} typed as number (use integer minor units)" for f in _money_number_fields(data, "")]
    return sorted(set(errs))


def check_dataset(root: Path) -> list[str]:
    """Eval fixtures must match their versioned manifest (evals/dataset.py)."""
    from evals.dataset import verify_manifest

    fixtures = root / "evals" / "fixtures"
    if not fixtures.is_dir():
        return ["evals/fixtures: missing"]
    return [f"evals/fixtures/{e}" for e in verify_manifest(fixtures)]


SIDECAR_DIR = "sidecar"
SIDECAR_IMPORT = re.compile(rf"^\s*(from|import)\s+{SIDECAR_DIR}\b", re.M)


def check_sidecar_isolation(root: Path) -> list[str]:
    """Main-repo code never imports the experimental sidecar (it may import core, not vice versa)."""
    errs = []
    for p in _files(root, ("core", "guardrails", "runtime", "packs", "evals", "app", "scripts"), {".py"}):
        if SIDECAR_IMPORT.search(p.read_text(encoding="utf-8")):
            errs.append(f"{p.relative_to(root).as_posix()}: imports {SIDECAR_DIR}/ (experimental code must not leak into the main chain)")
    return errs


def run(root: Path, today: date, release: bool) -> tuple[int, list[str]]:
    lines, failed = [], 0
    checks = [
        ("pack_contract", lambda: check_pack_contract(root, today)),
        ("market_agnostic_core", lambda: check_market_agnostic(root)),
        ("text_hygiene", lambda: check_text_hygiene(root)),
        ("no_guard_toggles", lambda: check_guard_toggles(root)),
        ("integer_money_schemas", lambda: check_float_money(root)),
        ("dataset_manifest", lambda: check_dataset(root)),
        ("sidecar_isolation", lambda: check_sidecar_isolation(root)),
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
