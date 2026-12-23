"""Phase 4 interface stub: draft-only actions + separate-approver execution.

Status: NOT IMPLEMENTED. The ledger (core/ledger.py) and approval guard
(core/approval.py) already enforce the Phase 1 invariants this builds on.
"""

from __future__ import annotations

from core.money import Money
from core.session import ServerSession


def draft_refund(session: ServerSession, order_id: str, amount: Money, reason: str) -> str:
    """Reserve balance + create approval request. Returns approval_id. Never moves money."""
    raise NotImplementedError("Phase 4")


def draft_coupon(session: ServerSession, order_id: str, value: Money, reason: str) -> str:
    raise NotImplementedError("Phase 4")


def execute_approved(session: ServerSession, approval_id: str) -> None:
    """Approver-only; re-verifies payload hash, then calls RefundLedger.submit once."""
    raise NotImplementedError("Phase 4")
