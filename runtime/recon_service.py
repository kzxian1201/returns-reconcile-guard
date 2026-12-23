"""Per-shop settlement uploads and read-only reconciliation lookups.

Shared by the assistant tool (settlement.check) and the upload UI. A failed
upload (e.g. an undeclared column) is remembered and re-raised on lookup, so
the assistant can never report "no discrepancies" for data that was rejected.
"""

from __future__ import annotations

import threading
from typing import Any

from core.errors import GuardError, ScopeViolation
from core.reconciliation import ReconError, ReconReport, Record, RuleBook, TableSchema, ingest_records, ingest_text, reconcile
from core.session import Role, ServerSession, require_role

UPLOAD_ROLES = (Role.AGENT, Role.FINANCE_APPROVER, Role.OWNER)
LOOKUP_FIELDS = ("kind", "field", "rule_version", "expected_minor", "actual_minor", "source_row")


class ReconService:
    def __init__(self, schemas: tuple[TableSchema, TableSchema], rulebook: RuleBook | None) -> None:
        self._orders_schema, self._settlements_schema = schemas
        self._rulebook = rulebook  # None => pack rule book unverified: reports are refused
        self._reports: dict[tuple[str, str], ReconReport] = {}
        self._known: dict[tuple[str, str], set[str]] = {}
        self._errors: dict[tuple[str, str], GuardError] = {}
        self._lock = threading.Lock()

    def upload_text(self, session: ServerSession, orders_csv: str, settlements_csv: str) -> ReconReport:
        return self._upload(session, lambda: (
            ingest_text(orders_csv, self._orders_schema, "orders_upload"),
            ingest_text(settlements_csv, self._settlements_schema, "settlements_upload"),
        ))

    def upload_records(self, session: ServerSession, orders: list[dict[str, str]], settlements: list[dict[str, str]]) -> ReconReport:
        return self._upload(session, lambda: (
            ingest_records(orders, self._orders_schema, "orders_upload"),
            ingest_records(settlements, self._settlements_schema, "settlements_upload"),
        ))

    def _upload(self, session: ServerSession, parse: Any) -> ReconReport:
        require_role(session, *UPLOAD_ROLES)
        key = (session.tenant_id, session.shop_id)
        try:
            if self._rulebook is None:
                raise ReconError("pack rule book is not verified; reconciliation is disabled", code="RECON_RULES_UNVERIFIED")
            orders, sets = parse()
            report = reconcile(orders, sets, self._rulebook)
        except GuardError as e:
            with self._lock:  # replace any previous upload: stale results must not survive a bad upload
                self._errors[key] = e
                self._reports.pop(key, None)
                self._known.pop(key, None)
            raise
        known = {r.values["order_id"] for r in orders + sets}
        with self._lock:
            self._errors.pop(key, None)
            self._reports[key] = report
            self._known[key] = known
        return report

    def report(self, session: ServerSession) -> ReconReport:
        key = (session.tenant_id, session.shop_id)
        with self._lock:
            if key in self._errors:
                raise self._errors[key]
            if key not in self._reports:
                raise ReconError("no settlement upload for this shop", code="RECON_EMPTY_INPUT")
            return self._reports[key]

    def lookup(self, session: ServerSession, order_id: str) -> list[dict[str, Any]]:
        report = self.report(session)
        with self._lock:
            known = self._known[(session.tenant_id, session.shop_id)]
        if order_id not in known:
            raise ScopeViolation("resource not found in session scope", code="SCOPE_NOT_FOUND")
        return [{k: d[k] for k in LOOKUP_FIELDS} for d in report.to_dicts() if d["order_id"] == order_id]


__all__ = ["ReconService", "Record"]
