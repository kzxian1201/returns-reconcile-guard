"""T-suite: server-session scope and approval guard.

Every denial asserts: stable error code, unchanged approval state, and exactly
one 'denied' audit entry carrying that code.
"""

import threading
from datetime import timedelta

import pytest

from core.approval import ApprovalState, ApprovalStore
from core.audit import AuditLog
from core.errors import ApprovalError, MoneyError, ScopeViolation
from core.money import Money
from core.session import Role, ScopedRequest, ServerSession, SessionStore
from tests.conftest import make_session
from tests.helpers import denied

pytestmark = pytest.mark.tenancy

PAYLOAD = {"order_id": "o-1", "amount": Money(5000, "MYR"), "reason": "damaged"}
ACTION = "refund.execute"


# ---- session scope -------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"shop_id": "shop-b", "q": "refund"},
        {"shopId": "shop-a"},  # even matching the session is rejected
        {"Shop-ID": "shop-b"},
        {"tenant_id": "t2"},
        {"role": "owner"},
        {"args": {"nested": [{"actor_id": "owner-1"}]}},
    ],
)
def test_t01_caller_supplied_scope_rejected_and_audited(agent, body):
    audit = AuditLog()
    with denied("SCOPE_CALLER_FIELD", exc=ScopeViolation, state=lambda: agent, audit=audit, action="tool.call"):
        ScopedRequest.from_untrusted(agent, body, audit=audit, action="tool.call")


def test_t02_clean_body_keeps_server_scope(agent):
    audit = AuditLog()
    req = ScopedRequest.from_untrusted(agent, {"order_id": "o-1"}, audit=audit)
    assert req.session.shop_id == "shop-a" and audit.entries() == ()


def test_t03_session_store_rejects_unknown_tokens():
    store = SessionStore()
    s = make_session()
    store.issue("tok", s)
    assert store.resolve("tok") is s
    for bad in (None, "", "tok2"):
        with denied("SCOPE_UNAUTHENTICATED", exc=ScopeViolation):
            store.resolve(bad)
    assert store.resolve("tok") is s


def test_t04_session_requires_role_enum():
    with denied("SCOPE_INVALID_SESSION", exc=ScopeViolation):
        ServerSession("t1", "shop-a", "owner", "u")  # type: ignore[arg-type]
    with denied("SCOPE_INVALID_SESSION", exc=ScopeViolation):
        ServerSession("t1", "", Role.OWNER, "u")


# ---- approval guard ------------------------------------------------------


@pytest.fixture
def store(clock):
    return ApprovalStore(clock, AuditLog(clock))


@pytest.fixture
def pending(store, agent):
    return store.create(agent, ACTION, PAYLOAD, timedelta(minutes=30))


def snap(store, approver, approval_id):
    return lambda: (store.get(approver, approval_id), store.pending_count())


def test_t05_separate_approver_happy_path_audited(store, pending, approver):
    done = store.approve(approver, pending.approval_id, ACTION, PAYLOAD)
    assert done.state is ApprovalState.APPROVED and done.decided_by == "fin-1"
    assert [(e.action, e.outcome) for e in store.audit.entries()] == [
        ("approval.create", "allowed"),
        ("approval.approve", "allowed"),
    ]


def test_t06_requester_cannot_self_approve(store, approver):
    req = store.create(approver, ACTION, PAYLOAD, timedelta(minutes=30))
    with denied("APPROVAL_SELF", exc=ApprovalError, state=snap(store, approver, req.approval_id), audit=store.audit, action="approval.approve"):
        store.approve(approver, req.approval_id, ACTION, PAYLOAD)


def test_t07_agent_role_cannot_approve(store, approver):
    req = store.create(make_session(Role.AGENT, "agent-2"), ACTION, PAYLOAD, timedelta(minutes=30))
    with denied("APPROVAL_ROLE_DENIED", exc=ApprovalError, state=snap(store, approver, req.approval_id), audit=store.audit):
        store.approve(make_session(Role.AGENT, "agent-1"), req.approval_id, ACTION, PAYLOAD)


def test_t08_cross_shop_approver_rejected(store, pending, approver, other_shop_approver):
    s = snap(store, approver, pending.approval_id)
    with denied("SCOPE_NOT_FOUND", exc=ScopeViolation, state=s, audit=store.audit, action="approval.approve"):
        store.approve(other_shop_approver, pending.approval_id, ACTION, PAYLOAD)
    with denied("SCOPE_NOT_FOUND", exc=ScopeViolation, state=s, audit=store.audit, action="approval.reject"):
        store.reject(other_shop_approver, pending.approval_id)
    with denied("SCOPE_NOT_FOUND", exc=ScopeViolation, state=s):
        store.get(other_shop_approver, pending.approval_id)


def test_t08b_unknown_approval_id_same_code_as_cross_shop(store, approver):
    with denied("SCOPE_NOT_FOUND", exc=ScopeViolation, state=store.pending_count, audit=store.audit):
        store.approve(approver, "does-not-exist", ACTION, PAYLOAD)


@pytest.mark.parametrize(
    "tampered",
    [
        {**PAYLOAD, "amount": Money(50000, "MYR")},
        {**PAYLOAD, "order_id": "o-2"},
        {**PAYLOAD, "amount": Money(5000, "USD")},
        {**PAYLOAD, "extra": "x"},
    ],
)
def test_t09_payload_tamper_detected(store, pending, approver, tampered):
    with denied("APPROVAL_PAYLOAD_MISMATCH", exc=ApprovalError, state=snap(store, approver, pending.approval_id), audit=store.audit):
        store.approve(approver, pending.approval_id, ACTION, tampered)
    assert store.get(approver, pending.approval_id).state is ApprovalState.PENDING


def test_t09b_float_tamper_rejected_before_compare(store, pending, approver):
    with denied("MONEY_FLOAT", exc=MoneyError, state=snap(store, approver, pending.approval_id), audit=store.audit):
        store.approve(approver, pending.approval_id, ACTION, {**PAYLOAD, "amount": 50.0})


def test_t10_action_mismatch_rejected(store, pending, approver):
    with denied("APPROVAL_ACTION_MISMATCH", exc=ApprovalError, state=snap(store, approver, pending.approval_id), audit=store.audit):
        store.approve(approver, pending.approval_id, "coupon.issue", PAYLOAD)


def test_t11_expired_approval_rejected_and_marked(store, clock, pending, approver):
    clock.advance(minutes=30)
    with denied("APPROVAL_EXPIRED", exc=ApprovalError, audit=store.audit):
        store.approve(approver, pending.approval_id, ACTION, PAYLOAD)
    # Expiry is the one denial that changes state, by design: PENDING -> EXPIRED.
    assert store.get(approver, pending.approval_id).state is ApprovalState.EXPIRED
    with denied("APPROVAL_ALREADY_DECIDED", exc=ApprovalError, state=snap(store, approver, pending.approval_id), audit=store.audit):
        store.approve(approver, pending.approval_id, ACTION, PAYLOAD)


def test_t12_single_transition_only(store, pending, approver, owner):
    store.approve(approver, pending.approval_id, ACTION, PAYLOAD)
    s = snap(store, approver, pending.approval_id)
    with denied("APPROVAL_ALREADY_DECIDED", exc=ApprovalError, state=s, audit=store.audit):
        store.approve(owner, pending.approval_id, ACTION, PAYLOAD)
    with denied("APPROVAL_ALREADY_DECIDED", exc=ApprovalError, state=s, audit=store.audit):
        store.reject(owner, pending.approval_id)
    assert store.get(approver, pending.approval_id).decided_by == "fin-1"


def test_t13_concurrent_approvals_only_one_wins(store, pending):
    approvers = [make_session(Role.FINANCE_APPROVER, f"fin-{i}") for i in range(16)]
    wins, errors = [], []
    barrier = threading.Barrier(len(approvers))

    def go(s):
        barrier.wait()
        try:
            wins.append(store.approve(s, pending.approval_id, ACTION, PAYLOAD))
        except ApprovalError as e:
            errors.append(e)

    threads = [threading.Thread(target=go, args=(s,)) for s in approvers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(wins) == 1 and len(errors) == 15
    assert {e.code for e in errors} == {"APPROVAL_ALREADY_DECIDED"}
    assert store.get(approvers[0], pending.approval_id).decided_by == wins[0].decided_by
    denials = [e for e in store.audit.denials() if e.action == "approval.approve"]
    assert len(denials) == 15


def test_t14_ttl_bounds_and_float_payload(store, agent):
    for ttl in (timedelta(0), timedelta(days=2)):
        with denied("APPROVAL_TTL_INVALID", exc=ApprovalError, state=store.pending_count, audit=store.audit, action="approval.create"):
            store.create(agent, ACTION, PAYLOAD, ttl)
    with denied("MONEY_FLOAT", exc=MoneyError, state=store.pending_count, audit=store.audit):
        store.create(agent, ACTION, {"amount": 50.0}, timedelta(minutes=5))


def test_t15_viewer_cannot_request(store):
    with denied("APPROVAL_ROLE_DENIED", exc=ApprovalError, state=store.pending_count, audit=store.audit):
        store.create(make_session(Role.VIEWER, "v"), ACTION, PAYLOAD, timedelta(minutes=5))
