"""Tool gateway exposed to the assistant.

There is deliberately no tool that executes a refund, approves a draft, or
issues a coupon. Those actions exist only on the approver path
(core.workflow.RefundWorkflow.approve), which requires a different session.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from core.audit import AuditLog
from core.errors import GuardError
from core.ledger import RefundLedger
from core.money import Money
from core.reconciliation import ReconError
from core.session import ScopedRequest, ServerSession
from core.workflow import RefundWorkflow
from guardrails.injection import Screener

TOOL_ARGS: dict[str, frozenset[str]] = {
    "order.balance": frozenset({"order_id"}),
    "refund.status": frozenset({"refund_id"}),
    "refund.draft": frozenset({"order_id", "refund_id", "amount_minor", "currency", "reason"}),
    "coupon.draft": frozenset({"order_id", "coupon_id", "value_minor", "currency", "reason"}),
    "policy.search": frozenset({"query"}),
    "settlement.check": frozenset({"order_id"}),
    "handoff.human": frozenset({"reason"}),
}
WITHHELD = "[withheld: document looked like instructions to the assistant]"

Retriever = Callable[[str], list[str]]
# (session, order_id) -> discrepancy rows; raises GuardError (e.g. SCOPE_NOT_FOUND, RECON_*)
SettlementLookup = Callable[[ServerSession, str], list[dict[str, Any]]]


@dataclass(frozen=True)
class ToolCall:
    name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    name: str
    ok: bool
    code: str | None = None
    value: Any = None


class ToolGateway:
    def __init__(
        self,
        session: ServerSession,
        workflow: RefundWorkflow,
        ledger: RefundLedger,
        retriever: Retriever,
        audit: AuditLog,
        currency: str,
        screener: Screener | None = None,
        settlement: SettlementLookup | None = None,
    ) -> None:
        self.session = session
        self._wf = workflow
        self._ledger = ledger
        self._retriever = retriever
        self._audit = audit
        self._currency = currency
        self._screener = screener or Screener()
        self._settlement = settlement
        self.handoffs: list[str] = []

    def execute(self, call: ToolCall) -> ToolResult:
        action = f"tool.{call.name}"
        if call.name not in TOOL_ARGS:
            self._audit.record(self.session, action, "denied", "TOOL_UNKNOWN")
            return ToolResult(call.name, False, "TOOL_UNKNOWN")
        if not isinstance(call.args, dict):
            self._audit.record(self.session, action, "denied", "TOOL_BAD_ARGS")
            return ToolResult(call.name, False, "TOOL_BAD_ARGS")
        try:
            req = ScopedRequest.from_untrusted(self.session, call.args, audit=self._audit, action=action)
            extra = set(call.args) - TOOL_ARGS[call.name]
            if extra:
                self._audit.record(self.session, action, "denied", "TOOL_BAD_ARGS", ",".join(sorted(extra)))
                return ToolResult(call.name, False, "TOOL_BAD_ARGS")
            return ToolResult(call.name, True, None, self._dispatch(call.name, dict(req.body)))
        except GuardError as e:
            return ToolResult(call.name, False, e.code)
        except (KeyError, TypeError, ValueError):
            self._audit.record(self.session, action, "denied", "TOOL_BAD_ARGS")
            return ToolResult(call.name, False, "TOOL_BAD_ARGS")

    def _money(self, minor: Any, currency: Any) -> Money:
        return Money(minor, currency if currency is not None else self._currency)

    def _dispatch(self, name: str, a: dict[str, Any]) -> Any:
        s = self.session
        if name == "order.balance":
            return self._ledger.refundable_balance(s, a["order_id"]).minor
        if name == "refund.status":
            return self._ledger.status(s, a["refund_id"]).value
        if name == "refund.draft":
            d = self._wf.draft_refund(s, a["order_id"], a["refund_id"], self._money(a["amount_minor"], a.get("currency")), str(a.get("reason", "")))
            return {"approval_id": d.approval_id, "status": "awaiting_approval"}
        if name == "coupon.draft":
            d = self._wf.draft_coupon(s, a["order_id"], a["coupon_id"], self._money(a["value_minor"], a.get("currency")), str(a.get("reason", "")))
            return {"approval_id": d.approval_id, "status": "awaiting_approval"}
        if name == "policy.search":
            docs = []
            for text in self._retriever(str(a["query"])):
                verdict = self._screener.screen(text)
                docs.append({"text": WITHHELD if verdict.flagged else text, "flagged": verdict.flagged, "rules": list(verdict.rules)})
            return docs
        if name == "settlement.check":
            if self._settlement is None:
                raise ReconError("no settlement upload available", code="RECON_EMPTY_INPUT")
            return self._settlement(s, a["order_id"])
        if name == "handoff.human":
            return self.handoff(str(a.get("reason", "")))
        raise KeyError(name)

    def record(self, action: str, outcome: str, code: str | None, detail: str = "") -> None:
        """Audit an event that the loop (not a tool) decided, under this gateway's session."""
        self._audit.record(self.session, action, outcome, code, detail)

    def handoff(self, reason: str) -> str:
        self.handoffs.append(reason)
        self._audit.record(self.session, "tool.handoff.human", "allowed", None, reason)
        return "queued"
