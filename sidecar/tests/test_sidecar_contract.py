"""Sidecar contract tests against ADR 0004 (scope, no rollback/resend, redaction, model id)."""

import pytest

import packs.my  # noqa: F401  registers MYR
from core.audit import AuditLog
from core.errors import GuardError
from core.session import Role, ServerSession
from core.trace import trace_scope
from packs.my.pii import detectors
from sidecar.gateway import UNKNOWN, GatewayError, SharedGateway
from sidecar.labeling import LabelExporter, LabelRecord

OWNER_A = ServerSession("t1", "shop-a", Role.OWNER, "owner-a")
AGENT_A = ServerSession("t1", "shop-a", Role.AGENT, "agent-a")
OWNER_B = ServerSession("t1", "shop-b", Role.OWNER, "owner-b")
PII_TEXT = "Buyer IC 900101-14-5678, phone +60 12-345 6789, wants refund."


# ---- labeling export ----------------------------------------------------------------


def rec(i, shop="shop-a", consent=True, label="refund_request", text="Item arrived damaged."):
    return LabelRecord(f"r{i}", "t1", shop, text, label, "annotator-7", consent)


@pytest.fixture
def exporter():
    return LabelExporter(detectors(), {"refund_request", "other"}, AuditLog())


def test_s01_export_is_redacted_scoped_and_strips_ids(exporter):
    with trace_scope("tr-export-1"):
        b = exporter.export(OWNER_A, [rec(2), rec(1, text=PII_TEXT)])
    body = "\n".join(b.lines)
    assert "900101" not in body and "345 6789" not in body and b.manifest["redactions"] == 2
    assert "shop-a" not in body and "annotator-7" not in body and "t1" not in body
    assert [line.split('"id": "')[1][:2] for line in b.lines] == ["r1", "r2"]  # deterministic order
    assert b.manifest["records"] == 2 and len(b.manifest["sha256"]) == 64 and b.manifest["trace_id"] == "tr-export-1"


@pytest.mark.parametrize(
    "session,records,code",
    [
        (OWNER_A, [rec(1), rec(2, shop="shop-b")], "EXPORT_SCOPE"),
        (OWNER_A, [rec(1, consent=False)], "EXPORT_NO_CONSENT"),
        (OWNER_A, [rec(1, label="balance_was_RM50")], "EXPORT_BAD_LABEL"),
        (AGENT_A, [rec(1)], "SCOPE_ROLE_DENIED"),
    ],
)
def test_s02_export_fails_closed_and_is_audited(exporter, session, records, code):
    audit = exporter._audit
    with pytest.raises(GuardError) as e:
        exporter.export(session, records)
    assert e.value.code == code
    assert audit.entries()[-1].action == "sidecar.label_export" and audit.entries()[-1].code == code


def test_s03_record_schema_has_no_money_state_fields():
    fields = set(LabelRecord.__dataclass_fields__)
    assert not fields & {"balance", "status", "amount", "refund_status", "approval_state"}


# ---- shared gateway -----------------------------------------------------------------


class Backend:
    def __init__(self, model_id, reply="ok", fail=False):
        self.model_id, self.reply, self.fail, self.calls = model_id, reply, fail, 0

    def complete(self, prompt):
        self.calls += 1
        if self.fail:
            raise TimeoutError("backend down")
        return self.reply


def gw(*backends):
    return SharedGateway(list(backends), detectors(), AuditLog())


def test_s04_reply_is_redacted_and_carries_the_answering_model_id():
    g = gw(Backend("primary", fail=True), Backend("secondary", reply=PII_TEXT))
    r = g.complete(OWNER_A, "hello")
    assert r.model_id == "secondary" and r.fallback_from == ("primary",)
    assert "900101" not in r.text and "345 6789" not in r.text
    assert "model:secondary fallback_from:primary" in g._audit.entries()[-1].ref


def test_s05_cache_is_policy_only_and_scoped_by_shop():
    b = Backend("m", reply="Returns accepted within 7 days.")
    g = gw(b)
    with pytest.raises(GatewayError) as e:
        g.complete(OWNER_A, "what is my balance?", kind="chat", cacheable=True)
    assert e.value.code == "GATEWAY_CACHE_FORBIDDEN"
    assert not g.complete(OWNER_A, "policy?", kind="policy", cacheable=True).cached
    assert g.complete(OWNER_A, "policy?", kind="policy", cacheable=True).cached
    assert not g.complete(OWNER_B, "policy?", kind="policy", cacheable=True).cached  # other shop: no hit
    assert b.calls == 2


def test_s06_cached_text_is_already_redacted():
    g = gw(Backend("m", reply=PII_TEXT))
    g.complete(OWNER_A, "p", kind="policy", cacheable=True)
    hit = g.complete(OWNER_A, "p", kind="policy", cacheable=True)
    assert hit.cached and "900101" not in hit.text


def test_s07_side_effecting_tool_failure_is_unknown_never_resent_or_rolled_back():
    calls = []

    def refund(session):
        calls.append(session.shop_id)
        raise ConnectionResetError()

    g = gw(Backend("m"))
    r = g.call_tool(OWNER_A, "refund.execute", refund, side_effecting=True)
    assert r.status == UNKNOWN and r.attempts == 1 and calls == ["shop-a"]
    assert g._audit.entries()[-1].code == "GATEWAY_OUTCOME_UNKNOWN"


def test_s08_read_only_tool_may_retry_once_and_guard_denials_pass_through():
    n = {"i": 0}

    def flaky(session):
        n["i"] += 1
        if n["i"] == 1:
            raise TimeoutError()
        return 42

    g = gw(Backend("m"))
    assert g.call_tool(OWNER_A, "order.balance", flaky, side_effecting=False).value == 42 and n["i"] == 2

    def denied(session):
        raise GuardError("nope", code="SCOPE_NOT_FOUND")

    with pytest.raises(GuardError) as e:
        g.call_tool(OWNER_A, "order.balance", denied, side_effecting=False)
    assert e.value.code == "SCOPE_NOT_FOUND"


def test_s09_no_session_no_call():
    g = gw(Backend("m"))
    for bad in (None, {"tenant_id": "t1", "shop_id": "shop-a"}, "api-key-123"):
        with pytest.raises(GatewayError) as e:
            g.complete(bad, "hi")
        assert e.value.code == "GATEWAY_NO_SESSION"


def test_s10_all_backends_failing_is_an_error_not_an_empty_reply():
    g = gw(Backend("a", fail=True), Backend("b", fail=True))
    with pytest.raises(GatewayError) as e:
        g.complete(OWNER_A, "hi")
    assert e.value.code == "GATEWAY_ALL_BACKENDS_FAILED"


def test_s11_main_chain_does_not_import_sidecar():
    from pathlib import Path

    from scripts.check_repo import check_sidecar_isolation

    assert check_sidecar_isolation(Path(__file__).resolve().parents[2]) == []
