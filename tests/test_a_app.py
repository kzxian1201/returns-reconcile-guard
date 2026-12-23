"""A-suite: upload/approval UI stub. Exercises the pure handle() function."""

from pathlib import Path

import pytest

from app.server import COOKIE, DEMO_BANNER, SYNTHETIC_BANNER, demo_app

pytestmark = pytest.mark.app

FIX = Path(__file__).parent / "fixtures" / "recon"


def as_user(user):
    return f"{COOKIE}={user}"


@pytest.fixture
def app():
    return demo_app()


def test_a01_unauthenticated_requests_redirect_to_login(app):
    r = app.handle("GET", "/approvals", None)
    assert r.status == 303 and ("Location", "/") in r.headers
    assert app.handle("GET", "/approvals", as_user("mallory")).status == 303


def test_a02_every_page_carries_demo_and_synthetic_banners(app):
    body = app.handle("GET", "/upload", as_user("agent-a")).body
    assert DEMO_BANNER in body and SYNTHETIC_BANNER in body


def test_a03_upload_reconciles_read_only(app):
    form = {"orders_csv": (FIX / "orders.csv").read_text(encoding="utf-8-sig"),
            "settlements_csv": (FIX / "settlements.csv").read_text(encoding="utf-8-sig")}
    before = app.ledger.refundable_balance(app.session_for(as_user("finance-a")), "o-demo-1")
    r = app.handle("POST", "/upload", as_user("agent-a"), form)
    assert r.status == 200 and "Upload reconciled" in r.body and "<table>" in r.body
    assert app.ledger.refundable_balance(app.session_for(as_user("finance-a")), "o-demo-1") == before


def test_a04_bad_upload_fails_closed_and_clears_previous_report(app):
    good = {"orders_csv": (FIX / "orders.csv").read_text(encoding="utf-8-sig"),
            "settlements_csv": (FIX / "settlements.csv").read_text(encoding="utf-8-sig")}
    app.handle("POST", "/upload", as_user("agent-a"), good)
    bad = dict(good, orders_csv="Surprise Column\nx\n")
    r = app.handle("POST", "/upload", as_user("agent-a"), bad)
    assert r.status == 422 and "RECON_UNKNOWN_COLUMN" in r.body and "<table>" not in r.body


def test_a05_agent_cannot_see_queue(app):
    assert app.handle("GET", "/approvals", as_user("agent-a")).status == 403


def test_a06_queue_shows_payload_and_hash_for_own_shop_only(app):
    d, _ = app.workflow.pending_drafts(app.session_for(as_user("finance-a")))[0]
    body = app.handle("GET", "/approvals", as_user("finance-a")).body
    assert d.payload_hash in body and "r-demo-1" in body
    other = app.handle("GET", "/approvals", as_user("finance-b")).body
    assert "r-demo-1" not in other and "No pending approvals" in other


def test_a07_approve_with_shown_hash_executes_once(app):
    d, _ = app.workflow.pending_drafts(app.session_for(as_user("finance-a")))[0]
    form = {"approval_id": d.approval_id, "payload_hash": d.payload_hash}
    r = app.handle("POST", "/approvals/approve", as_user("finance-a"), form)
    assert r.status == 200 and "refund status: succeeded" in r.body
    again = app.handle("POST", "/approvals/approve", as_user("finance-a"), form)
    assert again.status == 409 and len(app.gateway.calls) == 1


def test_a08_tampered_hash_and_cross_shop_are_refused(app):
    d, _ = app.workflow.pending_drafts(app.session_for(as_user("finance-a")))[0]
    r = app.handle("POST", "/approvals/approve", as_user("finance-a"), {"approval_id": d.approval_id, "payload_hash": "0" * 64})
    assert r.status == 409 and "APPROVAL_PAYLOAD_MISMATCH" in r.body
    r = app.handle("POST", "/approvals/approve", as_user("finance-b"), {"approval_id": d.approval_id, "payload_hash": d.payload_hash})
    assert r.status == 409 and "SCOPE_NOT_FOUND" in r.body
    assert app.gateway.calls == []


def test_a09_form_cannot_choose_shop_or_role(app):
    d, _ = app.workflow.pending_drafts(app.session_for(as_user("finance-a")))[0]
    form = {"approval_id": d.approval_id, "payload_hash": d.payload_hash, "shop_id": "shop-a", "role": "owner"}
    r = app.handle("POST", "/approvals/approve", as_user("finance-b"), form)
    assert r.status == 409 and app.gateway.calls == []


def test_a10_reject_releases_reservation(app):
    fin = app.session_for(as_user("finance-a"))
    d, _ = app.workflow.pending_drafts(fin)[0]
    r = app.handle("POST", "/approvals/reject", as_user("finance-a"), {"approval_id": d.approval_id})
    assert r.status == 200 and app.ledger.refundable_balance(fin, "o-demo-1").minor == 12000


def test_a11_output_is_html_escaped(app):
    r = app.handle("POST", "/upload", as_user("agent-a"), {"orders_csv": "<script>alert(1)</script>\nx\n", "settlements_csv": ""})
    assert "<script>alert(1)</script>" not in r.body and "&lt;script&gt;" in r.body


def test_a12_unverified_rulebook_refuses_reconciliation():
    from app.server import App
    from core.packs import load_pack

    app = App(load_pack(Path(__file__).resolve().parents[1] / "packs" / "my"), None, synthetic_rules=False)
    r = app.handle("POST", "/upload", as_user("agent-a"), {"orders_csv": "a\n", "settlements_csv": "b\n"})
    assert r.status == 422 and "RECON_RULES_UNVERIFIED" in r.body and SYNTHETIC_BANNER not in r.body
