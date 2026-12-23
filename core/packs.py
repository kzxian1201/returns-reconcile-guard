"""Phase 5 interface stub: pack contract.

Status: NOT IMPLEMENTED. Core never imports a specific pack; packs are loaded
by id from packs/<id>/pack.json.
"""

from __future__ import annotations

from dataclasses import dataclass

REQUIRED_KEYS = ("pack_id", "country", "currency", "status", "pii_detectors", "fee_config", "recon_schema")


@dataclass(frozen=True)
class PackManifest:
    pack_id: str
    country: str
    currency: str
    status: str  # "active"
    pii_detectors: str | None
    fee_config: str
    recon_schema: str


def load_manifest(pack_dir: str) -> PackManifest:
    raise NotImplementedError("Phase 5")


def assert_fee_config_usable(pack_dir: str, on_date: str) -> None:
    """Must raise if fee config is unverified or outside its validity window."""
    raise NotImplementedError("Phase 5")
