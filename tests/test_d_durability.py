"""D-suite: end-to-end trace ids and pluggable persistence with restart recovery."""

from datetime import datetime, timedelta, timezone

import pytest

from core.approval import ApprovalStore
from core.audit import AuditLog
from core.clock import FixedClock
from core.errors import GuardError
from core.ledger import GatewayOutcome, GatewayTimeout, RefundLedger, RefundStatus
from core.money import Money
from core.session import Role, ServerSession
from core.storage import MemoryStore, SqliteStore, StoreError, encode
from core.workflow import OwnerOverridePolicy, ReauthService, RefundWorkflow
from packs.my.pii import detectors
from runtime.loop import AgentLoop, Step
from runtime.tools import ToolCall, ToolGateway

pytestmark = pytest.mark.durability

T, SHOP, CUR = "t1", "shop-a", "MYR"
AGENT = ServerSession(T, SHOP, Role.AGENT, "assistant")
FIN = ServerSession(T, SHOP, Role.FINANCE_APPROVER, "fin-1")
OWNER = ServerSession(T, SHOP, Role.OWNER, "owner-1")


class Gateway:
    """mode: confirm | timeout (settles, then raises) | crash (settles, then process 'dies')."""

    def __init__(self, mode="confirm"):
        self.mode, self.charges, self.settled = mode, [], {}

    def refund(self, key, order_ref, amount):
        self.charges.append(key)
        self.settled[key] = GatewayOutcome.CONFIRMED
        if self.mode == "timeout":
            raise GatewayTimeout()
        if self.mode == "crash":
            raise KeyboardInterrupt  # BaseException: simulates the process dying mid-call
        return GatewayOutcome.CONFIRMED

    def lookup(self, key):
        return self.settled.get(key, GatewayOutcome.NOT_FOUND)


class Issuer:
    def issue(self, coupon_id, order_ref, value):
        pass


def build(store, clock, gateway=None):
    audit = AuditLog(clock, store)
    ledger = RefundLedger(clock, audit, store)
    approvals = ApprovalStore(clock, audit, store)
    reauth = ReauthService(clock)
    wf = RefundWorkflow(ledger, approvals, gateway or Gateway(), Issuer(), audit, clock=clock, reauth=reauth,
                        override_ceiling=Money(10000, CUR), store=store)
    return audit, ledger, approvals, wf, reauth


@pytest.fixture
def clock():
    return FixedClock(datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc))


@pytest.fixture
def db(tmp_path):
    return tmp_path / "state.db"


def bal(ledger, order="o-1"):
    return ledger.refundable_balance(FIN, order).minor


# ---- trace ids -----------------------------------------------------------------


class Scripted:
    def __init__(self, steps):
        self.steps = list(steps)

    def next_step(self, transcript):
        return self.steps.pop(0)


def test_d01_one_trace_spans_loop_tool_workflow_ledger_approval_audit(clock):
    audit, ledger, approvals, wf, _ = build(MemoryStore(), clock)
    ledger.open_order(T, SHOP, "o-1", Money(10000, CUR))
    tools = ToolGateway(AGENT, wf, ledger, lambda q: [], audit, CUR)
    draft = ToolCall("refund.draft", {"order_id": "o-1", "refund_id": "r-1", "amount_minor": 4500, "reason": "damaged"})
    res = AgentLoop(Scripted([Step(tool=draft), Step(reply="Drafted; awaiting approval.")]), tools, detectors()).run("x")
    tid = res.trace_id
    assert tid and tid.startswith("tr-")
    actions = [e.action for e in audit.for_trace(tid)]
    for a in ("ledger.request", "approval.create", "workflow.draft_refund"):
        assert a in actions, actions
    aid = res.tool_results[0].value["approval_id"]
    assert approvals.get(FIN, aid).origin_trace_id == tid and wf.get_draft(FIN, aid).origin_trace_id == tid
    # Approver acts later under a different trace, linked back through origin_trace_id.
    from core.trace import trace_scope

    with trace_scope("tr-approver-1"):
        wf.approve(FIN, aid, wf.get_draft(FIN, aid).payload_hash)
    later = [e.action for e in audit.for_trace("tr-approver-1")]
    assert "ledger.submit" in later and "workflow.approve" in later
    assert not set(later) & {"ledger.request", "approval.create"}


def test_d02_explicit_trace_id_is_used_and_validated(clock):
    audit, ledger, _, wf, _ = build(MemoryStore(), clock)
    tools = ToolGateway(AGENT, wf, ledger, lambda q: [], audit, CUR)
    res = AgentLoop(Scripted([Step(reply="hi")]), tools, detectors()).run("x", trace_id="req-42")
    assert res.trace_id == "req-42"
    with pytest.raises(ValueError):
        AgentLoop(Scripted([Step(reply="hi")]), tools, detectors()).run("x", trace_id="bad id with spaces")


def test_d03_entries_outside_a_scope_have_no_trace(clock):
    audit, ledger, *_ = build(MemoryStore(), clock)
    ledger.open_order(T, SHOP, "o-1", Money(100, CUR))
    ledger.request(AGENT, "o-1", "r-1", Money(10, CUR))
    assert all(e.trace_id is None for e in audit.entries())


def test_d04_app_requests_carry_trace_header():
    from app.server import COOKIE, demo_app

    app = demo_app()
    r = app.handle("GET", "/approvals", f"{COOKIE}=finance-a")
    tid = dict(r.headers)["X-Trace-Id"]
    assert tid.startswith("tr-") and "Origin trace" in r.body


# ---- storage encoding ------------------------------------------------------------


@pytest.mark.parametrize("bad", [1.5, {"x": 0.1}, datetime(2026, 1, 1), {"$money": 1}, object()])
def test_d05_store_refuses_floats_naive_times_and_reserved_keys(bad):
    with pytest.raises(StoreError):
        encode({"v": bad})


# ---- restart recovery ----------------------------------------------------------------


def test_d06_unknown_refund_survives_restart_and_is_never_resent(db, clock):
    store = SqliteStore(db)
    audit, ledger, approvals, wf, _ = build(store, clock, Gateway("timeout"))
    ledger.open_order(T, SHOP, "o-1", Money(10000, CUR))
    d = wf.draft_refund(AGENT, "o-1", "r-1", Money(4500, CUR), "damaged")
    assert wf.approve(FIN, d.approval_id, d.payload_hash).refund_status is RefundStatus.UNKNOWN
    n_audit = len(audit.entries())
    store.close()

    gw = Gateway("confirm")
    gw.settled["r-1"] = GatewayOutcome.CONFIRMED  # the timed-out call had actually gone through
    store2 = SqliteStore(db)
    audit2, ledger2, approvals2, wf2, _ = build(store2, clock, gw)
    assert ledger2.status(FIN, "r-1") is RefundStatus.UNKNOWN and bal(ledger2) == 5500
    assert len(audit2.entries()) == n_audit
    with pytest.raises(GuardError) as e:
        wf2.approve(FIN, d.approval_id, d.payload_hash)
    assert e.value.code == "APPROVAL_ALREADY_DECIDED"
    with pytest.raises(GuardError) as e:
        ledger2.submit(FIN, "r-1", gw)
    assert e.value.code == "REFUND_STATE_UNKNOWN"
    assert wf2.resolve_unknown(FIN, d.approval_id) is RefundStatus.SUCCEEDED
    assert gw.charges == []  # resolved by lookup only
    assert audit2.entries()[-1].seq == len(audit2.entries())
    store2.close()


def test_d07_crash_mid_gateway_call_recovers_in_flight_by_lookup(db, clock):
    store = SqliteStore(db)
    _, ledger, _, wf, _ = build(store, clock, Gateway("crash"))
    ledger.open_order(T, SHOP, "o-1", Money(10000, CUR))
    d = wf.draft_refund(AGENT, "o-1", "r-1", Money(4500, CUR), "damaged")
    with pytest.raises(KeyboardInterrupt):
        wf.approve(FIN, d.approval_id, d.payload_hash)
    store.close()

    clock.advance(minutes=30)
    gw = Gateway()
    gw.settled["r-1"] = GatewayOutcome.CONFIRMED
    store2 = SqliteStore(db)
    _, ledger2, *_ = build(store2, clock, gw)
    assert ledger2.status(FIN, "r-1") is RefundStatus.IN_FLIGHT and bal(ledger2) == 5500
    assert ledger2.in_flight(FIN, timedelta(minutes=10)) == ["r-1"]
    assert ledger2.recover_in_flight(FIN, "r-1", gw, timedelta(minutes=10)) is RefundStatus.SUCCEEDED
    assert gw.charges == []
    store2.close()


def test_d08_pending_draft_survives_restart_and_executes_once(db, clock):
    store = SqliteStore(db)
    _, ledger, _, wf, _ = build(store, clock)
    ledger.open_order(T, SHOP, "o-1", Money(10000, CUR))
    d = wf.draft_refund(AGENT, "o-1", "r-1", Money(4500, CUR), "damaged")
    store.close()

    gw = Gateway()
    store2 = SqliteStore(db)
    _, ledger2, approvals2, wf2, _ = build(store2, clock, gw)
    assert approvals2.pending_count() == 1 and bal(ledger2) == 5500
    assert [x.approval_id for x, _ in wf2.pending_drafts(FIN)] == [d.approval_id]
    with pytest.raises(GuardError):  # tampered hash still refused after restart
        wf2.approve(FIN, d.approval_id, "0" * 64)
    assert wf2.approve(FIN, d.approval_id, d.payload_hash).refund_status is RefundStatus.SUCCEEDED
    assert gw.charges == ["r-1"]
    store2.close()

    store3 = SqliteStore(db)
    _, ledger3, _, wf3, _ = build(store3, clock, gw)
    with pytest.raises(GuardError):
        wf3.approve(FIN, d.approval_id, d.payload_hash)
    assert gw.charges == ["r-1"] and ledger3.status(FIN, "r-1") is RefundStatus.SUCCEEDED
    store3.close()


def test_d09_owner_override_policy_and_daily_limit_survive_restart(db, clock):
    store = SqliteStore(db)
    _, ledger, _, wf, reauth = build(store, clock)
    ledger.open_order(T, SHOP, "o-1", Money(10000, CUR))
    wf.configure_owner_override(OWNER, OwnerOverridePolicy(Money(5000, CUR), max_per_day=1))
    d = wf.draft_refund(OWNER, "o-1", "r-1", Money(1000, CUR), "own shop")
    wf.owner_override_approve(OWNER, d.approval_id, d.payload_hash, reauth.issue(OWNER), "single-person shop")
    d2 = wf.draft_refund(OWNER, "o-1", "r-2", Money(1000, CUR), "own shop")
    store.close()

    store2 = SqliteStore(db)
    _, _, _, wf2, reauth2 = build(store2, clock)
    assert wf2.override_policy(OWNER).max_per_day == 1 and len(wf2.override_log(OWNER)) == 1
    with pytest.raises(GuardError) as e:
        wf2.owner_override_approve(OWNER, d2.approval_id, d2.payload_hash, reauth2.issue(OWNER), "again")
    assert e.value.code == "OVERRIDE_RATE_LIMITED"
    store2.close()


def test_d10_second_writer_is_refused(db):
    s1 = SqliteStore(db)
    with pytest.raises(StoreError) as e:
        SqliteStore(db)
    assert e.value.code == "STORE_LOCKED"
    s1.close()
    SqliteStore(db).close()


class FailingStore(MemoryStore):
    def __init__(self):
        super().__init__()
        self.fail = False

    def append(self, stream, record):
        if self.fail:
            raise StoreError("disk full", code="STORE_WRITE_FAILED")
        super().append(stream, record)


def test_d11_failed_write_fails_closed_and_leaves_memory_unchanged(clock):
    store = FailingStore()
    ledger = RefundLedger(clock, AuditLog(clock), store)
    ledger.open_order(T, SHOP, "o-1", Money(10000, CUR))
    store.fail = True
    with pytest.raises(StoreError):
        ledger.request(AGENT, "o-1", "r-1", Money(4500, CUR))
    assert bal(ledger) == 10000
    with pytest.raises(GuardError) as e:
        ledger.status(FIN, "r-1")
    assert e.value.code == "SCOPE_NOT_FOUND"
    store.fail = False
    assert ledger.request(AGENT, "o-1", "r-1", Money(4500, CUR)) is RefundStatus.PENDING  # retry is clean


def test_d12_corrupted_history_refuses_to_load(clock):
    store = MemoryStore()
    ledger = RefundLedger(clock, AuditLog(clock), store)
    ledger.open_order(T, SHOP, "o-1", Money(10000, CUR))
    ledger.request(AGENT, "o-1", "r-1", Money(4500, CUR))
    store.append("ledger", {"kind": "event", "tenant_id": T, "shop_id": SHOP, "order_id": "o-1", "seq": 2, "refund_id": "r-1",
                            "type": "confirmed", "at": clock.now(), "amount": None, "detail": "forged"})
    with pytest.raises(GuardError) as e:
        RefundLedger(clock, AuditLog(clock), store)
    assert e.value.code == "REFUND_ILLEGAL_TRANSITION"
    store.append("ledger", {"kind": "event", "tenant_id": T, "shop_id": SHOP, "order_id": "o-9", "seq": 9, "refund_id": "r-9",
                            "type": "requested", "at": clock.now(), "amount": Money(1, CUR), "detail": ""})
    with pytest.raises(GuardError):
        RefundLedger(clock, AuditLog(clock), store)
