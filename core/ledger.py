"""Append-only refund ledger. Refund status is DERIVED from events, never stored.

Key invariants
--------------
* The refundable balance is captured - (pending + in_flight + unknown + succeeded).
  An UNKNOWN refund (gateway timeout) keeps holding its amount, so no second
  refund can spend the same money while the first one's outcome is unresolved.
* A refund in UNKNOWN can never be re-submitted. It can only be resolved by an
  authoritative gateway lookup using the SAME idempotency key.
* Terminal states (SUCCEEDED, FAILED) are final.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Protocol

from core.audit import AuditLog, audited
from core.clock import Clock, SystemClock
from core.errors import (
    InsufficientRefundableBalance,
    RefundError,
    RefundStateError,
    ScopeViolation,
)
from core.money import Money
from core.session import Role, ServerSession, require_role, require_same_shop
from core.storage import MemoryStore, RecordStore

STREAM = "ledger"


class EventType(str, Enum):
    REQUESTED = "requested"
    SUBMITTED = "submitted"
    CONFIRMED = "confirmed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class RefundStatus(str, Enum):
    PENDING = "pending"  # requested, not yet sent to gateway
    IN_FLIGHT = "in_flight"
    UNKNOWN = "unknown"  # gateway outcome unknown; balance stays held
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


HOLDING = frozenset({RefundStatus.PENDING, RefundStatus.IN_FLIGHT, RefundStatus.UNKNOWN, RefundStatus.SUCCEEDED})
TERMINAL = frozenset({RefundStatus.SUCCEEDED, RefundStatus.FAILED, RefundStatus.CANCELLED})

_TRANSITIONS: dict[RefundStatus | None, dict[EventType, RefundStatus]] = {
    None: {EventType.REQUESTED: RefundStatus.PENDING},
    RefundStatus.PENDING: {EventType.SUBMITTED: RefundStatus.IN_FLIGHT, EventType.CANCELLED: RefundStatus.CANCELLED},
    RefundStatus.IN_FLIGHT: {
        EventType.CONFIRMED: RefundStatus.SUCCEEDED,
        EventType.FAILED: RefundStatus.FAILED,
        EventType.TIMED_OUT: RefundStatus.UNKNOWN,
    },
    RefundStatus.UNKNOWN: {EventType.CONFIRMED: RefundStatus.SUCCEEDED, EventType.FAILED: RefundStatus.FAILED},
}


@dataclass(frozen=True, slots=True)
class LedgerEvent:
    seq: int
    refund_id: str
    type: EventType
    at: datetime
    amount: Money | None = None
    detail: str = ""


def derive_status(events: list[LedgerEvent]) -> RefundStatus:
    """Replay events through the state machine. Raises on an illegal history."""
    status: RefundStatus | None = None
    for ev in events:
        nxt = _TRANSITIONS.get(status, {}).get(ev.type)
        if nxt is None:
            raise RefundStateError(f"illegal event {ev.type.value} in state {status}", code="REFUND_ILLEGAL_TRANSITION")
        status = nxt
    if status is None:
        raise RefundStateError("no events", code="REFUND_NO_HISTORY")
    return status


# ---- gateway port --------------------------------------------------------


class GatewayTimeout(Exception):
    """Gateway did not answer in time. The charge may or may not have happened."""


class GatewayOutcome(str, Enum):
    CONFIRMED = "confirmed"
    FAILED = "failed"
    NOT_FOUND = "not_found"


class RefundGateway(Protocol):
    def refund(self, idempotency_key: str, order_ref: str, amount: Money) -> GatewayOutcome: ...

    def lookup(self, idempotency_key: str) -> GatewayOutcome: ...


# ---- ledger --------------------------------------------------------------


@dataclass(slots=True)
class OrderAccount:
    tenant_id: str
    shop_id: str
    order_id: str
    captured: Money
    refunds: dict[str, list[LedgerEvent]] = field(default_factory=dict)
    amounts: dict[str, Money] = field(default_factory=dict)


class RefundLedger:
    def __init__(self, clock: Clock | None = None, audit: AuditLog | None = None, store: RecordStore | None = None) -> None:
        self._clock = clock or SystemClock()
        self._audit = audit or AuditLog(self._clock)
        self._store = store or MemoryStore()
        self._orders: dict[tuple[str, str, str], OrderAccount] = {}
        self._refund_index: dict[str, tuple[str, str, str]] = {}
        self._seq = 0
        self._lock = threading.RLock()
        self._replay()

    def _replay(self) -> None:
        """Rebuild state from the store. Every transition is re-validated; an
        illegal or inconsistent history raises instead of loading."""
        for r in self._store.read(STREAM):
            key = (r["tenant_id"], r["shop_id"], r["order_id"])
            if r["kind"] == "order_opened":
                if key in self._orders:
                    raise RefundStateError("duplicate order in stored history", code="LEDGER_CORRUPT")
                self._orders[key] = OrderAccount(*key, r["captured"])
                continue
            acct = self._orders.get(key)
            if acct is None or r["seq"] != self._seq + 1:
                raise RefundStateError("stored ledger history is inconsistent", code="LEDGER_CORRUPT")
            ev = LedgerEvent(r["seq"], r["refund_id"], EventType(r["type"]), r["at"], r["amount"], r["detail"])
            history = acct.refunds.setdefault(ev.refund_id, [])
            derive_status(history + [ev])
            if ev.type is EventType.REQUESTED:
                acct.amounts[ev.refund_id] = ev.amount  # type: ignore[assignment]
                self._refund_index[ev.refund_id] = key
            history.append(ev)
            self._seq = ev.seq

    # -- setup (would be fed by order ingestion in production) --
    def open_order(self, tenant_id: str, shop_id: str, order_id: str, captured: Money) -> None:
        if captured.is_negative() or captured.is_zero():
            raise RefundError("captured amount must be positive", code="REFUND_INVALID_AMOUNT")
        key = (tenant_id, shop_id, order_id)
        with self._lock:
            if key in self._orders:
                raise RefundError("order already opened", code="REFUND_ORDER_EXISTS")
            self._store.append(STREAM, {"kind": "order_opened", "tenant_id": tenant_id, "shop_id": shop_id, "order_id": order_id, "captured": captured})
            self._orders[key] = OrderAccount(tenant_id, shop_id, order_id, captured)

    def _account(self, session: ServerSession, order_id: str) -> OrderAccount:
        acct = self._orders.get((session.tenant_id, session.shop_id, order_id))
        if acct is None:
            raise ScopeViolation("resource not found in session scope", code="SCOPE_NOT_FOUND")
        return acct

    def _account_for_refund(self, session: ServerSession, refund_id: str) -> OrderAccount:
        key = self._refund_index.get(refund_id)
        if key is None:
            raise ScopeViolation("resource not found in session scope", code="SCOPE_NOT_FOUND")
        require_same_shop(session, key[0], key[1])
        return self._orders[key]

    def _append(self, acct: OrderAccount, refund_id: str, etype: EventType, amount: Money | None = None, detail: str = "") -> None:
        history = acct.refunds.get(refund_id, [])
        ev = LedgerEvent(self._seq + 1, refund_id, etype, self._clock.now(), amount, detail)
        derive_status(history + [ev])  # validates the transition before committing
        self._store.append(STREAM, {
            "kind": "event", "tenant_id": acct.tenant_id, "shop_id": acct.shop_id, "order_id": acct.order_id,
            "seq": ev.seq, "refund_id": refund_id, "type": etype.value, "at": ev.at, "amount": amount, "detail": detail,
        })  # write-ahead: a failed write leaves memory unchanged
        self._seq = ev.seq
        acct.refunds.setdefault(refund_id, []).append(ev)
        if etype is EventType.REQUESTED:
            acct.amounts[refund_id] = amount  # type: ignore[assignment]
            self._refund_index[refund_id] = (acct.tenant_id, acct.shop_id, acct.order_id)

    # -- reads --
    def status(self, session: ServerSession, refund_id: str) -> RefundStatus:
        with self._lock:
            acct = self._account_for_refund(session, refund_id)
            return derive_status(acct.refunds[refund_id])

    def events(self, session: ServerSession, refund_id: str) -> tuple[LedgerEvent, ...]:
        with self._lock:
            acct = self._account_for_refund(session, refund_id)
            return tuple(acct.refunds[refund_id])

    @property
    def audit(self) -> AuditLog:
        return self._audit

    def snapshot(self) -> dict[str, object]:
        """Full ledger state for invariant checks (tests, evals). Not tenant-scoped."""
        with self._lock:
            return {
                "seq": self._seq,
                "balances": {k: self._balance(a).minor for k, a in self._orders.items()},
                "statuses": {
                    rid: derive_status(evs).value for a in self._orders.values() for rid, evs in a.refunds.items()
                },
            }

    def refundable_balance(self, session: ServerSession, order_id: str) -> Money:
        with self._lock:
            acct = self._account(session, order_id)
            return self._balance(acct)

    @staticmethod
    def _balance(acct: OrderAccount) -> Money:
        held = Money.zero(acct.captured.currency)
        for rid, evs in acct.refunds.items():
            if derive_status(evs) in HOLDING:
                held = held + acct.amounts[rid]
        return acct.captured - held

    # -- writes --
    @audited("ledger.request")
    def request(self, session: ServerSession, order_id: str, refund_id: str, amount: Money) -> RefundStatus:
        """Reserve balance for a refund. Idempotent on (refund_id, amount)."""
        require_role(session, Role.AGENT, Role.FINANCE_APPROVER, Role.OWNER)
        if amount.is_negative() or amount.is_zero():
            raise RefundError("refund amount must be positive", code="REFUND_INVALID_AMOUNT")
        with self._lock:
            acct = self._account(session, order_id)
            if amount.currency != acct.captured.currency:
                raise RefundError("refund currency differs from order currency", code="REFUND_CURRENCY_MISMATCH")
            if refund_id in self._refund_index:
                existing = self._orders[self._refund_index[refund_id]]
                if existing is not acct or existing.amounts[refund_id] != amount:
                    raise RefundError("refund_id reused with different order or amount", code="REFUND_ID_REUSED")
                return derive_status(acct.refunds[refund_id])
            if amount > self._balance(acct):
                raise InsufficientRefundableBalance(
                    f"requested {amount} exceeds refundable {self._balance(acct)}", code="REFUND_OVER_BALANCE"
                )
            self._append(acct, refund_id, EventType.REQUESTED, amount)
            return RefundStatus.PENDING

    @audited("ledger.cancel")
    def cancel(self, session: ServerSession, refund_id: str) -> RefundStatus:
        with self._lock:
            acct = self._account_for_refund(session, refund_id)
            current = derive_status(acct.refunds[refund_id])
            if current is not RefundStatus.PENDING:
                raise RefundStateError(f"cannot cancel refund in state {current.value}", code="REFUND_NOT_PENDING")
            self._append(acct, refund_id, EventType.CANCELLED)
            return RefundStatus.CANCELLED

    @audited("ledger.submit")
    def submit(self, session: ServerSession, refund_id: str, gateway: RefundGateway) -> RefundStatus:
        """Send a PENDING refund to the gateway exactly once.

        Execution requires a money-moving role. In Phase 4 this is called only
        by the approval workflow after a separate approver signs off.
        """
        require_role(session, Role.FINANCE_APPROVER, Role.OWNER)
        with self._lock:
            acct = self._account_for_refund(session, refund_id)
            current = derive_status(acct.refunds[refund_id])
            if current is RefundStatus.UNKNOWN:
                raise RefundStateError("refund outcome UNKNOWN; resolve via lookup, never resubmit", code="REFUND_STATE_UNKNOWN")
            if current is not RefundStatus.PENDING:
                raise RefundStateError(f"cannot submit refund in state {current.value}", code="REFUND_NOT_PENDING")
            self._append(acct, refund_id, EventType.SUBMITTED)
            amount = acct.amounts[refund_id]
        # Gateway call happens outside the lock; the IN_FLIGHT state already
        # blocks concurrent submits of the same refund.
        try:
            outcome = gateway.refund(refund_id, acct.order_id, amount)
        except Exception as e:  # noqa: BLE001 - any non-answer means the outcome is unknown
            # Timeout, connection reset, client bug: the charge may or may not have
            # happened. Record UNKNOWN (balance stays held) instead of guessing.
            with self._lock:
                self._append(acct, refund_id, EventType.TIMED_OUT, detail=f"gateway error: {type(e).__name__}")
            return RefundStatus.UNKNOWN
        return self._apply_outcome(acct, refund_id, outcome, source="refund")

    @audited("ledger.resolve_unknown")
    def resolve_unknown(self, session: ServerSession, refund_id: str, gateway: RefundGateway) -> RefundStatus:
        """Ask the gateway, by the same idempotency key, what actually happened."""
        require_role(session, Role.FINANCE_APPROVER, Role.OWNER)
        with self._lock:
            acct = self._account_for_refund(session, refund_id)
            if derive_status(acct.refunds[refund_id]) is not RefundStatus.UNKNOWN:
                raise RefundStateError("only UNKNOWN refunds can be resolved", code="REFUND_NOT_UNKNOWN")
        try:
            outcome = gateway.lookup(refund_id)
        except Exception:  # noqa: BLE001 - still no authoritative answer
            return RefundStatus.UNKNOWN
        if outcome is GatewayOutcome.NOT_FOUND:
            # Absence right after a timeout is not proof of failure (eventual
            # consistency). Stay UNKNOWN and keep holding; escalate to a human.
            return RefundStatus.UNKNOWN
        return self._apply_outcome(acct, refund_id, outcome, source="lookup")

    def in_flight(self, session: ServerSession, older_than: timedelta) -> list[str]:
        """Refunds stuck IN_FLIGHT (e.g. process died mid-call) for the session's shop."""
        cutoff = self._clock.now() - older_than
        with self._lock:
            out = []
            for (t, sh, _), acct in self._orders.items():
                if (t, sh) != (session.tenant_id, session.shop_id):
                    continue
                for rid, evs in acct.refunds.items():
                    if derive_status(evs) is RefundStatus.IN_FLIGHT and evs[-1].at <= cutoff:
                        out.append(rid)
            return sorted(out)

    @audited("ledger.recover_in_flight")
    def recover_in_flight(self, session: ServerSession, refund_id: str, gateway: RefundGateway, older_than: timedelta) -> RefundStatus:
        """Move a stale IN_FLIGHT refund to UNKNOWN, then ask the gateway by the same key.

        Never re-sends the refund. A fresh IN_FLIGHT (younger than ``older_than``)
        may still be in a live call and is left alone.
        """
        require_role(session, Role.FINANCE_APPROVER, Role.OWNER)
        with self._lock:
            acct = self._account_for_refund(session, refund_id)
            evs = acct.refunds[refund_id]
            if derive_status(evs) is not RefundStatus.IN_FLIGHT:
                raise RefundStateError("refund is not IN_FLIGHT", code="REFUND_NOT_IN_FLIGHT")
            if evs[-1].at > self._clock.now() - older_than:
                raise RefundStateError("IN_FLIGHT too recent to recover", code="REFUND_IN_FLIGHT_FRESH")
            self._append(acct, refund_id, EventType.TIMED_OUT, detail="recovered: no outcome recorded")
        try:
            outcome = gateway.lookup(refund_id)
        except Exception:  # noqa: BLE001
            return RefundStatus.UNKNOWN
        if outcome is GatewayOutcome.NOT_FOUND:
            return RefundStatus.UNKNOWN
        return self._apply_outcome(acct, refund_id, outcome, source="recovery-lookup")

    def captured(self, session: ServerSession, order_id: str) -> Money:
        with self._lock:
            return self._account(session, order_id).captured

    def _apply_outcome(self, acct: OrderAccount, refund_id: str, outcome: GatewayOutcome, source: str) -> RefundStatus:
        with self._lock:
            if outcome is GatewayOutcome.CONFIRMED:
                self._append(acct, refund_id, EventType.CONFIRMED, detail=source)
            elif outcome is GatewayOutcome.FAILED:
                self._append(acct, refund_id, EventType.FAILED, detail=source)
            else:
                self._append(acct, refund_id, EventType.TIMED_OUT, detail=f"{source}: {outcome.value}")
            return derive_status(acct.refunds[refund_id])
