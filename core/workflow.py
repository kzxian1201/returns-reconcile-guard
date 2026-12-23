"""Draft-only refund/coupon workflow.

    agent drafts  ->  separate approver decides  ->  execution (gateway / coupon issuer)

* Drafting reserves refund balance and creates an approval bound to the exact
  payload hash. The drafting role (AGENT) can never decide or execute.
* The approver approves the payload hash they were shown. If the stored draft
  no longer matches that hash, the approval is refused.
* Execution happens at most once: the approval's single PENDING transition is
  the gate, and the ledger independently refuses a second submit.
* Reject or expiry releases the reserved refund balance.

Owner-override constraint: an OWNER may approve a draft created by staff or by
the assistant, but never their own draft (APPROVAL_SELF). A single-person shop
therefore cannot self-approve; that case needs a separately designed, audited
path and is intentionally not provided here.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from typing import Any, Protocol

from core.approval import ApprovalState, ApprovalStore
from core.audit import AuditLog, audited
from core.canonical import payload_hash
from core.errors import ApprovalError, GuardError, RefundError, ScopeViolation
from core.ledger import RefundGateway, RefundLedger, RefundStatus
from core.money import Money
from core.session import Role, ServerSession, require_role

REFUND_ACTION = "refund.execute"
COUPON_ACTION = "coupon.issue"
DRAFT_TTL = timedelta(hours=4)
DRAFTER_ROLES = (Role.AGENT, Role.FINANCE_APPROVER, Role.OWNER)


class DraftKind(str, Enum):
    REFUND = "refund"
    COUPON = "coupon"


class CouponStatus(str, Enum):
    DRAFT = "draft"
    ISSUED = "issued"
    REJECTED = "rejected"
    EXPIRED = "expired"
    FAILED = "failed"


@dataclass(frozen=True)
class Draft:
    kind: DraftKind
    approval_id: str
    subject_id: str  # refund_id or coupon_id
    tenant_id: str
    shop_id: str
    order_id: str
    payload: dict[str, Any]
    payload_hash: str
    requested_by: str


@dataclass(frozen=True)
class Decision:
    approval_id: str
    state: ApprovalState
    refund_status: RefundStatus | None = None
    coupon_status: CouponStatus | None = None


class CouponIssuer(Protocol):
    def issue(self, coupon_id: str, order_ref: str, value: Money) -> None: ...


class RefundWorkflow:
    def __init__(
        self,
        ledger: RefundLedger,
        approvals: ApprovalStore,
        gateway: RefundGateway,
        coupon_issuer: CouponIssuer,
        audit: AuditLog | None = None,
    ) -> None:
        self._ledger = ledger
        self._approvals = approvals
        self._gateway = gateway
        self._coupons = coupon_issuer
        self._audit = audit or approvals.audit
        self._drafts: dict[str, Draft] = {}
        self._by_subject: dict[tuple[str, str, str, str], str] = {}  # (tenant, shop, kind, id) -> approval_id
        self._coupon_status: dict[str, CouponStatus] = {}
        self._lock = threading.RLock()

    @property
    def audit(self) -> AuditLog:
        return self._audit

    # ---- drafting (assistant or staff) ------------------------------------

    @audited("workflow.draft_refund")
    def draft_refund(self, session: ServerSession, order_id: str, refund_id: str, amount: Money, reason: str) -> Draft:
        require_role(session, *DRAFTER_ROLES)
        payload = {"order_id": order_id, "refund_id": refund_id, "amount": amount, "reason": reason}
        with self._lock:
            existing = self._existing(session, DraftKind.REFUND, refund_id, payload)
            if existing:
                return existing
            self._ledger.request(session, order_id, refund_id, amount)  # reserves balance
            try:
                req = self._approvals.create(session, REFUND_ACTION, payload, DRAFT_TTL)
            except GuardError:
                self._ledger.cancel(session, refund_id)  # compensate: release the reservation
                raise
            return self._store(session, DraftKind.REFUND, req.approval_id, refund_id, order_id, payload)

    @audited("workflow.draft_coupon")
    def draft_coupon(self, session: ServerSession, order_id: str, coupon_id: str, value: Money, reason: str) -> Draft:
        require_role(session, *DRAFTER_ROLES)
        captured = self._ledger.captured(session, order_id)  # also enforces shop scope
        if value.currency != captured.currency:
            raise RefundError("coupon currency differs from order currency", code="COUPON_CURRENCY_MISMATCH")
        if value.is_negative() or value.is_zero() or value > captured:
            raise RefundError("coupon value must be positive and not exceed the order amount", code="COUPON_INVALID_VALUE")
        payload = {"order_id": order_id, "coupon_id": coupon_id, "value": value, "reason": reason}
        with self._lock:
            existing = self._existing(session, DraftKind.COUPON, coupon_id, payload)
            if existing:
                return existing
            req = self._approvals.create(session, COUPON_ACTION, payload, DRAFT_TTL)
            self._coupon_status[coupon_id] = CouponStatus.DRAFT
            return self._store(session, DraftKind.COUPON, req.approval_id, coupon_id, order_id, payload)

    def _existing(self, session: ServerSession, kind: DraftKind, subject_id: str, payload: dict[str, Any]) -> Draft | None:
        aid = self._by_subject.get((session.tenant_id, session.shop_id, kind.value, subject_id))
        if aid is None:
            return None
        d = self._drafts[aid]
        if d.payload_hash != payload_hash(payload):
            raise RefundError(f"{kind.value} id reused with a different payload", code="DRAFT_ID_REUSED")
        return d  # idempotent retry of the same draft

    def _store(self, session: ServerSession, kind: DraftKind, aid: str, subject: str, order_id: str, payload: dict[str, Any]) -> Draft:
        d = Draft(kind, aid, subject, session.tenant_id, session.shop_id, order_id, payload, payload_hash(payload), session.actor_id)
        self._drafts[aid] = d
        self._by_subject[(session.tenant_id, session.shop_id, kind.value, subject)] = aid
        return d

    # ---- reading (approver UI) --------------------------------------------

    def get_draft(self, session: ServerSession, approval_id: str) -> Draft:
        with self._lock:
            d = self._drafts.get(approval_id)
        if d is None or (d.tenant_id, d.shop_id) != (session.tenant_id, session.shop_id):
            raise ScopeViolation("resource not found in session scope", code="SCOPE_NOT_FOUND")
        return d

    def coupon_status(self, session: ServerSession, approval_id: str) -> CouponStatus:
        d = self.get_draft(session, approval_id)
        return self._coupon_status[d.subject_id]

    # ---- deciding (separate approver) -------------------------------------

    @audited("workflow.approve")
    def approve(self, session: ServerSession, approval_id: str, seen_payload_hash: str) -> Decision:
        """Approve exactly what the approver was shown, then execute once."""
        require_role(session, Role.FINANCE_APPROVER, Role.OWNER)
        d = self.get_draft(session, approval_id)
        if seen_payload_hash != d.payload_hash:
            raise ApprovalError("approver saw a different payload", code="APPROVAL_PAYLOAD_MISMATCH")
        action = REFUND_ACTION if d.kind is DraftKind.REFUND else COUPON_ACTION
        try:
            self._approvals.approve(session, approval_id, action, d.payload)
        except ApprovalError as e:
            if e.code == "APPROVAL_EXPIRED":
                self._release(session, d, CouponStatus.EXPIRED)
            raise
        # The approval moved PENDING -> APPROVED exactly once; only this caller executes.
        if d.kind is DraftKind.REFUND:
            status = self._ledger.submit(session, d.subject_id, self._gateway)
            return Decision(approval_id, ApprovalState.APPROVED, refund_status=status)
        try:
            self._coupons.issue(d.subject_id, d.order_id, d.payload["value"])
            cs = CouponStatus.ISSUED
        except Exception:  # noqa: BLE001 - issuer failure is recorded, never retried silently
            cs = CouponStatus.FAILED
        with self._lock:
            self._coupon_status[d.subject_id] = cs
        return Decision(approval_id, ApprovalState.APPROVED, coupon_status=cs)

    @audited("workflow.reject")
    def reject(self, session: ServerSession, approval_id: str) -> Decision:
        require_role(session, Role.FINANCE_APPROVER, Role.OWNER)
        d = self.get_draft(session, approval_id)
        self._approvals.reject(session, approval_id)
        self._release(session, d, CouponStatus.REJECTED)
        return Decision(approval_id, ApprovalState.REJECTED)

    def _release(self, session: ServerSession, d: Draft, coupon_final: CouponStatus) -> None:
        if d.kind is DraftKind.REFUND:
            if self._ledger.status(session, d.subject_id) is RefundStatus.PENDING:
                self._ledger.cancel(session, d.subject_id)
        else:
            with self._lock:
                self._coupon_status[d.subject_id] = coupon_final

    # ---- follow-up on unknown outcomes ------------------------------------

    def resolve_unknown(self, session: ServerSession, approval_id: str) -> RefundStatus:
        d = self.get_draft(session, approval_id)
        if d.kind is not DraftKind.REFUND:
            raise RefundError("only refunds have gateway outcomes", code="DRAFT_NOT_REFUND")
        return self._ledger.resolve_unknown(session, d.subject_id, self._gateway)
