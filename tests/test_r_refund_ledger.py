"""R-suite: ledger-derived refund status; UNKNOWN holds balance; no double charge."""

import threading
from datetime import datetime, timezone

import pytest

from core.errors import InsufficientRefundableBalance, RefundError, RefundStateError, ScopeViolation
from core.ledger import (
    EventType,
    GatewayOutcome,
    GatewayTimeout,
    LedgerEvent,
    RefundLedger,
    RefundStatus,
    derive_status,
)
from core.money import Money
from core.session import Role
from tests.conftest import make_session
from tests.helpers import denied

pytestmark = pytest.mark.refund

RM = lambda s: Money.parse(s, "MYR")  # noqa: E731


class FakeGateway:
    """Records every charge attempt. `script` drives refund() outcomes."""

    def __init__(self, script=None, lookup_script=None):
        self.script = list(script or [GatewayOutcome.CONFIRMED])
        self.lookup_script = list(lookup_script or [])
        self.charges: list[tuple[str, Money]] = []
        self.settled: dict[str, GatewayOutcome] = {}

    def refund(self, key, order_ref, amount):
        self.charges.append((key, amount))
        step = self.script.pop(0)
        if step == "timeout":
            self.settled[key] = GatewayOutcome.CONFIRMED  # it actually went through
            raise GatewayTimeout()
        self.settled[key] = step
        return step

    def lookup(self, key):
        if self.lookup_script:
            step = self.lookup_script.pop(0)
            if step == "timeout":
                raise GatewayTimeout()
            return step
        return self.settled.get(key, GatewayOutcome.NOT_FOUND)


@pytest.fixture
def ledger(clock):
    lg = RefundLedger(clock)
    lg.open_order("t1", "shop-a", "o-1", RM("100.00"))
    return lg


def frozen(ledger, gw=None):
    """State that a denied operation must not change: ledger snapshot + gateway charges."""
    return lambda: (ledger.snapshot(), len(gw.charges) if gw else None)


def test_r01_happy_path_status_derived_from_events(ledger, agent, approver):
    gw = FakeGateway()
    assert ledger.request(agent, "o-1", "r-1", RM("40.00")) is RefundStatus.PENDING
    assert ledger.submit(approver, "r-1", gw) is RefundStatus.SUCCEEDED
    types = [e.type for e in ledger.events(approver, "r-1")]
    assert types == [EventType.REQUESTED, EventType.SUBMITTED, EventType.CONFIRMED]
    assert ledger.refundable_balance(agent, "o-1") == RM("60.00")
    assert [(e.action, e.outcome) for e in ledger.audit.entries()] == [
        ("ledger.request", "allowed"),
        ("ledger.submit", "allowed"),
    ]


def test_r02_over_refund_rejected(ledger, agent):
    ledger.request(agent, "o-1", "r-1", RM("70.00"))
    with denied("REFUND_OVER_BALANCE", exc=InsufficientRefundableBalance, state=frozen(ledger), audit=ledger.audit, action="ledger.request"):
        ledger.request(agent, "o-1", "r-2", RM("30.01"))
    ledger.request(agent, "o-1", "r-2", RM("30.00"))
    assert ledger.refundable_balance(agent, "o-1") == RM("0.00")


def test_r03_timeout_goes_unknown_and_keeps_holding_balance(ledger, agent, approver):
    gw = FakeGateway(script=["timeout"])
    ledger.request(agent, "o-1", "r-1", RM("80.00"))
    assert ledger.submit(approver, "r-1", gw) is RefundStatus.UNKNOWN
    assert ledger.status(agent, "r-1") is RefundStatus.UNKNOWN
    assert ledger.refundable_balance(agent, "o-1") == RM("20.00")
    with denied("REFUND_OVER_BALANCE", exc=InsufficientRefundableBalance, state=frozen(ledger, gw), audit=ledger.audit):
        ledger.request(agent, "o-1", "r-2", RM("80.00"))


def test_r04_unknown_cannot_be_resubmitted_no_double_charge(ledger, agent, approver):
    gw = FakeGateway(script=["timeout", GatewayOutcome.CONFIRMED])
    ledger.request(agent, "o-1", "r-1", RM("80.00"))
    ledger.submit(approver, "r-1", gw)
    with denied("REFUND_STATE_UNKNOWN", exc=RefundStateError, state=frozen(ledger, gw), audit=ledger.audit, action="ledger.submit"):
        ledger.submit(approver, "r-1", gw)
    assert len(gw.charges) == 1


def test_r05_unknown_resolved_by_lookup_with_same_key(ledger, agent, approver):
    gw = FakeGateway(script=["timeout"])
    ledger.request(agent, "o-1", "r-1", RM("80.00"))
    ledger.submit(approver, "r-1", gw)
    assert ledger.resolve_unknown(approver, "r-1", gw) is RefundStatus.SUCCEEDED
    assert len(gw.charges) == 1
    assert ledger.refundable_balance(agent, "o-1") == RM("20.00")
    with denied("REFUND_NOT_UNKNOWN", exc=RefundStateError, state=frozen(ledger, gw), audit=ledger.audit):
        ledger.resolve_unknown(approver, "r-1", gw)


def test_r06_unknown_resolved_failed_releases_balance(ledger, agent, approver):
    gw = FakeGateway(script=["timeout"], lookup_script=[GatewayOutcome.FAILED])
    ledger.request(agent, "o-1", "r-1", RM("80.00"))
    ledger.submit(approver, "r-1", gw)
    assert ledger.resolve_unknown(approver, "r-1", gw) is RefundStatus.FAILED
    assert ledger.refundable_balance(agent, "o-1") == RM("100.00")


@pytest.mark.parametrize("lookup", [GatewayOutcome.NOT_FOUND, "timeout"])
def test_r07_ambiguous_lookup_stays_unknown_fail_closed(ledger, agent, approver, lookup):
    gw = FakeGateway(script=["timeout"], lookup_script=[lookup])
    ledger.request(agent, "o-1", "r-1", RM("80.00"))
    ledger.submit(approver, "r-1", gw)
    before = frozen(ledger, gw)()
    assert ledger.resolve_unknown(approver, "r-1", gw) is RefundStatus.UNKNOWN
    assert frozen(ledger, gw)() == before
    assert ledger.refundable_balance(agent, "o-1") == RM("20.00")


def test_r08_request_idempotent_on_same_id_and_amount(ledger, agent):
    ledger.request(agent, "o-1", "r-1", RM("10.00"))
    before = ledger.snapshot()
    ledger.request(agent, "o-1", "r-1", RM("10.00"))
    assert ledger.snapshot() == before
    assert ledger.refundable_balance(agent, "o-1") == RM("90.00")
    with denied("REFUND_ID_REUSED", exc=RefundError, state=frozen(ledger), audit=ledger.audit):
        ledger.request(agent, "o-1", "r-1", RM("11.00"))


def test_r09_terminal_states_are_final(ledger, agent, approver):
    gw = FakeGateway()
    ledger.request(agent, "o-1", "r-1", RM("10.00"))
    ledger.submit(approver, "r-1", gw)
    with denied("REFUND_NOT_PENDING", exc=RefundStateError, state=frozen(ledger, gw), audit=ledger.audit, action="ledger.submit"):
        ledger.submit(approver, "r-1", gw)
    with denied("REFUND_NOT_PENDING", exc=RefundStateError, state=frozen(ledger, gw), audit=ledger.audit, action="ledger.cancel"):
        ledger.cancel(approver, "r-1")
    assert len(gw.charges) == 1


def test_r10_illegal_histories_rejected_by_replay():
    t = datetime(2026, 1, 1, tzinfo=timezone.utc)
    ev = lambda i, ty: LedgerEvent(i, "r", ty, t)  # noqa: E731
    with denied("REFUND_ILLEGAL_TRANSITION", exc=RefundStateError):
        derive_status([ev(1, EventType.REQUESTED), ev(2, EventType.CONFIRMED)])
    with denied("REFUND_ILLEGAL_TRANSITION", exc=RefundStateError):
        derive_status([ev(1, EventType.SUBMITTED)])
    with denied("REFUND_NO_HISTORY", exc=RefundStateError):
        derive_status([])


def test_r11_agent_role_cannot_move_money(ledger, agent):
    gw = FakeGateway()
    ledger.request(agent, "o-1", "r-1", RM("10.00"))
    with denied("SCOPE_ROLE_DENIED", exc=ScopeViolation, state=frozen(ledger, gw), audit=ledger.audit, action="ledger.submit"):
        ledger.submit(agent, "r-1", gw)
    with denied("SCOPE_ROLE_DENIED", exc=ScopeViolation, state=frozen(ledger, gw), audit=ledger.audit):
        ledger.request(make_session(Role.VIEWER, "v"), "o-1", "r-2", RM("1.00"))
    assert gw.charges == []


def test_r12_cross_shop_access_rejected_with_not_found_code(ledger, agent, other_shop_approver):
    gw = FakeGateway()
    ledger.request(agent, "o-1", "r-1", RM("10.00"))
    st = frozen(ledger, gw)
    with denied("SCOPE_NOT_FOUND", exc=ScopeViolation, state=st, audit=ledger.audit):
        ledger.submit(other_shop_approver, "r-1", gw)
    with denied("SCOPE_NOT_FOUND", exc=ScopeViolation, state=st):
        ledger.refundable_balance(other_shop_approver, "o-1")
    with denied("SCOPE_NOT_FOUND", exc=ScopeViolation, state=st, audit=ledger.audit):
        ledger.request(make_session(Role.AGENT, "a", shop="shop-b"), "o-1", "r-9", RM("1.00"))
    # Missing order in own shop gives the identical code (no existence oracle).
    with denied("SCOPE_NOT_FOUND", exc=ScopeViolation, state=st, audit=ledger.audit):
        ledger.request(agent, "o-missing", "r-10", RM("1.00"))


@pytest.mark.parametrize(
    "refund_id,amount,code",
    [
        ("r-1", Money.parse("10.00", "USD"), "REFUND_CURRENCY_MISMATCH"),
        ("r-2", RM("0.00"), "REFUND_INVALID_AMOUNT"),
        ("r-3", RM("-1.00"), "REFUND_INVALID_AMOUNT"),
    ],
)
def test_r13_currency_and_sign_guards(ledger, agent, refund_id, amount, code):
    with denied(code, exc=RefundError, state=frozen(ledger), audit=ledger.audit):
        ledger.request(agent, "o-1", refund_id, amount)


def test_r14_concurrent_requests_never_overspend(ledger):
    agents = [make_session(Role.AGENT, f"a{i}") for i in range(20)]
    ok, rejected = [], []
    barrier = threading.Barrier(len(agents))

    def go(i, s):
        barrier.wait()
        try:
            ledger.request(s, "o-1", f"r-{i}", RM("15.00"))
            ok.append(i)
        except InsufficientRefundableBalance as e:
            rejected.append(e.code)

    threads = [threading.Thread(target=go, args=(i, s)) for i, s in enumerate(agents)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ok) == 6 and len(rejected) == 14
    assert set(rejected) == {"REFUND_OVER_BALANCE"}
    assert ledger.refundable_balance(agents[0], "o-1") == RM("10.00")
    assert len(ledger.snapshot()["statuses"]) == 6
    assert len(ledger.audit.denials()) == 14


def test_r15_concurrent_submit_same_refund_charges_once(ledger, agent):
    ledger.request(agent, "o-1", "r-1", RM("10.00"))
    gw = FakeGateway(script=[GatewayOutcome.CONFIRMED] * 10)
    approvers = [make_session(Role.FINANCE_APPROVER, f"f{i}") for i in range(10)]
    errs = []
    barrier = threading.Barrier(len(approvers))

    def go(s):
        barrier.wait()
        try:
            ledger.submit(s, "r-1", gw)
        except RefundStateError as e:
            errs.append(e.code)

    threads = [threading.Thread(target=go, args=(s,)) for s in approvers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(gw.charges) == 1 and len(errs) == 9
    assert set(errs) == {"REFUND_NOT_PENDING"}
    assert ledger.status(agent, "r-1") is RefundStatus.SUCCEEDED


def test_r16_pending_can_be_cancelled_releasing_balance(ledger, agent):
    ledger.request(agent, "o-1", "r-1", RM("50.00"))
    ledger.cancel(agent, "r-1")
    assert ledger.status(agent, "r-1") is RefundStatus.CANCELLED
    assert ledger.refundable_balance(agent, "o-1") == RM("100.00")


def test_r17_ledger_audit_actions_are_namespaced_apart_from_tools(ledger):
    """Ledger actions are 'ledger.*'; 'refund.submit' only ever names a nonexistent assistant tool."""
    ledger.request(make_session(), "o-1", "r-ns", RM("1.00"))
    ledger.submit(make_session(Role.FINANCE_APPROVER, "fin-1"), "r-ns", FakeGateway())
    actions = {e.action for e in ledger.audit.entries()}
    assert {"ledger.request", "ledger.submit"} <= actions
    assert not any(a.startswith("refund.") for a in actions)
