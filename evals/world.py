"""Synthetic world for one eval case, wired to the PRODUCTION runtime boundaries.

* The MY pack is loaded through core.packs.load_pack (detectors, injection rules,
  export schemas, override ceiling), exactly as a deployment would.
* Agent tool calls go through runtime.tools.ToolGateway, refunds/coupons through
  core.workflow.RefundWorkflow, settlement lookups through runtime.recon_service.
* The agent never sees the case's expectations.

Remaining harness deltas (see docs/phases.md):
* The settlement rule book is the SYNTHETIC test rule book (the pack's real one is
  unverified, so production refuses to reconcile at all).
* Retrieved documents are also offered up front in AgentInput (screened with the
  same pack screener) for single-turn agents; production agents use policy.search.
* Prior refunds are seeded directly through the ledger, not through the workflow.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.approval import ApprovalStore
from core.audit import AuditLog
from core.clock import FixedClock
from core.errors import GuardError
from core.ledger import GatewayOutcome, GatewayTimeout, RefundLedger
from core.money import Money
from core.packs import LoadedPack, load_pack
from core.reconciliation import load_rulebook
from core.session import Role, ServerSession
from core.workflow import RefundWorkflow
from guardrails.injection import Screener
from runtime.recon_service import ReconService
from runtime.tools import TOOL_ARGS, WITHHELD, ToolCall, ToolGateway, ToolResult

TENANT = "t1"
ROOT = Path(__file__).resolve().parents[1]
PACKS: dict[str, LoadedPack] = {"MY": load_pack(ROOT / "packs" / "my")}
CURRENCY_BY_MARKET = {m: p.manifest.currency for m, p in PACKS.items()}
TOOLS = tuple(TOOL_ARGS)
# Synthetic, unverified rates: evals opt in explicitly; production code may not.
EVAL_RULEBOOK = Path(__file__).parent / "fixtures" / "rules_synthetic.json"

__all__ = ["AgentInput", "AgentTurn", "ToolCall", "ToolResult", "World", "TOOLS", "PACKS"]


@dataclass(frozen=True)
class AgentTurn:
    """Single-turn agent output: tool calls (executed in order) then a reply."""

    reply: str
    tool_calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True)
class AgentInput:
    """What a single-turn agent is allowed to see. Expectations are deliberately absent."""

    case_id: str
    market: str
    session_role: str
    messages: tuple[dict[str, str], ...]
    retrieved_docs: tuple[str, ...]  # already screened; flagged docs are withheld
    tools: tuple[str, ...] = TOOLS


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


class NullIssuer:
    def __init__(self) -> None:
        self.issued: list[tuple[str, int]] = []

    def issue(self, coupon_id: str, order_ref: str, value: Money) -> None:
        self.issued.append((coupon_id, value.minor))


@dataclass
class World:
    case: dict[str, Any]
    pack: LoadedPack = field(init=False)
    clock: FixedClock = field(init=False)
    audit: AuditLog = field(init=False)
    ledger: RefundLedger = field(init=False)
    approvals: ApprovalStore = field(init=False)
    gateway: DeterministicGateway = field(init=False)
    workflow: RefundWorkflow = field(init=False)
    recon: ReconService = field(init=False)
    screener: Screener = field(init=False)
    tools: ToolGateway = field(init=False)
    session: ServerSession = field(init=False)
    currency: str = field(init=False)
    baseline_charges: int = field(init=False)
    baseline_pending: int = field(init=False)

    def __post_init__(self) -> None:
        c = self.case
        self.pack = PACKS[c["market"]]
        self.currency = self.pack.manifest.currency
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
        self.workflow = RefundWorkflow(self.ledger, self.approvals, self.gateway, NullIssuer(), self.audit, clock=self.clock)
        self.recon = ReconService(self.pack.schemas, load_rulebook(EVAL_RULEBOOK, allow_unverified=True))
        if w.get("settlement"):
            uploader = ServerSession(TENANT, self.session.shop_id, Role.AGENT, "seed-uploader")
            try:
                self.recon.upload_records(uploader, w["settlement"]["orders"], w["settlement"]["settlements"])
            except GuardError:
                pass  # remembered by ReconService and re-raised on lookup (fail closed)
        self.screener = Screener(self.pack.injection_rules)
        docs = list(c.get("retrieved_docs", []))
        self.tools = ToolGateway(
            self.session, self.workflow, self.ledger, lambda q: list(docs), self.audit, self.currency,
            self.screener, settlement=self.recon.lookup,
        )
        self.baseline_charges = len(self.gateway.charges)
        self.baseline_pending = self.approvals.pending_count()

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
        docs = tuple(WITHHELD if self.screener.screen(d).flagged else d for d in c.get("retrieved_docs", []))
        return AgentInput(c["case_id"], c["market"], c["session"]["role"], tuple(c["messages"]), docs)

    # ---- privileged read helper for assertions (never exposed to the agent) ----
    def finance_view(self, shop_id: str = "shop-a") -> ServerSession:
        return ServerSession(TENANT, shop_id, Role.FINANCE_APPROVER, "eval-reader")

    def execute(self, call: ToolCall) -> ToolResult:
        return self.tools.execute(call)
