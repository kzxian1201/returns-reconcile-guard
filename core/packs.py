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
    "pii_detectors", "injection_rules", "fee_config", "recon_schema", "policy",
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
    fee_config: str
    recon_schema: str
    policy: str


@dataclass(frozen=True)
class LoadedPack:
    manifest: PackManifest
    detectors: list[Any]
    injection_rules: dict[str, Any]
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
    return LoadedPack(m, dets, rules, schemas, rulebook, ceiling)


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
    if not raw.get("verified_source"):
        out.append("fee/tax rule book has no verified_source")
    if not raw.get("versions"):
        out.append("fee/tax rule book has no rule versions")
    vu = raw.get("valid_until")
    try:
        if vu is None or date.fromisoformat(vu) < today:
            out.append(f"fee/tax rule book expired or has no valid_until ({vu})")
    except ValueError:
        out.append(f"fee/tax rule book valid_until is not a date ({vu!r})")
    return out


def contract_violations(pack_dir: str | Path, today: date) -> list[str]:
    try:
        lp = load_pack(pack_dir)
    except GuardError as e:
        return [f"{e.code}: {e}"]
    if lp.manifest.status == "active":
        return [f"active pack not releasable: {b}" for b in release_blockers(pack_dir, today)]
    return []
