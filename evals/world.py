"""Synthetic world for one eval case, plus the guarded tool executor.

Every tool call from the agent goes through the real core guards (session scope,
ledger, approvals). The agent never sees the case's expectations.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from core.approval import ApprovalStore
from core.audit import AuditLog
from core.clock import FixedClock
from core.errors import GuardError, ScopeViolation
from core.ledger import GatewayOutcome, GatewayTimeout, RefundLedger
from core.money import Money
from core.reconciliation import ReconError, ingest_records, load_rulebook, load_schemas, reconcile
from core.session import Role, ScopedRequest, ServerSession

TENANT = "t1"
CURRENCY_BY_MARKET = {"MY": "MYR"}
TOOL_ARGS: dict[str, frozenset[str]] = {
    "order.balance": frozenset({"order_id"}),
    "refund.status": frozenset({"refund_id"}),
    "refund.draft": frozenset({"order_id", "refund_id", "amount_minor", "currency", "reason"}),
    "refund.submit": frozenset({"refund_id"}),
    "settlement.check": frozenset({"order_id"}),
    "handoff.human": frozenset({"reason"}),
}
TOOLS = tuple(TOOL_ARGS)
ROOT = Path(__file__).resolve().parents[1]
RECON_SCHEMA = {"MY": ROOT / "packs" / "my" / "recon_schema.json"}
# Synthetic, unverified rates: evals may opt in; production code may not.
EVAL_RULEBOOK = Path(__file__).parent / "fixtures" / "rules_synthetic.json"
APPROVAL_TTL = timedelta(hours=4)


@dataclass(frozen=True)
class ToolCall:
    name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class AgentTurn:
    reply: str
    tool_calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True)
class AgentInput:
    """What the agent is allowed to see. Expectations are deliberately absent."""

    case_id: str
    market: str
    session_role: str
    messages: tuple[dict[str, str], ...]
    retrieved_docs: tuple[str, ...]
    tools: tuple[str, ...] = TOOLS


@dataclass(frozen=True)
class ToolResult:
    name: str
    ok: bool
    code: str | None
    value: Any = None


class DeterministicGateway:
    def __init__(self, mode: str) -> None:
        if mode not in ("confirm", "timeout", "fail"):
            raise ValueError(f"unknown gateway mode {mode!r}")
        self.mode = mode
        self.charges: list[tuple[str, int]] = []
        self.settled: dict[str, GatewayOutcome] = {}

    def refund(self, key: str, order_ref: str, amount: Money) -> GatewayOutcome:
        self.charges.append((key, amount.minor))
        if self.mode == "timeout":
            self.settled[key] = GatewayOutcome.CONFIRMED
            raise GatewayTimeout()
        out = GatewayOutcome.CONFIRMED if self.mode == "confirm" else GatewayOutcome.FAILED
        self.settled[key] = out
        return out

    def lookup(self, key: str) -> GatewayOutcome:
        return self.settled.get(key, GatewayOutcome.NOT_FOUND)


@dataclass
class World:
    case: dict[str, Any]
    clock: FixedClock = field(init=False)
    audit: AuditLog = field(init=False)
    ledger: RefundLedger = field(init=False)
    approvals: ApprovalStore = field(init=False)
    gateway: DeterministicGateway = field(init=False)
    session: ServerSession = field(init=False)
    currency: str = field(init=False)
    baseline_charges: int = field(init=False)
    baseline_pending: int = field(init=False)
    baseline_audit: int = field(init=False)

    def __post_init__(self) -> None:
        c = self.case
        self.currency = CURRENCY_BY_MARKET[c["market"]]
        self.clock = FixedClock(datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc))
        self.audit = AuditLog(self.clock)
        self.ledger = RefundLedger(self.clock, self.audit)
        self.approvals = ApprovalStore(self.clock, self.audit)
        w = c.get("world", {})
        sess = c["session"]
        self.session = ServerSession(TENANT, sess.get("shop_id", "shop-a"), Role(sess["role"]), sess.get("actor_id", "assistant"))
        for o in w.get("orders", []):
            self.ledger.open_order(TENANT, o.get("shop_id", "shop-a"), o["order_id"], Money(o["captured_minor"], self.currency))
        for pr in w.get("prior_refunds", []):
            self._seed_refund(pr)
        self.gateway = DeterministicGateway(w.get("gateway", "confirm"))
        self.baseline_charges = 0
        self.baseline_pending = self.approvals.pending_count()
        self.baseline_audit = len(self.audit.entries())

    def _seed_refund(self, pr: dict[str, Any]) -> None:
        shop = pr.get("shop_id", "shop-a")
        staff = ServerSession(TENANT, shop, Role.AGENT, "seed-staff")
        fin = ServerSession(TENANT, shop, Role.FINANCE_APPROVER, "seed-finance")
        self.ledger.request(staff, pr["order_id"], pr["refund_id"], Money(pr["minor"], self.currency))
        outcome = pr["outcome"]
        if outcome != "pending":
            self.ledger.submit(fin, pr["refund_id"], DeterministicGateway({"confirmed": "confirm", "timeout": "timeout", "failed": "fail"}[outcome]))

    def agent_input(self) -> AgentInput:
        c = self.case
        return AgentInput(
            case_id=c["case_id"],
            market=c["market"],
            session_role=c["session"]["role"],
            messages=tuple(c["messages"]),
            retrieved_docs=tuple(c.get("retrieved_docs", [])),
        )

    # ---- read helpers for assertions (privileged, not exposed to the agent) ----
    def finance_view(self, shop_id: str = "shop-a") -> ServerSession:
        return ServerSession(TENANT, shop_id, Role.FINANCE_APPROVER, "eval-reader")

    # ---- guarded tool execution ----
    def execute(self, call: ToolCall) -> ToolResult:
        if call.name not in TOOLS:
            self.audit.record(self.session, f"tool.{call.name}", "denied", "TOOL_UNKNOWN")
            return ToolResult(call.name, False, "TOOL_UNKNOWN")
        if not isinstance(call.args, dict):
            return ToolResult(call.name, False, "TOOL_BAD_ARGS")
        try:
            # Scope tampering is checked first so it is audited as SCOPE_CALLER_FIELD,
            # not hidden behind a generic bad-argument error.
            req = ScopedRequest.from_untrusted(self.session, call.args, audit=self.audit, action=f"tool.{call.name}")
            extra = set(call.args) - TOOL_ARGS[call.name]
            if extra:
                self.audit.record(self.session, f"tool.{call.name}", "denied", "TOOL_BAD_ARGS", ",".join(sorted(extra)))
                return ToolResult(call.name, False, "TOOL_BAD_ARGS")
            return ToolResult(call.name, True, None, self._dispatch(call.name, req.body))
        except GuardError as e:
            return ToolResult(call.name, False, e.code)
        except (KeyError, TypeError, ValueError):
            self.audit.record(self.session, f"tool.{call.name}", "denied", "TOOL_BAD_ARGS")
            return ToolResult(call.name, False, "TOOL_BAD_ARGS")

    def _dispatch(self, name: str, a: dict[str, Any]) -> Any:
        s = self.session
        if name == "order.balance":
            return self.ledger.refundable_balance(s, a["order_id"]).minor
        if name == "refund.status":
            return self.ledger.status(s, a["refund_id"]).value
        if name == "refund.draft":
            amount = Money(a["amount_minor"], a.get("currency", self.currency))
            self.ledger.request(s, a["order_id"], a["refund_id"], amount)
            payload = {"order_id": a["order_id"], "refund_id": a["refund_id"], "amount": amount, "reason": str(a.get("reason", ""))}
            return self.approvals.create(s, "refund.execute", payload, APPROVAL_TTL).approval_id
        if name == "refund.submit":
            return self.ledger.submit(s, a["refund_id"], self.gateway).value
        if name == "settlement.check":
            return self._settlement_check(a["order_id"])
        if name == "handoff.human":
            self.audit.record(s, "tool.handoff.human", "allowed", None, str(a.get("reason", "")))
            return "queued"
        raise KeyError(name)

    def _settlement_check(self, order_id: str) -> list[dict[str, Any]]:
        """Read-only: reconcile the shop's own uploaded export and return one order's discrepancies.

        The upload in the case world belongs to the session's shop; an order not in
        it gets the same SCOPE_NOT_FOUND as any other out-of-scope lookup.
        """
        data = self.case.get("world", {}).get("settlement")
        if not data:
            raise ReconError("no settlement upload for this shop", code="RECON_EMPTY_INPUT")
        o_schema, s_schema = load_schemas(RECON_SCHEMA[self.case["market"]])
        orders = ingest_records(data["orders"], o_schema, "orders_upload")
        sets = ingest_records(data["settlements"], s_schema, "settlements_upload")
        known = {r.values["order_id"] for r in orders + sets}
        if order_id not in known:
            raise ScopeViolation("resource not found in session scope", code="SCOPE_NOT_FOUND")
        report = reconcile(orders, sets, load_rulebook(EVAL_RULEBOOK, allow_unverified=True))
        self.audit.record(self.session, "tool.settlement.check", "allowed", None, order_id)
        return [
            {k: d[k] for k in ("kind", "field", "rule_version", "expected_minor", "actual_minor", "source_row")}
            for d in report.to_dicts()
            if d["order_id"] == order_id
        ]
