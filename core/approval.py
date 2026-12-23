"""Approval guard for money-moving or state-changing actions.

An approval binds: shop scope, requesting actor, the exact payload (sha256 of
canonical JSON), and an expiry. It transitions PENDING -> {APPROVED, REJECTED,
EXPIRED} exactly once (compare-and-set under a lock).
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from core.audit import AuditLog, audited
from core.canonical import payload_hash
from core.clock import Clock, SystemClock
from core.errors import ApprovalError, ScopeViolation
from core.session import Role, ServerSession, require_same_shop
from core.storage import MemoryStore, RecordStore
from core.trace import current_trace_id

STREAM = "approvals"

APPROVER_ROLES = frozenset({Role.FINANCE_APPROVER, Role.OWNER})
REQUESTER_ROLES = frozenset({Role.AGENT, Role.FINANCE_APPROVER, Role.OWNER})
MAX_TTL = timedelta(hours=24)


class ApprovalState(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    approval_id: str
    tenant_id: str
    shop_id: str
    action: str
    payload_hash: str
    requested_by: str
    created_at: datetime
    expires_at: datetime
    state: ApprovalState = ApprovalState.PENDING
    decided_by: str | None = None
    decided_at: datetime | None = None
    override_reason: str | None = None  # set only for an owner self-approval override
    origin_trace_id: str | None = None  # trace of the run that requested it (links approver to drafter)


class ApprovalStore:
    def __init__(self, clock: Clock | None = None, audit: AuditLog | None = None, store: RecordStore | None = None) -> None:
        self._clock = clock or SystemClock()
        self._audit = audit or AuditLog(self._clock)
        self._store = store or MemoryStore()
        self._items: dict[str, ApprovalRequest] = {}
        self._lock = threading.Lock()
        for r in self._store.read(STREAM):  # latest snapshot per id wins
            self._items[r["approval_id"]] = ApprovalRequest(**{**r, "state": ApprovalState(r["state"])})

    def _put(self, req: ApprovalRequest) -> None:
        """Write-ahead, then update memory. Caller holds the lock."""
        self._store.append(STREAM, {f: getattr(req, f) for f in ApprovalRequest.__slots__})
        self._items[req.approval_id] = req

    @property
    def audit(self) -> AuditLog:
        return self._audit

    def pending_count(self) -> int:
        with self._lock:
            return sum(1 for r in self._items.values() if r.state is ApprovalState.PENDING)

    @audited("approval.create")
    def create(self, session: ServerSession, action: str, payload: Any, ttl: timedelta) -> ApprovalRequest:
        if session.role not in REQUESTER_ROLES:
            raise ApprovalError("role may not request approvals", code="APPROVAL_ROLE_DENIED")
        if ttl <= timedelta(0) or ttl > MAX_TTL:
            raise ApprovalError("ttl out of range", code="APPROVAL_TTL_INVALID")
        now = self._clock.now()
        req = ApprovalRequest(
            approval_id=uuid.uuid4().hex,
            tenant_id=session.tenant_id,
            shop_id=session.shop_id,
            action=action,
            payload_hash=payload_hash(payload),
            requested_by=session.actor_id,
            created_at=now,
            expires_at=now + ttl,
            origin_trace_id=current_trace_id(),
        )
        with self._lock:
            self._put(req)
        return req

    def get(self, session: ServerSession, approval_id: str) -> ApprovalRequest:
        with self._lock:
            req = self._items.get(approval_id)
        if req is None:
            raise ScopeViolation("resource not found in session scope", code="SCOPE_NOT_FOUND")
        require_same_shop(session, req.tenant_id, req.shop_id)
        return req

    @audited("approval.approve")
    def approve(self, session: ServerSession, approval_id: str, action: str, payload: Any) -> ApprovalRequest:
        return self._decide(session, approval_id, action, payload, ApprovalState.APPROVED)

    @audited("approval.reject")
    def reject(self, session: ServerSession, approval_id: str) -> ApprovalRequest:
        return self._decide(session, approval_id, None, None, ApprovalState.REJECTED)

    @audited("approval.expire_due")
    def expire_due(self, session: ServerSession) -> list[str]:
        """Mark every PENDING request of the session's shop past its expiry as EXPIRED."""
        now = self._clock.now()
        out = []
        with self._lock:
            for aid, r in list(self._items.items()):
                if (r.tenant_id, r.shop_id) == (session.tenant_id, session.shop_id) and r.state is ApprovalState.PENDING and now >= r.expires_at:
                    self._put(replace(r, state=ApprovalState.EXPIRED, decided_at=now))
                    out.append(aid)
        return sorted(out)

    @audited("approval.owner_override")
    def approve_owner_override(self, session: ServerSession, approval_id: str, action: str, payload: Any, reason: str) -> ApprovalRequest:
        """Owner approves their OWN request. Only callable via core.workflow after its
        policy checks (enabled, cap, re-auth, rate limit). All other checks still apply."""
        if session.role is not Role.OWNER:
            raise ApprovalError("only an owner may use the override", code="APPROVAL_ROLE_DENIED")
        if not reason.strip():
            raise ApprovalError("override needs a reason", code="OVERRIDE_REASON_REQUIRED")
        return self._decide(session, approval_id, action, payload, ApprovalState.APPROVED, override_reason=reason.strip())

    def _decide(
        self, session: ServerSession, approval_id: str, action: str | None, payload: Any, target: ApprovalState,
        override_reason: str | None = None,
    ) -> ApprovalRequest:
        # Hash outside the lock; it can raise on float payloads.
        presented_hash = payload_hash(payload) if target is ApprovalState.APPROVED else None
        with self._lock:
            req = self._items.get(approval_id)
            if req is None or req.tenant_id != session.tenant_id or req.shop_id != session.shop_id:
                raise ScopeViolation("resource not found in session scope", code="SCOPE_NOT_FOUND")
            if session.role not in APPROVER_ROLES:
                raise ApprovalError("role may not decide approvals", code="APPROVAL_ROLE_DENIED")
            if override_reason is None and session.actor_id == req.requested_by:
                raise ApprovalError("requester cannot approve their own request", code="APPROVAL_SELF")
            if override_reason is not None and session.actor_id != req.requested_by:
                raise ApprovalError("override only applies to the owner's own request", code="OVERRIDE_NOT_APPLICABLE")
            if req.state is not ApprovalState.PENDING:
                raise ApprovalError(f"approval already {req.state.value}", code="APPROVAL_ALREADY_DECIDED")
            now = self._clock.now()
            if now >= req.expires_at:
                self._put(replace(req, state=ApprovalState.EXPIRED, decided_at=now))
                raise ApprovalError("approval expired", code="APPROVAL_EXPIRED")
            if target is ApprovalState.APPROVED:
                if action != req.action:
                    raise ApprovalError("action does not match approval", code="APPROVAL_ACTION_MISMATCH")
                if presented_hash != req.payload_hash:
                    raise ApprovalError("payload changed since approval was requested", code="APPROVAL_PAYLOAD_MISMATCH")
            decided = replace(req, state=target, decided_by=session.actor_id, decided_at=now, override_reason=override_reason)
            self._put(decided)
            return decided
