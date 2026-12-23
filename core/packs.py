"""Market pack contract: loading, contract validation, and release blockers.

Core never imports a specific pack. Packs are located by directory and their
code is referenced by "module:attribute" strings in pack.json.

Statuses
--------
development  Pack may be loaded for tests/evals. Release check reports blockers.
active       Pack claims to be release-ready; release blockers become contract errors.
"""

from __future__ import annotations

import importlib
import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from core.errors import GuardError
from core.money import Money, register_currency
from core.reconciliation import RuleBook, TableSchema, load_rulebook, load_schemas

REQUIRED_KEYS = (
    "pack_id", "country", "currency", "currency_exponent", "status",
    "pii_detectors", "injection_rules", "claim_rules", "fee_config", "recon_schema", "policy",
)
STATUSES = ("development", "active")
_REF_RE = re.compile(r"^[a-z_][\w.]*:[A-Za-z_]\w*$")


class PackError(GuardError):
    default_code = "PACK_CONTRACT_VIOLATION"


@dataclass(frozen=True)
class PackManifest:
    pack_dir: Path
    pack_id: str
    country: str
    currency: str
    currency_exponent: int
    status: str
    pii_detectors: str
    injection_rules: str
    claim_rules: str
    fee_config: str
    recon_schema: str
    policy: str


@dataclass(frozen=True)
class LoadedPack:
    manifest: PackManifest
    detectors: list[Any]
    injection_rules: dict[str, Any]
    claim_rules: dict[str, list[Any]]
    schemas: tuple[TableSchema, TableSchema]
    rulebook: RuleBook | None  # None while unverified
    override_ceiling: Money | None


def _resolve(ref: str) -> Any:
    if not _REF_RE.match(ref):
        raise PackError(f"bad code reference {ref!r}")
    mod, attr = ref.split(":")
    try:
        return getattr(importlib.import_module(mod), attr)
    except (ImportError, AttributeError) as e:
        raise PackError(f"cannot resolve {ref!r}: {e}") from None


def load_manifest(pack_dir: str | Path) -> PackManifest:
    d = Path(pack_dir)
    try:
        raw = json.loads((d / "pack.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise PackError(f"{d.name}: unreadable pack.json: {e}") from None
    missing = [k for k in REQUIRED_KEYS if k not in raw]
    if missing:
        raise PackError(f"{d.name}: missing keys {missing}")
    unknown = sorted(set(raw) - set(REQUIRED_KEYS) - {"_comment"})
    if unknown:
        raise PackError(f"{d.name}: undeclared keys {unknown}")
    if raw["pack_id"] != d.name:
        raise PackError(f"{d.name}: pack_id {raw['pack_id']!r} must equal directory name")
    if raw["status"] not in STATUSES:
        raise PackError(f"{d.name}: status must be one of {STATUSES}")
    if not re.fullmatch(r"[A-Z]{2}", str(raw["country"])) or not re.fullmatch(r"[A-Z]{3}", str(raw["currency"])):
        raise PackError(f"{d.name}: country must be ISO 3166 alpha-2 and currency ISO 4217")
    if type(raw["currency_exponent"]) is not int:
        raise PackError(f"{d.name}: currency_exponent must be int")
    for k in ("fee_config", "recon_schema", "policy"):
        if not (d / raw[k]).is_file():
            raise PackError(f"{d.name}: {k} file {raw[k]!r} not found")
    return PackManifest(d, **{k: raw[k] for k in REQUIRED_KEYS})


def load_pack(pack_dir: str | Path) -> LoadedPack:
    m = load_manifest(pack_dir)
    register_currency(m.currency, m.currency_exponent)
    dets = _resolve(m.pii_detectors)()
    if not isinstance(dets, list) or not dets or not all(hasattr(x, "kind") and callable(getattr(x, "find", None)) for x in dets):
        raise PackError(f"{m.pack_id}: pii_detectors must return a non-empty list of detectors")
    rules = _resolve(m.injection_rules)
    if not isinstance(rules, dict) or not all(isinstance(v, re.Pattern) for v in rules.values()):
        raise PackError(f"{m.pack_id}: injection_rules must be a dict of compiled patterns")
    claims = _resolve(m.claim_rules)
    if not isinstance(claims, dict) or not all(
        isinstance(k, str) and isinstance(v, list) and all(isinstance(x, re.Pattern) for x in v) for k, v in claims.items()
    ):
        raise PackError(f"{m.pack_id}: claim_rules must be a dict of lists of compiled patterns")
    schemas = load_schemas(m.pack_dir / m.recon_schema)
    # Structural validation of the rule book happens even when unverified.
    structural = load_rulebook(m.pack_dir / m.fee_config, allow_unverified=True)
    if structural.currency != m.currency:
        raise PackError(f"{m.pack_id}: rule book currency {structural.currency} != pack currency {m.currency}")
    if structural.synthetic:
        raise PackError(f"{m.pack_id}: pack rule book must not be synthetic")
    rulebook = structural if structural.verified else None
    policy = json.loads((m.pack_dir / m.policy).read_text(encoding="utf-8"))
    ceiling_minor = policy.get("owner_override", {}).get("ceiling_minor")
    if ceiling_minor is not None and (type(ceiling_minor) is not int or ceiling_minor <= 0):
        raise PackError(f"{m.pack_id}: owner_override.ceiling_minor must be a positive int")
    ceiling = Money(ceiling_minor, m.currency) if ceiling_minor is not None else None
    return LoadedPack(m, dets, rules, claims, schemas, rulebook, ceiling)


def _date(v: object) -> date | None:
    if v is None:
        return None
    if not isinstance(v, str):
        raise ValueError(f"not an ISO date: {v!r}")
    return date.fromisoformat(v)


def rulebook_metadata(raw: dict, today: date) -> tuple[list[str], list[str]]:
    """Check source/version metadata of a fee/tax rule book.

    Returns (malformed, missing). Malformed problems (bad types, impossible dates)
    are contract violations in any status. Missing metadata only blocks release,
    so an honest unverified development pack still loads.

    A releasable rule book needs, at book level: verified_source, verified_by,
    verified_on <= today < valid_until. Each version needs a source citation
    (source) and when it was retrieved (source_retrieved_on <= today), and must lie
    inside the book's verified window.
    """
    malformed: list[str] = []
    missing: list[str] = []
    for key in ("verified_source", "verified_by"):
        val = raw.get(key)
        if val is not None and (not isinstance(val, str) or not val.strip()):
            malformed.append(f"{key} must be a non-empty string")
        elif val is None:
            missing.append(f"fee/tax rule book has no {key}")
    try:
        von, vu = _date(raw.get("verified_on")), _date(raw.get("valid_until"))
    except ValueError as e:
        return malformed + [f"rule book date: {e}"], missing
    if von is None:
        missing.append("fee/tax rule book has no verified_on")
    elif von > today:
        malformed.append(f"verified_on {von} is in the future")
    if vu is None or vu <= today:
        missing.append(f"fee/tax rule book expired or has no valid_until ({raw.get('valid_until')})")
    if von is not None and vu is not None and vu <= von:
        malformed.append("valid_until must be after verified_on")
    for v in raw.get("versions", []) or []:
        vid = v.get("version", "?") if isinstance(v, dict) else "?"
        if not isinstance(v, dict):
            malformed.append("rule version must be an object")
            continue
        src = v.get("source")
        if src is None:
            missing.append(f"rule version {vid} has no source")
        elif not isinstance(src, str) or not src.strip():
            malformed.append(f"rule version {vid}: source must be a non-empty string")
        try:
            got = _date(v.get("source_retrieved_on"))
        except ValueError as e:
            malformed.append(f"rule version {vid}: source_retrieved_on {e}")
            continue
        if got is None:
            missing.append(f"rule version {vid} has no source_retrieved_on")
        elif got > today:
            malformed.append(f"rule version {vid}: source_retrieved_on {got} is in the future")
        elif von is not None and got > von:
            malformed.append(f"rule version {vid}: source retrieved after the book was verified")
    return malformed, missing


def release_blockers(pack_dir: str | Path, today: date) -> list[str]:
    """Reasons this pack must not ship. Empty list = releasable."""
    m = load_manifest(pack_dir)
    raw = json.loads((m.pack_dir / m.fee_config).read_text(encoding="utf-8"))
    out = []
    if m.status != "active":
        out.append(f"status is {m.status!r}, not 'active'")
    if raw.get("verified") is not True:
        out.append("fee/tax rule book is not verified")
    if raw.get("synthetic") is True:
        out.append("fee/tax rule book is synthetic")
    if not raw.get("versions"):
        out.append("fee/tax rule book has no rule versions")
    malformed, missing = rulebook_metadata(raw, today)
    return out + missing + [f"malformed metadata: {x}" for x in malformed]


def contract_violations(pack_dir: str | Path, today: date) -> list[str]:
    try:
        lp = load_pack(pack_dir)
    except GuardError as e:
        return [f"{e.code}: {e}"]
    raw = json.loads((lp.manifest.pack_dir / lp.manifest.fee_config).read_text(encoding="utf-8"))
    malformed, _ = rulebook_metadata(raw, today)
    out = [f"rule book metadata: {x}" for x in malformed]
    if lp.manifest.status == "active":
        out += [f"active pack not releasable: {b}" for b in release_blockers(pack_dir, today)]
    return out
