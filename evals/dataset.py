"""Versioned eval dataset: manifest verification and badcase promotion.

Flow:  badcase JSON  --promote-->  fixture case (dev or holdout)  +  manifest bump

* A badcase is a reported failure rewritten as a synthetic case. Its free-text
  "observed" section (which may quote production text) is NEVER copied into the
  fixtures; only its sha256 is kept in the case's provenance.
* Every string of the case is run through the pack's PII detectors; any finding
  refuses the promotion (BADCASE_PII). Fixtures must be synthetic or redacted.
* Duplicates (same messages + world + session as an existing case) are refused.
* Case ids are assigned (MARKET-CATEGORY-NN); callers cannot choose them.
* The manifest pins, per file, the case count and a sha256 over canonical JSON
  (line-ending independent), plus a changelog. verify_manifest() is run by
  scripts/check_repo.py, so editing fixtures without a version bump fails CI.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any, Iterable

from evals.schema import DEV_FILE, FIXTURES, HOLDOUT_FILE, MARKETS, SuiteError, _load, validate_case, validate_composition

MANIFEST = "manifest.json"
DATASET_ID = "returns-guard-evals"
SOURCES = ("production", "eval", "manual")
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
BADCASE_KEYS = {"source", "reported_by", "reported_on", "observed", "case"}
ASSIGNED_KEYS = {"case_id", "holdout", "provenance"}


class DatasetError(ValueError):
    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


def canonical_hash(obj: Any) -> str:
    body = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(body.encode("ascii")).hexdigest()


def _read(fixtures: Path, name: str) -> list[dict[str, Any]]:
    return json.loads((fixtures / name).read_text(encoding="utf-8"))


def _write_json(path: Path, obj: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def _file_entry(cases: list[dict[str, Any]]) -> dict[str, Any]:
    return {"cases": len(cases), "sha256": canonical_hash(cases)}


def build_manifest(fixtures: Path, version: str, changelog: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "dataset": DATASET_ID,
        "version": version,
        "files": {n: _file_entry(_read(fixtures, n)) for n in (DEV_FILE, HOLDOUT_FILE)},
        "changelog": changelog,
    }


def _semver(v: Any) -> tuple[int, int, int]:
    m = _SEMVER.match(v) if isinstance(v, str) else None
    if not m:
        raise ValueError(f"bad version {v!r}")
    return int(m[1]), int(m[2]), int(m[3])


def verify_manifest(fixtures: Path = FIXTURES) -> list[str]:
    """Problems with the dataset manifest; empty list = consistent."""
    try:
        man = json.loads((fixtures / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"{MANIFEST}: unreadable ({e})"]
    errs: list[str] = []
    if man.get("dataset") != DATASET_ID:
        errs.append(f"{MANIFEST}: dataset must be {DATASET_ID!r}")
    try:
        version = _semver(man.get("version"))
        log_versions = [_semver(e.get("version")) for e in man.get("changelog", [])]
    except ValueError as e:
        return errs + [f"{MANIFEST}: {e}"]
    if not log_versions or log_versions[-1] != version:
        errs.append(f"{MANIFEST}: last changelog entry must be the current version")
    if any(b <= a for a, b in zip(log_versions, log_versions[1:])):
        errs.append(f"{MANIFEST}: changelog versions must strictly increase")
    all_cases: list[dict[str, Any]] = []
    for name in (DEV_FILE, HOLDOUT_FILE):
        try:
            cases = _load(name, fixtures)  # schema + holdout-flag validation
        except (OSError, ValueError, SuiteError) as e:
            errs.append(f"{name}: {e}")
            continue
        want = man.get("files", {}).get(name)
        got = _file_entry(cases)
        if want != got:
            errs.append(f"{name}: content does not match manifest (got {got['cases']} cases, sha {got['sha256'][:12]}); bump the dataset version via scripts/badcase.py")
        all_cases += cases
    if all_cases:
        try:
            validate_composition(all_cases)
        except SuiteError as e:
            errs.append(f"composition: {e}")
        known = {e["version"] for e in man.get("changelog", [])}
        added = {cid for e in man.get("changelog", []) for cid in e.get("added", [])}
        ids = {c["case_id"] for c in all_cases}
        for c in all_cases:
            prov = c.get("provenance")
            if prov is not None and prov["added_in"] not in known:
                errs.append(f"{c['case_id']}: provenance.added_in {prov['added_in']} not in changelog")
            if prov is not None and c["case_id"] not in added:
                errs.append(f"{c['case_id']}: has provenance but is not listed in any changelog entry")
        for cid in sorted(added - ids):
            errs.append(f"changelog lists {cid}, which is not in the fixtures")
    return errs


# ---- badcase promotion -----------------------------------------------------------


def _strings(obj: Any) -> Iterable[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)


def _fingerprint(case: dict[str, Any]) -> str:
    return canonical_hash({k: case.get(k) for k in ("market", "session", "world", "messages")})


def validate_badcase(bc: Any, detectors: list[Any], today: date) -> None:
    from guardrails.redaction import redact

    if not isinstance(bc, dict) or set(bc) != BADCASE_KEYS:
        raise DatasetError(f"badcase must have exactly {sorted(BADCASE_KEYS)}", "BADCASE_INVALID")
    if bc["source"] not in SOURCES:
        raise DatasetError(f"source must be one of {SOURCES}", "BADCASE_INVALID")
    if not isinstance(bc["reported_by"], str) or not bc["reported_by"].strip():
        raise DatasetError("reported_by is required", "BADCASE_INVALID")
    try:
        if date.fromisoformat(bc["reported_on"]) > today:
            raise DatasetError("reported_on is in the future", "BADCASE_INVALID")
    except (TypeError, ValueError):
        raise DatasetError("reported_on must be an ISO date", "BADCASE_INVALID") from None
    case = bc["case"]
    if not isinstance(case, dict) or set(case) & ASSIGNED_KEYS:
        raise DatasetError(f"case must be an object without {sorted(ASSIGNED_KEYS)} (they are assigned)", "BADCASE_INVALID")
    if case.get("market") not in MARKETS:
        raise DatasetError(f"market must be one of {MARKETS}", "BADCASE_INVALID")
    for text in _strings(case):
        found = redact(text, detectors).findings
        if found:
            raise DatasetError(f"case contains PII ({sorted({f.kind for f in found})}); rewrite it synthetically first", "BADCASE_PII")


def _bump(version: str) -> str:
    major, minor, patch = _semver(version)
    return f"{major}.{minor + 1}.0"


def promote(bc: dict[str, Any], detectors: list[Any], *, split: str = "dev", today: date, fixtures: Path = FIXTURES) -> str:
    """Add a validated badcase as a new fixture case and bump the manifest. Returns the case id."""
    if split not in ("dev", "holdout"):
        raise DatasetError("split must be dev or holdout", "BADCASE_INVALID")
    problems = verify_manifest(fixtures)
    if problems:
        raise DatasetError(f"dataset is inconsistent before promotion: {problems[0]}", "DATASET_INCONSISTENT")
    validate_badcase(bc, detectors, today)
    man = json.loads((fixtures / MANIFEST).read_text(encoding="utf-8"))
    dev, hold = _read(fixtures, DEV_FILE), _read(fixtures, HOLDOUT_FILE)
    case = dict(bc["case"])
    if _fingerprint(case) in {_fingerprint(c) for c in dev + hold}:
        raise DatasetError("an identical case already exists", "BADCASE_DUPLICATE")
    prefix = f"{case['market']}-{case.get('category')}-"
    nums = [int(c["case_id"][len(prefix):]) for c in dev + hold if c["case_id"].startswith(prefix) and c["case_id"][len(prefix):].isdigit()]
    case_id = f"{prefix}{(max(nums) + 1 if nums else 1):02d}"
    version = _bump(man["version"])
    case.update(
        case_id=case_id,
        holdout=split == "holdout",
        provenance={
            "source": bc["source"], "reported_by": bc["reported_by"], "reported_on": bc["reported_on"],
            "added_in": version, "badcase_sha256": canonical_hash(bc),
        },
    )
    try:
        validate_case(case)
    except SuiteError as e:
        raise DatasetError(str(e), "BADCASE_INVALID") from None
    (hold if split == "holdout" else dev).append(case)
    man["version"] = version
    man["changelog"].append({"version": version, "date": today.isoformat(), "change": f"promote badcase to {split}", "added": [case_id]})
    man["files"] = {DEV_FILE: _file_entry(dev), HOLDOUT_FILE: _file_entry(hold)}
    _write_json(fixtures / (HOLDOUT_FILE if split == "holdout" else DEV_FILE), hold if split == "holdout" else dev)
    _write_json(fixtures / MANIFEST, man)
    problems = verify_manifest(fixtures)
    if problems:  # should be impossible; surface loudly rather than leave a half-update unnoticed
        raise DatasetError(f"post-promotion verification failed: {problems}", "DATASET_INCONSISTENT")
    return case_id
