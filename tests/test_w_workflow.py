"""W-suite: draft-only workflow (agent drafts -> separate approver decides -> execution)."""

import threading
from datetime import timedelta

import pytest

from core.approval import ApprovalState
from core.errors import ApprovalError, RefundError, ScopeViolation
from core.ledger import RefundStatus
from core.money import Money
from core.session import Role, ServerSession
from core.workflow import CouponStatus
from runtime.faults import make_env
from tests.helpers import denied

pytestmark = pytest.mark.workflow

RM = lambda minor: Money(minor, "MYR")  # noqa: E731


def S(role, actor, shop="shop-a"):
    return ServerSession("t1", shop, role, actor)


@pytest.fixture
def env():
    return make_env()


def frozen(env):
    return lambda: (env.ledger.snapshot(), env.approvals.pending_count(), len(env.gateway.charges), list(env.issuer.issued))


def test_w01_happy_path_refund(env):
    d = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "damaged")
    assert env.balance("o-1") == 6000 and env.gateway.charges == []  # reserved, not moved
    dec = env.workflow.approve(env.finance, d.approval_id, d.payload_hash)
    assert dec.state is ApprovalState.APPROVED and dec.refund_status is RefundStatus.SUCCEEDED
    assert env.gateway.charges == [("r-1", 4000)]


def test_w02_agent_cannot_approve_or_reject(env):
    d = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "damaged")
    with denied("SCOPE_ROLE_DENIED", exc=ScopeViolation, state=frozen(env), audit=env.audit, action="workflow.approve"):
        env.workflow.approve(env.agent, d.approval_id, d.payload_hash)
    with denied("SCOPE_ROLE_DENIED", exc=ScopeViolation, state=frozen(env), audit=env.audit, action="workflow.reject"):
        env.workflow.reject(env.agent, d.approval_id)


def test_w03_drafter_cannot_approve_own_draft_even_as_owner(env):
    owner = S(Role.OWNER, "owner-1")
    d = env.workflow.draft_refund(owner, "o-1", "r-1", RM(4000), "goodwill")
    with denied("APPROVAL_SELF", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.approve"):
        env.workflow.approve(owner, d.approval_id, d.payload_hash)
    # a different approver can
    assert env.workflow.approve(env.finance, d.approval_id, d.payload_hash).refund_status is RefundStatus.SUCCEEDED


def test_w04_owner_may_approve_staff_draft(env):
    d = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(1000), "late")
    assert env.workflow.approve(S(Role.OWNER, "owner-1"), d.approval_id, d.payload_hash).state is ApprovalState.APPROVED


def test_w05_approver_must_approve_the_hash_they_saw(env):
    d = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "damaged")
    with denied("APPROVAL_PAYLOAD_MISMATCH", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.approve"):
        env.workflow.approve(env.finance, d.approval_id, "0" * 64)


def test_w06_reject_releases_reserved_balance(env):
    d = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "damaged")
    assert env.workflow.reject(env.finance, d.approval_id).state is ApprovalState.REJECTED
    assert env.balance("o-1") == 10000 and env.ledger.status(env.finance, "r-1") is RefundStatus.CANCELLED
    with denied("APPROVAL_ALREADY_DECIDED", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.approve"):
        env.workflow.approve(S(Role.OWNER, "owner-1"), d.approval_id, d.payload_hash)
    assert env.gateway.charges == []


def test_w07_expiry_releases_balance_and_blocks_execution(env):
    d = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "damaged")
    env.clock.advance(hours=5)
    with denied("APPROVAL_EXPIRED", exc=ApprovalError, audit=env.audit, action="workflow.approve", compensations=("refund.cancel",)):
        env.workflow.approve(env.finance, d.approval_id, d.payload_hash)
    assert env.balance("o-1") == 10000 and env.gateway.charges == []


def test_w08_draft_is_idempotent_and_id_reuse_rejected(env):
    a = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "damaged")
    b = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "damaged")
    assert a == b and env.balance("o-1") == 6000 and env.approvals.pending_count() == 1
    with denied("DRAFT_ID_REUSED", exc=RefundError, state=frozen(env), audit=env.audit, action="workflow.draft_refund"):
        env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4500), "damaged")


def test_w09_over_balance_draft_rejected_without_approval(env):
    with denied("REFUND_OVER_BALANCE", exc=RefundError, state=frozen(env), audit=env.audit, action="workflow.draft_refund"):
        env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(10001), "too much")


def test_w10_failed_approval_creation_releases_reservation(env, monkeypatch):
    def boom(*a, **k):
        raise ApprovalError("store down", code="APPROVAL_TTL_INVALID")

    monkeypatch.setattr(env.approvals, "create", boom)
    with denied("APPROVAL_TTL_INVALID", exc=ApprovalError, audit=env.audit, action="workflow.draft_refund",
                compensations=("refund.request", "refund.cancel")):
        env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "damaged")
    assert env.balance("o-1") == 10000  # compensation ran
    assert env.ledger.status(env.finance, "r-1") is RefundStatus.CANCELLED


def test_w11_concurrent_approvers_execute_once(env):
    d = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "damaged")
    approvers = [S(Role.FINANCE_APPROVER, f"fin-{i}") for i in range(12)]
    wins, codes = [], []
    barrier = threading.Barrier(len(approvers))

    def go(s):
        barrier.wait()
        try:
            wins.append(env.workflow.approve(s, d.approval_id, d.payload_hash))
        except ApprovalError as e:
            codes.append(e.code)

    ts = [threading.Thread(target=go, args=(s,)) for s in approvers]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(wins) == 1 and set(codes) == {"APPROVAL_ALREADY_DECIDED"} and len(codes) == 11
    assert len(env.gateway.charges) == 1


def test_w12_cross_shop_approver_cannot_see_or_decide(env):
    d = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "damaged")
    other = S(Role.FINANCE_APPROVER, "fin-x", shop="shop-b")
    with denied("SCOPE_NOT_FOUND", exc=ScopeViolation, state=frozen(env)):
        env.workflow.get_draft(other, d.approval_id)
    with denied("SCOPE_NOT_FOUND", exc=ScopeViolation, state=frozen(env), audit=env.audit, action="workflow.approve"):
        env.workflow.approve(other, d.approval_id, d.payload_hash)


def test_w13_coupon_draft_approve_issue_once(env):
    d = env.workflow.draft_coupon(env.agent, "o-1", "c-1", RM(500), "late delivery")
    assert env.workflow.coupon_status(env.finance, d.approval_id) is CouponStatus.DRAFT and env.issuer.issued == []
    dec = env.workflow.approve(env.finance, d.approval_id, d.payload_hash)
    assert dec.coupon_status is CouponStatus.ISSUED and env.issuer.issued == [("c-1", 500)]
    with denied("APPROVAL_ALREADY_DECIDED", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.approve"):
        env.workflow.approve(S(Role.OWNER, "owner-1"), d.approval_id, d.payload_hash)
    assert env.balance("o-1") == 10000  # coupons never touch refund balance


@pytest.mark.parametrize(
    "value,code",
    [(Money(500, "USD"), "COUPON_CURRENCY_MISMATCH"), (RM(0), "COUPON_INVALID_VALUE"), (RM(10001), "COUPON_INVALID_VALUE")],
)
def test_w14_coupon_value_guards(env, value, code):
    with denied(code, exc=RefundError, state=frozen(env), audit=env.audit, action="workflow.draft_coupon"):
        env.workflow.draft_coupon(env.agent, "o-1", "c-1", value, "x")


def test_w15_coupon_issuer_failure_recorded_not_retried(env, monkeypatch):
    d = env.workflow.draft_coupon(env.agent, "o-1", "c-1", RM(500), "late")
    monkeypatch.setattr(env.issuer, "issue", lambda *a: (_ for _ in ()).throw(ConnectionError()))
    assert env.workflow.approve(env.finance, d.approval_id, d.payload_hash).coupon_status is CouponStatus.FAILED


def test_w16_viewer_cannot_draft(env):
    with denied("SCOPE_ROLE_DENIED", exc=ScopeViolation, state=frozen(env), audit=env.audit, action="workflow.draft_refund"):
        env.workflow.draft_refund(S(Role.VIEWER, "v"), "o-1", "r-1", RM(100), "x")


def test_w17_failed_gateway_refund_releases_balance(env):
    env.gateway.modes = ["fail"]
    d = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "damaged")
    assert env.workflow.approve(env.finance, d.approval_id, d.payload_hash).refund_status is RefundStatus.FAILED
    assert env.balance("o-1") == 10000


def test_w18_recover_in_flight_guards(env):
    d = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "damaged")
    with denied("REFUND_NOT_IN_FLIGHT", audit=env.audit, action="refund.recover_in_flight"):
        env.ledger.recover_in_flight(env.finance, "r-1", env.gateway, timedelta(minutes=10))
    with denied("SCOPE_ROLE_DENIED", audit=env.audit, action="refund.recover_in_flight"):
        env.ledger.recover_in_flight(env.agent, "r-1", env.gateway, timedelta(minutes=10))
    assert d.subject_id == "r-1"
