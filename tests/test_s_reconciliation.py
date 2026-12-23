"""S-suite: read-only order vs settlement reconciliation (synthetic MY data).

Expected values below were computed by hand from tests/fixtures/recon/
rules_synthetic.json (synthetic rates), not by calling the code under test.
"""

import json
import random
import shutil
from dataclasses import fields
from pathlib import Path

import pytest

from core.reconciliation import (
    Discrepancy,
    ReconError,
    UnknownColumnError,
    apply_bps,
    ingest_csv,
    ingest_records,
    load_rulebook,
    load_schemas,
    reconcile,
)
from tests.helpers import denied

pytestmark = pytest.mark.recon

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures" / "recon"
SCHEMA = ROOT / "packs" / "my" / "recon_schema.json"
V25, V26 = "MY-SYN-2025.1", "MY-SYN-2026.1"
O, S = "orders.csv", "settlements.csv"

# (order_id, kind, field, source_file, source_row, rule_version, expected_sen, actual_sen)
EXPECTED = [
    ("o-11", "MISMATCH", "commission_fee", S, 13, V26, 500, 400),  # marketplace applied the old rate on the boundary day
    ("o-11", "MISMATCH", "payout_amount", S, 13, V26, 9244, 9352),
    ("o-11", "MISMATCH", "service_tax", S, 13, V26, 56, 48),
    ("o-2", "MISMATCH", "payout_amount", S, 3, V26, 9244, 9243),  # SST off by 1 sen
    ("o-2", "MISMATCH", "service_tax", S, 3, V26, 56, 57),
    ("o-3", "MISMATCH", "payout_amount", S, 4, V26, 4633, 4133),  # platform voucher wrongly charged to seller
    ("o-404", "ORPHAN_SETTLEMENT", "settlement_row", S, 15, None, None, 1849),
    ("o-5", "MISSING_SETTLEMENT", "payout_amount", O, 6, V26, 1849, None),
    ("o-6", "DUPLICATE_SETTLEMENT", "settlement_row", S, 7, V26, None, 9244),
    ("o-7", "MISMATCH", "refund_adjustment", S, 9, V26, -2000, -2500),  # refund RM20 adjusted as RM25
    ("o-8", "CURRENCY_MISMATCH", "currency", S, 10, None, None, None),
    ("o-9", "NO_RULE_VERSION", "order_date", O, 10, None, None, None),
]


@pytest.fixture(scope="module")
def schemas():
    return load_schemas(SCHEMA)


@pytest.fixture(scope="module")
def rules():
    return load_rulebook(FIX / "rules_synthetic.json", allow_unverified=True)


@pytest.fixture(scope="module")
def report(schemas, rules):
    o, s = schemas
    return reconcile(ingest_csv(FIX / O, o), ingest_csv(FIX / S, s), rules)


def as_tuple(d: Discrepancy):
    return (d.order_id, d.kind, d.field, d.source_file, d.source_row, d.rule_version, d.expected_minor, d.actual_minor)


def write_csv(tmp: Path, name: str, lines: list[str]) -> Path:
    p = tmp / name
    p.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))  # bytes: no newline translation
    return p


SET_HEADER = "Settlement ID,Order ID,Line Type,Currency,Commission Fee,Transaction Fee,SST on Fees,Payout Amount"
SET_ROW = "S-1,o-1,order,MYR,-5.00,-2.00,-0.56,92.44"


# ---- report content --------------------------------------------------------


def test_s01_exact_discrepancy_report(report):
    assert [as_tuple(d) for d in report.discrepancies] == EXPECTED


def test_s02_clean_orders_and_rule_versions(report):
    assert report.clean_orders == ("o-1", "o-10", "o-12", "o-4")
    assert report.rule_versions["o-4"] == V25  # 2025-12-31 -> old version
    assert report.rule_versions["o-11"] == V26  # 2026-01-01 -> new version (boundary is inclusive)
    assert "o-9" not in report.rule_versions  # no version covers 2024


def test_s03_half_up_rounding_on_exact_half(report):
    # o-10: revenue 10010 sen * 5% = 500.5 -> 501 (half_up); it reconciles cleanly.
    assert "o-10" in report.clean_orders


def test_s04_report_uses_integer_sen_only(report):
    for row in report.to_dicts():
        for k in ("expected_minor", "actual_minor", "source_row"):
            assert row[k] is None or type(row[k]) is int
        assert not any(isinstance(v, float) for v in row.values())
    assert {f.name for f in fields(Discrepancy)} >= {"order_id", "rule_version", "expected_minor", "actual_minor", "source_row"}


def test_s05_deterministic_under_input_shuffle(schemas, rules, report):
    o, s = schemas
    orders, sets = ingest_csv(FIX / O, o), ingest_csv(FIX / S, s)
    rng = random.Random(7)
    for _ in range(5):
        rng.shuffle(orders)
        rng.shuffle(sets)
        assert reconcile(orders, sets, rules) == report


def test_s06_read_only_inputs_unchanged(schemas, rules, tmp_path):
    for n in (O, S):
        shutil.copy(FIX / n, tmp_path / n)
    before = {n: (tmp_path / n).read_bytes() for n in (O, S)}
    o, s = schemas
    orders, sets = ingest_csv(tmp_path / O, o), ingest_csv(tmp_path / S, s)
    snap = [dict(r.values) for r in orders + sets]
    reconcile(orders, sets, rules)
    assert {n: (tmp_path / n).read_bytes() for n in (O, S)} == before
    assert [dict(r.values) for r in orders + sets] == snap


def test_s07_positive_fee_sign_error_flagged(schemas, rules, tmp_path):
    o, s = schemas
    p = write_csv(tmp_path, S, [SET_HEADER, "S-1,o-1,order,MYR,5.00,-2.00,-0.56,92.44"])
    r = reconcile(ingest_csv(FIX / O, o)[:1], ingest_csv(p, s), rules)
    assert [(d.field, d.expected_minor, d.actual_minor) for d in r.discrepancies] == [("commission_fee", 500, -500)]


# ---- fail-closed ingestion -------------------------------------------------


@pytest.mark.parametrize("extra", ["Remarks", "order id", "Commission Fee (RM)", "Escrow Adjustment"])
def test_s08_unknown_column_fails_closed(schemas, tmp_path, extra):
    _, s = schemas
    p = write_csv(tmp_path, S, [SET_HEADER + f",{extra}", SET_ROW + ",x"])
    with denied("RECON_UNKNOWN_COLUMN", exc=UnknownColumnError):
        ingest_csv(p, s)


def test_s09_missing_and_duplicate_columns(schemas, tmp_path):
    _, s = schemas
    p = write_csv(tmp_path, S, [SET_HEADER.replace(",Payout Amount", ""), SET_ROW.rsplit(",", 1)[0]])
    with denied("RECON_MISSING_COLUMN", exc=ReconError):
        ingest_csv(p, s)
    p = write_csv(tmp_path, S, [SET_HEADER + ",Payout Amount", SET_ROW + ",92.44"])
    with denied("RECON_DUPLICATE_COLUMN", exc=ReconError):
        ingest_csv(p, s)


@pytest.mark.parametrize(
    "row,col",
    [
        ("S-1,o-1,order,MYR,-5.005,-2.00,-0.56,92.44", "Commission Fee"),  # sub-sen precision
        ("S-1,o-1,order,MYR,RM-5.00,-2.00,-0.56,92.44", "Commission Fee"),  # currency prefix in cell
        ("S-1,o-1,order,MYR,-5.00,-2.00,-0.56,9.244e1", "Payout Amount"),  # scientific notation
        ("S-1,o-1,order,XYZ,-5.00,-2.00,-0.56,92.44", "Currency"),
        ("S-1,o-1,refundish,MYR,-5.00,-2.00,-0.56,92.44", "Line Type"),
        ("S-1,o-1,order,MYR,-5.00,-2.00,-0.56,", "Payout Amount"),  # empty required
    ],
)
def test_s10_bad_cells_fail_closed_with_row_reference(schemas, tmp_path, row, col):
    _, s = schemas
    p = write_csv(tmp_path, S, [SET_HEADER, SET_ROW, row])
    with denied("RECON_BAD_VALUE", exc=ReconError):
        try:
            ingest_csv(p, s)
        except ReconError as e:
            assert f"{S}:3" in str(e) and col in str(e)
            raise


@pytest.mark.parametrize("bad_date", ["01/02/2026", "2026-02-30", "2026-2-1"])
def test_s11_bad_dates_rejected(schemas, tmp_path, bad_date):
    o, _ = schemas
    p = write_csv(tmp_path, O, ["Order ID,Order Date,Currency,Item Subtotal", f"o-1,{bad_date},MYR,10.00"])
    with denied("RECON_BAD_VALUE", exc=ReconError):
        ingest_csv(p, o)


def test_s12_ragged_rows_and_empty_file(schemas, tmp_path):
    _, s = schemas
    with denied("RECON_BAD_VALUE", exc=ReconError):
        ingest_csv(write_csv(tmp_path, S, [SET_HEADER, "S-1,o-1,order,MYR,-5.00"]), s)
    (tmp_path / "empty.csv").write_text("", encoding="utf-8")
    with denied("RECON_EMPTY_INPUT", exc=ReconError):
        ingest_csv(tmp_path / "empty.csv", s)


def test_s12b_source_row_is_record_start_line(schemas, tmp_path):
    _, s = schemas
    # blank line 3; quoted multi-line Settlement ID spanning lines 4-5
    p = write_csv(tmp_path, S, [SET_HEADER, SET_ROW, "", '"S-2', 'x",o-2,order,MYR,-5.00,-2.00,-0.56,92.44'])
    assert [r.source_row for r in ingest_csv(p, s)] == [2, 4]


def test_s13_bom_and_optional_columns(schemas, rules, tmp_path):
    o, s = schemas
    p = tmp_path / O
    p.write_bytes("\ufeffOrder ID,Order Date,Currency,Item Subtotal\r\no-1,2026-02-01,MYR,100.00\r\n".encode("utf-8"))
    r = reconcile(ingest_csv(p, o), ingest_csv(write_csv(tmp_path, S, [SET_HEADER, SET_ROW]), s), rules)
    assert r.discrepancies == () and r.clean_orders == ("o-1",)


def test_s14_ingest_records_applies_same_rules(schemas):
    _, s = schemas
    good = dict(zip(SET_HEADER.split(","), SET_ROW.split(",")))
    assert ingest_records([good], s, "upload")[0].values["commission_fee"].minor == 500
    with denied("RECON_UNKNOWN_COLUMN", exc=UnknownColumnError):
        ingest_records([good, {**good, "Note": "x"}], s, "upload")


# ---- rule book -------------------------------------------------------------


def test_s15_unverified_production_rulebook_refused():
    with denied("RECON_RULES_UNVERIFIED", exc=ReconError):
        load_rulebook(ROOT / "packs" / "my" / "fees.json")
    with denied("RECON_RULES_UNVERIFIED", exc=ReconError):
        load_rulebook(FIX / "rules_synthetic.json")  # synthetic is also unverified


def _rules(tmp_path, versions):
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"currency": "MYR", "verified": True, "versions": versions}), encoding="utf-8")
    return p


def _v(name, start, end, rate=500):
    return {"version": name, "valid_from": start, "valid_until": end,
            "components": [{"field": "commission_fee", "base": "revenue", "rate_bps": rate, "rounding": "half_up"}]}


def test_s16_overlapping_and_invalid_rule_versions(tmp_path):
    with denied("RECON_RULES_OVERLAP", exc=ReconError):
        load_rulebook(_rules(tmp_path, [_v("a", "2025-01-01", None), _v("b", "2026-01-01", None)]))
    with denied("RECON_RULES_OVERLAP", exc=ReconError):
        load_rulebook(_rules(tmp_path, [_v("a", "2025-01-01", "2026-02-01"), _v("b", "2026-01-01", None)]))
    with denied("RECON_RULES_INVALID", exc=ReconError):
        load_rulebook(_rules(tmp_path, [_v("a", "2025-01-01", None, rate=5.0)]))
    with denied("RECON_RULES_INVALID", exc=ReconError):
        load_rulebook(_rules(tmp_path, [_v("a", "2026-01-01", "2025-01-01")]))
    assert load_rulebook(_rules(tmp_path, [_v("a", "2025-01-01", "2026-01-01"), _v("b", "2026-01-01", None)])).verified


@pytest.mark.parametrize(
    "amount,bps,mode,want",
    [
        (10010, 500, "half_up", 501),
        (10009, 500, "half_up", 500),
        (10010, 500, "floor", 500),
        (10001, 500, "ceil", 501),
        (-10010, 500, "half_up", -501),
        (340, 800, "half_up", 27),  # 27.2
        (0, 800, "ceil", 0),
    ],
)
def test_s17_apply_bps_integer_rounding(amount, bps, mode, want):
    assert apply_bps(amount, bps, mode) == want


def test_s18_apply_bps_rejects_floats():
    with denied("RECON_RULES_INVALID", exc=ReconError):
        apply_bps(100.0, 500, "half_up")  # type: ignore[arg-type]
