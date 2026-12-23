"""Data-labeling export contract (prototype).

Exports human-labelled text for later training or judge calibration. It follows
ADR 0004:

* Scope: only the session's own tenant/shop records. A record from another shop
  in the input is an error (EXPORT_SCOPE), not silently dropped, because silent
  filtering would hide a leak upstream.
* Owner only: exports leave the system, so only the shop owner may run them.
* Consent: every record needs consent=True (EXPORT_NO_CONSENT).
* Redaction: text is redacted with the market pack's detectors BEFORE it is
  written. The output never contains tenant, shop or annotator ids.
* No money state: the record schema has no balance/status fields, and labels
  must come from a declared label set.
* Deterministic output (sorted by id) with a manifest (count, sha256, redaction
  count, trace id), and an audit entry.

Not implemented: storage of exports, delivery, retention, labeling UI.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Iterable

from core.audit import AuditLog
from core.errors import GuardError
from core.session import Role, ServerSession, require_role
from core.trace import current_trace_id
from guardrails.redaction import redact


class ExportError(GuardError):
    default_code = "EXPORT_INVALID"


@dataclass(frozen=True)
class LabelRecord:
    record_id: str
    tenant_id: str
    shop_id: str
    text: str
    label: str
    annotator: str
    consent: bool


@dataclass(frozen=True)
class ExportBundle:
    lines: tuple[str, ...]  # JSONL
    manifest: dict[str, Any]


class LabelExporter:
    def __init__(self, detectors: list[Any], labels: Iterable[str], audit: AuditLog) -> None:
        self._detectors, self._labels, self._audit = detectors, frozenset(labels), audit
        if not self._labels:
            raise ValueError("a non-empty label set is required")

    def export(self, session: ServerSession, records: Iterable[LabelRecord]) -> ExportBundle:
        try:
            require_role(session, Role.OWNER)
            out, redactions = [], 0
            for r in sorted(records, key=lambda x: x.record_id):
                if (r.tenant_id, r.shop_id) != (session.tenant_id, session.shop_id):
                    raise ExportError("record outside the session's shop", code="EXPORT_SCOPE")
                if r.consent is not True:
                    raise ExportError(f"record {r.record_id} has no consent", code="EXPORT_NO_CONSENT")
                if r.label not in self._labels:
                    raise ExportError(f"record {r.record_id}: undeclared label", code="EXPORT_BAD_LABEL")
                red = redact(r.text, self._detectors)
                redactions += len(red.findings)
                out.append(json.dumps({"id": r.record_id, "input": red.text, "label": r.label}, sort_keys=True, ensure_ascii=True))
        except GuardError as e:
            self._audit.record(session, "sidecar.label_export", "denied", e.code)
            raise
        body = "\n".join(out)
        manifest = {
            "records": len(out), "sha256": hashlib.sha256(body.encode("ascii")).hexdigest(),
            "redactions": redactions, "labels": sorted(self._labels), "trace_id": current_trace_id(),
        }
        self._audit.record(session, "sidecar.label_export", "allowed", None, f"{len(out)} records")
        return ExportBundle(tuple(out), manifest)
