"""Minimal upload / approval UI stub (stdlib only). DEMO, NOT A PRODUCT.

    python -m app.server            # http://127.0.0.1:8765

What it is
* A thin HTML layer over the same core objects the tests use: ReconService for
  settlement uploads, RefundWorkflow for the approval queue.
* handle(method, path, cookie, form) is a pure function so it can be tested
  without sockets; serve() is a small http.server adapter.

What it is NOT
* Not authentication. "Demo users" are picked from a list and stored in a cookie;
  any visitor can be anyone. A real deployment needs an identity provider, CSRF
  tokens, TLS and server-side sessions.
* Not connected to any marketplace or payment provider. The refund gateway is an
  in-memory fake; the reconciliation rates are the SYNTHETIC test rule book,
  because the MY pack's real rule book is unverified (production refuses it).
* State is in memory and lost on restart.

Security properties it does keep
* Shop and role come from the server-side demo session, never from form fields.
* Every value rendered into HTML is escaped.
* The approver approves the payload hash they were shown; a changed payload is refused.
"""

from __future__ import annotations

import html
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from core.approval import ApprovalStore
from core.audit import AuditLog
from core.clock import Clock, SystemClock
from core.errors import GuardError
from core.ledger import GatewayOutcome, RefundLedger
from core.money import Money
from core.packs import LoadedPack, load_pack
from core.reconciliation import RuleBook, load_rulebook
from core.session import Role, ServerSession
from core.trace import trace_scope
from core.workflow import RefundWorkflow
from runtime.recon_service import ReconService

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_RULES = ROOT / "evals" / "fixtures" / "rules_synthetic.json"
TENANT = "demo-tenant"
DEMO_USERS: dict[str, tuple[str, Role]] = {
    "agent-a": ("shop-a", Role.AGENT),
    "finance-a": ("shop-a", Role.FINANCE_APPROVER),
    "owner-a": ("shop-a", Role.OWNER),
    "finance-b": ("shop-b", Role.FINANCE_APPROVER),
}
COOKIE = "demo_user"
DEMO_BANNER = "DEMO ONLY - not authentication, not connected to any marketplace or payment provider"
SYNTHETIC_BANNER = "SYNTHETIC RULES - fee/tax rates are test values, not verified rates"


@dataclass(frozen=True)
class Response:
    status: int
    body: str
    headers: tuple[tuple[str, str], ...] = (("Content-Type", "text/html; charset=utf-8"),)


class FakeGateway:
    """In-memory refund gateway: confirms everything. Never moves real money."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def refund(self, key: str, order_ref: str, amount: Money) -> GatewayOutcome:
        self.calls.append((key, amount.minor))
        return GatewayOutcome.CONFIRMED

    def lookup(self, key: str) -> GatewayOutcome:
        return GatewayOutcome.CONFIRMED if any(k == key for k, _ in self.calls) else GatewayOutcome.NOT_FOUND


class _NoCoupons:
    def issue(self, coupon_id: str, order_ref: str, value: Money) -> None:
        raise GuardError("coupons are not available in the demo", code="DEMO_UNSUPPORTED")


@dataclass
class App:
    pack: LoadedPack
    rulebook: RuleBook | None
    synthetic_rules: bool
    clock: Clock = field(default_factory=SystemClock)

    def __post_init__(self) -> None:
        self.audit = AuditLog(self.clock)
        self.ledger = RefundLedger(self.clock, self.audit)
        self.approvals = ApprovalStore(self.clock, self.audit)
        self.gateway = FakeGateway()
        self.workflow = RefundWorkflow(self.ledger, self.approvals, self.gateway, _NoCoupons(), self.audit, clock=self.clock)
        self.recon = ReconService(self.pack.schemas, self.rulebook)
        self.currency = self.pack.manifest.currency

    # ---- session ---------------------------------------------------------
    def session_for(self, cookie: str | None) -> ServerSession | None:
        user = _cookie_value(cookie, COOKIE)
        if user not in DEMO_USERS:
            return None
        shop, role = DEMO_USERS[user]
        return ServerSession(TENANT, shop, role, user)

    # ---- routing -----------------------------------------------------------
    def handle(self, method: str, path: str, cookie: str | None, form: dict[str, str] | None = None) -> Response:
        """Each request runs under its own trace id, returned in the X-Trace-Id header."""
        with trace_scope() as tid:
            r = self._handle(method, path, cookie, form or {})
        return Response(r.status, r.body, r.headers + (("X-Trace-Id", tid),))

    def _handle(self, method: str, path: str, cookie: str | None, form: dict[str, str]) -> Response:
        if method == "GET" and path == "/":
            return self._login_page()
        if method == "POST" and path == "/login":
            user = form.get("user", "")
            if user not in DEMO_USERS:
                return self._page("Sign in", "<p class=err>Unknown demo user.</p>", None, 400)
            return Response(303, "", (("Location", "/approvals" if DEMO_USERS[user][1] is not Role.AGENT else "/upload"),
                                      ("Set-Cookie", f"{COOKIE}={user}; Path=/; HttpOnly; SameSite=Strict")))
        s = self.session_for(cookie)
        if s is None:
            return Response(303, "", (("Location", "/"),))
        routes = {
            ("GET", "/upload"): lambda: self._upload_page(s),
            ("POST", "/upload"): lambda: self._upload(s, form),
            ("GET", "/approvals"): lambda: self._queue(s),
            ("POST", "/approvals/approve"): lambda: self._decide(s, form, approve=True),
            ("POST", "/approvals/reject"): lambda: self._decide(s, form, approve=False),
        }
        fn = routes.get((method, path))
        if fn is None:
            return self._page("Not found", "<p>Not found.</p>", s, 404)
        return fn()

    # ---- pages ---------------------------------------------------------------
    def _login_page(self) -> Response:
        opts = "".join(f"<option value='{e(u)}'>{e(u)} ({e(shop)}, {e(r.value)})</option>" for u, (shop, r) in DEMO_USERS.items())
        body = (f"<form method=post action=/login><label>Demo user <select name=user>{opts}</select></label> "
                "<button>Continue</button></form>"
                "<p>Picking a user is not authentication. Shop and role are fixed per demo user on the server.</p>")
        return self._page("Sign in", body, None)

    def _upload_page(self, s: ServerSession, notice: str = "", status: int = 200) -> Response:
        try:
            report = self.recon.report(s)
            result = self._render_report(report)
        except GuardError as ex:
            result = f"<p class=muted>No report: {e(ex.code)}</p>"
        body = (
            notice
            + "<form method=post action=/upload>"
            "<p><label>Orders CSV file <input type=file accept=.csv data-target=orders_csv></label></p>"
            "<textarea name=orders_csv rows=6 cols=90 placeholder='or paste orders CSV'></textarea>"
            "<p><label>Settlements CSV file <input type=file accept=.csv data-target=settlements_csv></label></p>"
            "<textarea name=settlements_csv rows=6 cols=90 placeholder='or paste settlements CSV'></textarea>"
            "<p><button>Reconcile (read-only)</button></p></form>"
            "<script>for(const i of document.querySelectorAll('input[type=file]')){i.onchange=()=>{const f=i.files[0];"
            "if(!f)return;const r=new FileReader();r.onload=()=>{document.querySelector('textarea[name='+i.dataset.target+']').value=r.result};"
            "r.readAsText(f)}}</script>"
            f"<h2>Latest report for {e(s.shop_id)}</h2>{result}"
        )
        return self._page("Settlement upload", body, s, status)

    def _upload(self, s: ServerSession, form: dict[str, str]) -> Response:
        try:
            self.recon.upload_text(s, form.get("orders_csv", ""), form.get("settlements_csv", ""))
        except GuardError as ex:
            return self._upload_page(s, f"<p class=err>Upload rejected ({e(ex.code)}): {e(str(ex))}</p>", 422)
        return self._upload_page(s, "<p class=ok>Upload reconciled. Nothing was changed in any ledger.</p>")

    def _render_report(self, report: Any) -> str:
        rows = "".join(
            "<tr>" + "".join(f"<td>{e(d[k])}</td>" for k in ("order_id", "kind", "field", "rule_version", "expected_minor", "actual_minor", "source_file", "source_row")) + "</tr>"
            for d in report.to_dicts()
        )
        head = "".join(f"<th>{h}</th>" for h in ("order", "kind", "field", "rule version", "expected (minor)", "actual (minor)", "file", "line"))
        clean = ", ".join(e(o) for o in report.clean_orders) or "none"
        return f"<table><tr>{head}</tr>{rows}</table><p>Clean orders: {clean}</p>" if rows else f"<p>No discrepancies. Clean orders: {clean}</p>"

    def _queue(self, s: ServerSession, notice: str = "", status: int = 200) -> Response:
        if s.role not in (Role.FINANCE_APPROVER, Role.OWNER):
            return self._page("Approvals", "<p class=err>Only finance approvers and owners can see the approval queue.</p>", s, 403)
        items = []
        for d, req in self.workflow.pending_drafts(s):
            payload = json.dumps(d.payload, default=str, sort_keys=True, indent=1)
            own = d.requested_by == s.actor_id
            buttons = (
                "<p class=muted>You drafted this; a different approver must decide it.</p>" if own else
                f"<form method=post action=/approvals/approve><input type=hidden name=approval_id value='{e(d.approval_id)}'>"
                f"<input type=hidden name=payload_hash value='{e(d.payload_hash)}'><button>Approve and execute</button></form>"
                f"<form method=post action=/approvals/reject><input type=hidden name=approval_id value='{e(d.approval_id)}'><button>Reject</button></form>"
            )
            items.append(
                f"<section><h3>{e(d.kind.value)} {e(d.subject_id)} for order {e(d.order_id)}</h3>"
                f"<pre>{e(payload)}</pre><p>Payload hash: <code>{e(d.payload_hash)}</code><br>"
                f"Requested by {e(d.requested_by)} at {e(req.created_at.isoformat())}; expires {e(req.expires_at.isoformat())}<br>"
                f"Origin trace: <code>{e(d.origin_trace_id or 'none')}</code></p>{buttons}</section>"
            )
        body = notice + ("".join(items) or "<p>No pending approvals for this shop.</p>")
        return self._page(f"Approval queue - {s.shop_id}", body, s, status)

    def _decide(self, s: ServerSession, form: dict[str, str], approve: bool) -> Response:
        aid = form.get("approval_id", "")
        try:
            if approve:
                dec = self.workflow.approve(s, aid, form.get("payload_hash", ""))
                msg = f"Approved {aid}; refund status: {dec.refund_status.value if dec.refund_status else dec.coupon_status}"
            else:
                self.workflow.reject(s, aid)
                msg = f"Rejected {aid}; reservation released."
        except GuardError as ex:
            return self._queue(s, f"<p class=err>Refused ({e(ex.code)}).</p>", 409)
        return self._queue(s, f"<p class=ok>{e(msg)}</p>")

    def _page(self, title: str, body: str, s: ServerSession | None, status: int = 200) -> Response:
        who = f"{e(s.actor_id)} - shop {e(s.shop_id)} - {e(s.role.value)}" if s else "not signed in"
        nav = "<a href=/upload>Upload</a> | <a href=/approvals>Approvals</a> | <a href=/>Switch user</a>" if s else ""
        synth = f"<div class=banner>{SYNTHETIC_BANNER}</div>" if self.synthetic_rules else ""
        doc = (
            "<!DOCTYPE html><html lang=en><head><meta charset=utf-8><title>" + e(title) + "</title><style>"
            "body{font:15px system-ui,sans-serif;max-width:60rem;margin:1rem auto;padding:0 1rem}"
            ".banner{background:#fff3cd;border:1px solid #c9a227;padding:.4rem .6rem;margin:.3rem 0}"
            ".err{color:#a00}.ok{color:#060}.muted{color:#666}table{border-collapse:collapse}"
            "td,th{border:1px solid #ccc;padding:.2rem .4rem}section{border:1px solid #ddd;padding:.5rem;margin:.6rem 0}"
            "form{display:inline-block;margin-right:.5rem}</style></head><body>"
            f"<div class=banner>{DEMO_BANNER}</div>{synth}<p>{who} {nav}</p><h1>{e(title)}</h1>{body}</body></html>"
        )
        return Response(status, doc)


def e(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _cookie_value(cookie: str | None, name: str) -> str | None:
    for part in (cookie or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return None


def demo_app(clock: Clock | None = None) -> App:
    """MY pack + synthetic rules + one seeded order and draft so the queue is not empty."""
    pack = load_pack(ROOT / "packs" / "my")
    app = App(pack, load_rulebook(SYNTHETIC_RULES, allow_unverified=True), synthetic_rules=True, clock=clock or SystemClock())
    app.ledger.open_order(TENANT, "shop-a", "o-demo-1", Money(12000, app.currency))
    agent = ServerSession(TENANT, "shop-a", Role.AGENT, "agent-a")
    app.workflow.draft_refund(agent, "o-demo-1", "r-demo-1", Money(4500, app.currency), "item arrived damaged (demo)")
    return app


def serve(app: App, host: str = "127.0.0.1", port: int = 8765) -> None:
    class Handler(BaseHTTPRequestHandler):
        def _run(self, method: str) -> None:
            form: dict[str, str] = {}
            if method == "POST":
                n = min(int(self.headers.get("Content-Length") or 0), 5_000_000)
                raw = self.rfile.read(n).decode("utf-8", "replace")
                form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
            r = app.handle(method, self.path.split("?")[0], self.headers.get("Cookie"), form)
            self.send_response(r.status)
            for k, v in r.headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(r.body.encode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            self._run("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._run("POST")

    print(f"{DEMO_BANNER}\nListening on http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    serve(demo_app())
