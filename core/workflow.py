"""Draft-only refund/coupon workflow.

    agent drafts  ->  separate approver decides  ->  execution (gateway / coupon issuer)

* Drafting reserves refund balance and creates an approval bound to the exact
  payload hash. The drafting role (AGENT) can never decide or execute.
* The approver approves the payload hash they were shown. If the stored draft
  no longer matches that hash, the approval is refused.
* Execution happens at most once: the approval's single PENDING transition is
  the gate, and the ledger independently refuses a second submit.
* Reject or expiry releases the reserved refund balance.

Separate approver is the default: an OWNER may approve a draft created by
staff or by the assistant, but never their own draft (APPROVAL_SELF).

Owner self-approval override (single-person shops)
--------------------------------------------------
Disabled unless the owner explicitly configures it for their shop, and the pack
provides a ceiling. When enabled, ``owner_override_approve`` additionally requires:
* the caller is an OWNER and is the drafter (otherwise use normal approval);
* a written reason;
* amount <= the shop's cap (the cap itself must be <= the pack ceiling);
* fewer than ``max_per_day`` overrides for the shop today;
* the payload hash the owner was shown;
* a fresh, single-use re-authentication token for the same actor.
Every override is audited and kept in an override log. Approval checks are never
disabled: action, payload hash, expiry and single transition still apply.

Note: in a single-person shop, drafts created by the assistant have a different
actor, so the owner approves them through the normal path. The override is only
needed when the owner drafts and approves the same action themselves.
"""

from __future__ import annotations

import secrets
import threading
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Protocol

from core.approval import ApprovalRequest, ApprovalState, ApprovalStore
from core.audit import AuditLog, audited
from core.clock import Clock, SystemClock
from core.canonical import payload_hash
from core.errors import ApprovalError, GuardError, RefundError, ScopeViolation
from core.ledger import RefundGateway, RefundLedger, RefundStatus
from core.money import Money
from core.session import Role, ServerSession, require_role
from core.storage import MemoryStore, RecordStore
from core.trace import current_trace_id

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
    origin_trace_id: str | None = None


@dataclass(frozen=True)
class Decision:
    approval_id: str
    state: ApprovalState
    refund_status: RefundStatus | None = None
    coupon_status: CouponStatus | None = None


@dataclass(frozen=True)
class OwnerOverridePolicy:
    max_amount: Money
    max_per_day: int = 3
    reauth_max_age: timedelta = timedelta(minutes=5)

    def __post_init__(self) -> None:
        if self.max_amount.is_negative() or self.max_amount.is_zero():
            raise ApprovalError("override cap must be positive", code="OVERRIDE_POLICY_INVALID")
        if type(self.max_per_day) is not int or self.max_per_day < 1:
            raise ApprovalError("max_per_day must be a positive int", code="OVERRIDE_POLICY_INVALID")
        if not timedelta(0) < self.reauth_max_age <= timedelta(minutes=15):
            raise ApprovalError("reauth_max_age must be in (0, 15 min]", code="OVERRIDE_POLICY_INVALID")


@dataclass(frozen=True)
class OverrideRecord:
    approval_id: str
    tenant_id: str
    shop_id: str
    actor_id: str
    amount: Money
    reason: str
    at: datetime


@dataclass
class _ReauthToken:
    actor: str
    tenant: str
    shop: str
    issued_at: datetime
    used: bool = False


class ReauthService:
    """Stand-in for the auth server's step-up re-authentication (e.g. password or OTP).

    issue() would only be called after the identity provider re-verifies the user.
    Tokens are bound to actor + shop, single-use, and short-lived.
    """

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()
        self._tokens: dict[str, _ReauthToken] = {}
        self._lock = threading.Lock()

    def issue(self, session: ServerSession) -> str:
        tok = secrets.token_urlsafe(24)
        with self._lock:
            self._tokens[tok] = _ReauthToken(session.actor_id, session.tenant_id, session.shop_id, self._clock.now())
        return tok

    def consume(self, session: ServerSession, token: str, max_age: timedelta) -> None:
        with self._lock:
            t = self._tokens.get(token)
            ok = (
                t is not None
                and not t.used
                and (t.actor, t.tenant, t.shop) == (session.actor_id, session.tenant_id, session.shop_id)
                and self._clock.now() - t.issued_at <= max_age
            )
            if t is not None and (t.actor, t.tenant, t.shop) == (session.actor_id, session.tenant_id, session.shop_id):
                t.used = True  # burn on any attempt by its owner, valid or stale
        if not ok:
            raise ApprovalError("fresh re-authentication required", code="OVERRIDE_REAUTH_REQUIRED")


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
        *,
        clock: Clock | None = None,
        reauth: ReauthService | None = None,
        override_ceiling: Money | None = None,
        store: RecordStore | None = None,
    ) -> None:
        self._ledger = ledger
        self._approvals = approvals
        self._gateway = gateway
        self._coupons = coupon_issuer
        self._audit = audit or approvals.audit
        self._drafts: dict[str, Draft] = {}
        self._by_subject: dict[tuple[str, str, str, str], str] = {}  # (tenant, shop, kind, id) -> approval_id
        self._coupon_status: dict[str, CouponStatus] = {}
        self._clock = clock or SystemClock()
        self._reauth = reauth
        self._override_ceiling = override_ceiling  # from the pack; None = override unavailable
        self._override_policy: dict[tuple[str, str], OwnerOverridePolicy] = {}
        self._override_log: list[OverrideRecord] = []
        self._lock = threading.RLock()
        self._records = store or MemoryStore()
        self._replay()

    # ---- persistence (write-ahead; see core/storage.py) ---------------------

    def _replay(self) -> None:
        for r in self._records.read("workflow.drafts"):
            d = Draft(**{**r, "kind": DraftKind(r["kind"])})
            self._drafts[d.approval_id] = d
            self._by_subject[(d.tenant_id, d.shop_id, d.kind.value, d.subject_id)] = d.approval_id
        for r in self._records.read("workflow.coupons"):
            self._coupon_status[r["coupon_id"]] = CouponStatus(r["status"])
        for r in self._records.read("workflow.override_policy"):
            key = (r["tenant_id"], r["shop_id"])
            if r["policy"] is None:
                self._override_policy.pop(key, None)
            else:
                self._override_policy[key] = OwnerOverridePolicy(**r["policy"])
        for r in self._records.read("workflow.overrides"):
            self._override_log.append(OverrideRecord(**r))

    def _set_coupon(self, coupon_id: str, status: CouponStatus) -> None:
        self._records.append("workflow.coupons", {"coupon_id": coupon_id, "status": status.value})
        self._coupon_status[coupon_id] = status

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
            self._set_coupon(coupon_id, CouponStatus.DRAFT)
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
        d = Draft(kind, aid, subject, session.tenant_id, session.shop_id, order_id, payload, payload_hash(payload), session.actor_id,
                  current_trace_id())
        self._records.append("workflow.drafts", {f.name: getattr(d, f.name) for f in fields(Draft)})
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

    def pending_drafts(self, session: ServerSession) -> list[tuple[Draft, ApprovalRequest]]:
        """Drafts of the session's shop whose approval is still PENDING (approver queue)."""
        with self._lock:
            mine = [d for d in self._drafts.values() if (d.tenant_id, d.shop_id) == (session.tenant_id, session.shop_id)]
        out = []
        for d in mine:
            req = self._approvals.get(session, d.approval_id)
            if req.state is ApprovalState.PENDING:
                out.append((d, req))
        return sorted(out, key=lambda x: x[1].created_at)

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
        return self._execute(session, d)

    def _execute(self, session: ServerSession, d: Draft) -> Decision:
        # The approval moved PENDING -> APPROVED exactly once; only this caller executes.
        approval_id = d.approval_id
        if d.kind is DraftKind.REFUND:
            status = self._ledger.submit(session, d.subject_id, self._gateway)
            return Decision(approval_id, ApprovalState.APPROVED, refund_status=status)
        try:
            self._coupons.issue(d.subject_id, d.order_id, d.payload["value"])
            cs = CouponStatus.ISSUED
        except Exception:  # noqa: BLE001 - issuer failure is recorded, never retried silently
            cs = CouponStatus.FAILED
        with self._lock:
            self._set_coupon(d.subject_id, cs)
        return Decision(approval_id, ApprovalState.APPROVED, coupon_status=cs)

    # ---- owner self-approval override (opt-in, single-person shops) -------

    @audited("workflow.configure_owner_override")
    def configure_owner_override(self, session: ServerSession, policy: OwnerOverridePolicy | None) -> None:
        """Owner enables (policy) or disables (None) the override for their own shop."""
        require_role(session, Role.OWNER)
        key = (session.tenant_id, session.shop_id)
        if policy is None:
            with self._lock:
                self._records.append("workflow.override_policy", {"tenant_id": key[0], "shop_id": key[1], "policy": None})
                self._override_policy.pop(key, None)
            return
        ceiling = self._override_ceiling
        if ceiling is None or self._reauth is None:
            raise ApprovalError("override not available for this deployment", code="OVERRIDE_DISABLED")
        if policy.max_amount.currency != ceiling.currency or policy.max_amount > ceiling:
            raise ApprovalError(f"override cap must be <= pack ceiling {ceiling}", code="OVERRIDE_POLICY_INVALID")
        with self._lock:
            self._records.append("workflow.override_policy", {"tenant_id": key[0], "shop_id": key[1], "policy": {
                "max_amount": policy.max_amount, "max_per_day": policy.max_per_day, "reauth_max_age": policy.reauth_max_age}})
            self._override_policy[key] = policy

    def override_policy(self, session: ServerSession) -> OwnerOverridePolicy | None:
        return self._override_policy.get((session.tenant_id, session.shop_id))

    def override_log(self, session: ServerSession) -> tuple[OverrideRecord, ...]:
        with self._lock:
            return tuple(r for r in self._override_log if (r.tenant_id, r.shop_id) == (session.tenant_id, session.shop_id))

    @audited("workflow.owner_override")
    def owner_override_approve(
        self, session: ServerSession, approval_id: str, seen_payload_hash: str, reauth_token: str, reason: str
    ) -> Decision:
        require_role(session, Role.OWNER)
        d = self.get_draft(session, approval_id)
        if d.requested_by != session.actor_id:
            raise ApprovalError("not your own draft; use normal approval", code="OVERRIDE_NOT_APPLICABLE")
        policy = self.override_policy(session)
        if policy is None or self._reauth is None:
            raise ApprovalError("owner override is not enabled for this shop", code="OVERRIDE_DISABLED")
        if not reason.strip():
            raise ApprovalError("override needs a reason", code="OVERRIDE_REASON_REQUIRED")
        amount = d.payload["amount"] if d.kind is DraftKind.REFUND else d.payload["value"]
        if amount.currency != policy.max_amount.currency or amount > policy.max_amount:
            raise ApprovalError(f"amount above override cap {policy.max_amount}", code="OVERRIDE_OVER_CAP")
        if seen_payload_hash != d.payload_hash:
            raise ApprovalError("owner saw a different payload", code="APPROVAL_PAYLOAD_MISMATCH")
        action = REFUND_ACTION if d.kind is DraftKind.REFUND else COUPON_ACTION
        today = self._clock.now().date()
        with self._lock:  # limit check, approval and log entry are one atomic step
            used_today = sum(1 for r in self.override_log(session) if r.at.date() == today)
            if used_today >= policy.max_per_day:
                raise ApprovalError("daily override limit reached", code="OVERRIDE_RATE_LIMITED")
            self._reauth.consume(session, reauth_token, policy.reauth_max_age)
            self._approvals.approve_owner_override(session, approval_id, action, d.payload, reason)
            rec = OverrideRecord(approval_id, session.tenant_id, session.shop_id, session.actor_id, amount, reason.strip(), self._clock.now())
            self._records.append("workflow.overrides", {f.name: getattr(rec, f.name) for f in fields(OverrideRecord)})
            self._override_log.append(rec)
        return self._execute(session, d)

    @audited("workflow.reject")
    def reject(self, session: ServerSession, approval_id: str) -> Decision:
        require_role(session, Role.FINANCE_APPROVER, Role.OWNER)
        d = self.get_draft(session, approval_id)
        self._approvals.reject(session, approval_id)
        self._release(session, d, CouponStatus.REJECTED)
        return Decision(approval_id, ApprovalState.REJECTED)

    @audited("workflow.sweep_expired")
    def sweep_expired(self, session: ServerSession) -> list[str]:
        """Expire overdue drafts for the session's shop and release their reservations.

        Must be called periodically (no scheduler exists yet); without it an expired
        draft keeps its refund balance reserved until someone tries to approve it.
        """
        require_role(session, Role.FINANCE_APPROVER, Role.OWNER)
        expired = self._approvals.expire_due(session)
        for aid in expired:
            d = self._drafts.get(aid)
            if d is not None:
                self._release(session, d, CouponStatus.EXPIRED)
        return expired

    def _release(self, session: ServerSession, d: Draft, coupon_final: CouponStatus) -> None:
        if d.kind is DraftKind.REFUND:
            if self._ledger.status(session, d.subject_id) is RefundStatus.PENDING:
                self._ledger.cancel(session, d.subject_id)
        else:
            with self._lock:
                self._set_coupon(d.subject_id, coupon_final)

    # ---- follow-up on unknown outcomes ------------------------------------

    def resolve_unknown(self, session: ServerSession, approval_id: str) -> RefundStatus:
        d = self.get_draft(session, approval_id)
        if d.kind is not DraftKind.REFUND:
            raise RefundError("only refunds have gateway outcomes", code="DRAFT_NOT_REFUND")
        return self._ledger.resolve_unknown(session, d.subject_id, self._gateway)
