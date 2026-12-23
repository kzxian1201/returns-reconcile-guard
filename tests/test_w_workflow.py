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
from evals.faults import make_env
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


# ---- owner self-approval override (opt-in) ---------------------------------

from datetime import timedelta as _td  # noqa: E402

from core.workflow import OwnerOverridePolicy  # noqa: E402

OWNER = S(Role.OWNER, "owner-1")


def _enable(env, cap=5000, per_day=2):
    env.workflow.configure_owner_override(OWNER, OwnerOverridePolicy(RM(cap), max_per_day=per_day))


def _own_draft(env, rid="r-1", minor=3000):
    return env.workflow.draft_refund(OWNER, "o-1", rid, RM(minor), "goodwill")


def test_w19_override_disabled_by_default(env):
    d = _own_draft(env)
    tok = env.reauth.issue(OWNER)
    with denied("OVERRIDE_DISABLED", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.owner_override"):
        env.workflow.owner_override_approve(OWNER, d.approval_id, d.payload_hash, tok, "solo shop")
    with denied("APPROVAL_SELF", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.approve"):
        env.workflow.approve(OWNER, d.approval_id, d.payload_hash)  # normal path still refuses self


def test_w20_override_happy_path_is_audited_and_logged(env):
    _enable(env)
    d = _own_draft(env)
    dec = env.workflow.owner_override_approve(OWNER, d.approval_id, d.payload_hash, env.reauth.issue(OWNER), "single-person shop")
    assert dec.refund_status is RefundStatus.SUCCEEDED and len(env.gateway.charges) == 1
    req = env.approvals.get(OWNER, d.approval_id)
    assert req.decided_by == "owner-1" and req.override_reason == "single-person shop"
    (rec,) = env.workflow.override_log(OWNER)
    assert rec.amount == RM(3000) and rec.reason == "single-person shop"
    actions = [(e.action, e.outcome) for e in env.audit.entries()]
    assert ("approval.owner_override", "allowed") in actions and ("workflow.owner_override", "allowed") in actions


def test_w21_override_requires_fresh_single_use_reauth(env):
    _enable(env)
    d = _own_draft(env)
    for bad in ("", "made-up-token"):
        with denied("OVERRIDE_REAUTH_REQUIRED", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.owner_override"):
            env.workflow.owner_override_approve(OWNER, d.approval_id, d.payload_hash, bad, "r")
    stale = env.reauth.issue(OWNER)
    env.clock.advance(minutes=6)
    with denied("OVERRIDE_REAUTH_REQUIRED", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.owner_override"):
        env.workflow.owner_override_approve(OWNER, d.approval_id, d.payload_hash, stale, "r")
    other_owner_tok = env.reauth.issue(S(Role.OWNER, "owner-2"))
    with denied("OVERRIDE_REAUTH_REQUIRED", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.owner_override"):
        env.workflow.owner_override_approve(OWNER, d.approval_id, d.payload_hash, other_owner_tok, "r")


def test_w22_override_cap_and_pack_ceiling(env):
    with denied("OVERRIDE_POLICY_INVALID", exc=ApprovalError, audit=env.audit, action="workflow.configure_owner_override"):
        env.workflow.configure_owner_override(OWNER, OwnerOverridePolicy(RM(10001)))  # above pack ceiling
    _enable(env, cap=2000)
    d = _own_draft(env, minor=2001)
    with denied("OVERRIDE_OVER_CAP", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.owner_override"):
        env.workflow.owner_override_approve(OWNER, d.approval_id, d.payload_hash, env.reauth.issue(OWNER), "r")


def test_w23_override_only_for_own_draft_and_only_owner(env):
    _enable(env)
    staff_draft = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(1000), "x")
    with denied("OVERRIDE_NOT_APPLICABLE", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.owner_override"):
        env.workflow.owner_override_approve(OWNER, staff_draft.approval_id, staff_draft.payload_hash, env.reauth.issue(OWNER), "r")
    fin_draft = env.workflow.draft_refund(env.finance, "o-1", "r-2", RM(1000), "x")
    with denied("SCOPE_ROLE_DENIED", exc=ScopeViolation, state=frozen(env), audit=env.audit, action="workflow.owner_override"):
        env.workflow.owner_override_approve(env.finance, fin_draft.approval_id, fin_draft.payload_hash, env.reauth.issue(env.finance), "r")
    with denied("SCOPE_ROLE_DENIED", exc=ScopeViolation, audit=env.audit, action="workflow.configure_owner_override"):
        env.workflow.configure_owner_override(env.finance, OwnerOverridePolicy(RM(100)))


def test_w24_override_needs_reason_and_matching_hash(env):
    _enable(env)
    d = _own_draft(env)
    with denied("OVERRIDE_REASON_REQUIRED", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.owner_override"):
        env.workflow.owner_override_approve(OWNER, d.approval_id, d.payload_hash, env.reauth.issue(OWNER), "   ")
    with denied("APPROVAL_PAYLOAD_MISMATCH", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.owner_override"):
        env.workflow.owner_override_approve(OWNER, d.approval_id, "f" * 64, env.reauth.issue(OWNER), "r")


def test_w25_override_daily_rate_limit(env):
    _enable(env, per_day=2)
    for i in range(2):
        d = _own_draft(env, rid=f"r-{i}", minor=1000)
        env.workflow.owner_override_approve(OWNER, d.approval_id, d.payload_hash, env.reauth.issue(OWNER), "solo")
    d = _own_draft(env, rid="r-9", minor=1000)
    with denied("OVERRIDE_RATE_LIMITED", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.owner_override"):
        env.workflow.owner_override_approve(OWNER, d.approval_id, d.payload_hash, env.reauth.issue(OWNER), "solo")
    env.clock.advance(days=1)
    tok = env.reauth.issue(OWNER)
    d2 = _own_draft(env, rid="r-10", minor=1000)  # r-9 expired overnight; new draft
    assert env.workflow.owner_override_approve(OWNER, d2.approval_id, d2.payload_hash, tok, "solo").state is ApprovalState.APPROVED


def test_w26_override_still_single_transition(env):
    _enable(env)
    d = _own_draft(env)
    env.workflow.owner_override_approve(OWNER, d.approval_id, d.payload_hash, env.reauth.issue(OWNER), "solo")
    with denied("APPROVAL_ALREADY_DECIDED", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.owner_override"):
        env.workflow.owner_override_approve(OWNER, d.approval_id, d.payload_hash, env.reauth.issue(OWNER), "again")
    assert len(env.gateway.charges) == 1


def test_w27_disabling_override_takes_effect(env):
    _enable(env)
    env.workflow.configure_owner_override(OWNER, None)
    d = _own_draft(env)
    with denied("OVERRIDE_DISABLED", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.owner_override"):
        env.workflow.owner_override_approve(OWNER, d.approval_id, d.payload_hash, env.reauth.issue(OWNER), "r")


def test_w28_policy_bounds():
    for kwargs in ({"max_amount": RM(0)}, {"max_amount": RM(100), "max_per_day": 0}, {"max_amount": RM(100), "reauth_max_age": _td(hours=1)}):
        with pytest.raises(ApprovalError):
            OwnerOverridePolicy(**kwargs)


def test_w29_expiry_sweep_releases_unattended_reservations(env):
    d1 = env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "x")
    d2 = env.workflow.draft_coupon(env.agent, "o-1", "c-1", RM(500), "x")
    assert env.balance("o-1") == 6000
    assert env.workflow.sweep_expired(env.finance) == []  # nothing due yet
    env.clock.advance(hours=5)
    assert sorted(env.workflow.sweep_expired(env.finance)) == sorted([d1.approval_id, d2.approval_id])
    assert env.balance("o-1") == 10000
    assert env.workflow.coupon_status(env.finance, d2.approval_id) is CouponStatus.EXPIRED
    with denied("APPROVAL_ALREADY_DECIDED", exc=ApprovalError, state=frozen(env), audit=env.audit, action="workflow.approve"):
        env.workflow.approve(env.finance, d1.approval_id, d1.payload_hash)


def test_w30_expiry_sweep_is_shop_scoped_and_approver_only(env):
    env.workflow.draft_refund(env.agent, "o-1", "r-1", RM(4000), "x")
    env.clock.advance(hours=5)
    assert env.workflow.sweep_expired(S(Role.FINANCE_APPROVER, "fx", shop="shop-b")) == []
    assert env.balance("o-1") == 6000
    with denied("SCOPE_ROLE_DENIED", exc=ScopeViolation, state=frozen(env), audit=env.audit, action="workflow.sweep_expired"):
        env.workflow.sweep_expired(env.agent)
