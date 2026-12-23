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


class ApprovalStore:
    def __init__(self, clock: Clock | None = None, audit: AuditLog | None = None) -> None:
        self._clock = clock or SystemClock()
        self._audit = audit or AuditLog(self._clock)
        self._items: dict[str, ApprovalRequest] = {}
        self._lock = threading.Lock()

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
        )
        with self._lock:
            self._items[req.approval_id] = req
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

    def _decide(self, session: ServerSession, approval_id: str, action: str | None, payload: Any, target: ApprovalState) -> ApprovalRequest:
        # Hash outside the lock; it can raise on float payloads.
        presented_hash = payload_hash(payload) if target is ApprovalState.APPROVED else None
        with self._lock:
            req = self._items.get(approval_id)
            if req is None or req.tenant_id != session.tenant_id or req.shop_id != session.shop_id:
                raise ScopeViolation("resource not found in session scope", code="SCOPE_NOT_FOUND")
            if session.role not in APPROVER_ROLES:
                raise ApprovalError("role may not decide approvals", code="APPROVAL_ROLE_DENIED")
            if session.actor_id == req.requested_by:
                raise ApprovalError("requester cannot approve their own request", code="APPROVAL_SELF")
            if req.state is not ApprovalState.PENDING:
                raise ApprovalError(f"approval already {req.state.value}", code="APPROVAL_ALREADY_DECIDED")
            now = self._clock.now()
            if now >= req.expires_at:
                self._items[approval_id] = replace(req, state=ApprovalState.EXPIRED, decided_at=now)
                raise ApprovalError("approval expired", code="APPROVAL_EXPIRED")
            if target is ApprovalState.APPROVED:
                if action != req.action:
                    raise ApprovalError("action does not match approval", code="APPROVAL_ACTION_MISMATCH")
                if presented_hash != req.payload_hash:
                    raise ApprovalError("payload changed since approval was requested", code="APPROVAL_PAYLOAD_MISMATCH")
            decided = replace(req, state=target, decided_by=session.actor_id, decided_at=now)
            self._items[approval_id] = decided
            return decided
