"""Read-only order vs settlement reconciliation.

Domain-neutral: column headers, sign conventions and fee rules come from a pack
(table schema + rule book). This module never touches the refund ledger or a
gateway; it only reads inputs and returns a report.

Fail-closed rules
-----------------
* Any column not declared in the pack schema -> UnknownColumnError (no report).
* Missing required / duplicate columns, unparseable cells -> ReconError (no report).
* Unverified rule book is refused unless the caller explicitly opts in (tests,
  synthetic evals).
* Business-level problems (missing settlement, no rule version, currency
  mismatch, ...) become Discrepancy entries; they are never silently skipped.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Iterable

from core.errors import GuardError
from core.money import Money, exponent_of

BPS_DENOM = 10_000
ROUNDING_MODES = ("half_up", "floor", "ceil")
# Named bases a fee component may be computed on. All are integer minor units.
#   revenue    = item_subtotal - seller_voucher
#   buyer_paid = item_subtotal + shipping_fee_buyer - seller_voucher - platform_voucher
#   fees       = sum of the non-"fees" components computed before it
BASES = ("revenue", "buyer_paid", "fees")
CELL_TYPES = ("str", "money", "date", "line_type", "currency")
LINE_TYPES = ("order", "adjustment")

ORDER_FIELDS_REQUIRED = ("order_id", "order_date", "currency", "item_subtotal")
ORDER_FIELDS_OPTIONAL_MONEY = ("shipping_fee_buyer", "seller_voucher", "platform_voucher", "refund_amount")
SETTLEMENT_FIELDS_REQUIRED = ("settlement_id", "order_id", "line_type", "currency", "payout_amount")


class ReconError(GuardError):
    default_code = "RECON_INVALID"


class UnknownColumnError(ReconError):
    """Input has a column not declared in the pack schema. Fail closed."""

    default_code = "RECON_UNKNOWN_COLUMN"


# ---- schema --------------------------------------------------------------


@dataclass(frozen=True)
class ColumnSpec:
    source: str  # header as it appears in the export
    field: str  # canonical field name
    type: str
    required: bool = True
    negate: bool = False  # export shows deductions as negative numbers


@dataclass(frozen=True)
class TableSchema:
    name: str
    columns: tuple[ColumnSpec, ...]

    @classmethod
    def from_dict(cls, name: str, d: dict[str, Any]) -> TableSchema:
        cols = []
        for c in d["columns"]:
            if c["type"] not in CELL_TYPES:
                raise ReconError(f"{name}: unknown cell type {c['type']!r}", code="RECON_SCHEMA_INVALID")
            cols.append(ColumnSpec(c["source"], c["field"], c["type"], bool(c.get("required", True)), bool(c.get("negate", False))))
        fields = [c.field for c in cols]
        if len(set(fields)) != len(fields) or len({c.source for c in cols}) != len(cols):
            raise ReconError(f"{name}: duplicate field or source in schema", code="RECON_SCHEMA_INVALID")
        currency_cols = [c for c in cols if c.type == "currency"]
        if len(currency_cols) != 1 or not currency_cols[0].required:
            raise ReconError(f"{name}: schema needs exactly one required currency column", code="RECON_SCHEMA_INVALID")
        return cls(name, tuple(cols))

    def by_source(self) -> dict[str, ColumnSpec]:
        return {c.source: c for c in self.columns}


def load_schemas(path: str | Path) -> tuple[TableSchema, TableSchema]:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    orders = TableSchema.from_dict("orders", d["orders"])
    settlements = TableSchema.from_dict("settlements", d["settlements"])
    of = {c.field for c in orders.columns}
    sf = {c.field for c in settlements.columns}
    if not set(ORDER_FIELDS_REQUIRED) <= of or not set(SETTLEMENT_FIELDS_REQUIRED) <= sf:
        raise ReconError("schema lacks required canonical fields", code="RECON_SCHEMA_INVALID")
    return orders, settlements


# ---- ingestion -----------------------------------------------------------


@dataclass(frozen=True)
class Record:
    source_file: str
    source_row: int  # 1-based line number in the source (header is line 1)
    values: dict[str, Any]


def _check_header(header: list[str], schema: TableSchema, source: str) -> None:
    seen, dups = set(), []
    for h in header:
        if h in seen:
            dups.append(h)
        seen.add(h)
    if dups:
        raise ReconError(f"{source}: duplicate columns {dups}", code="RECON_DUPLICATE_COLUMN")
    known = schema.by_source()
    unknown = [h for h in header if h not in known]
    if unknown:
        raise UnknownColumnError(f"{source}: undeclared columns {unknown}")
    missing = [c.source for c in schema.columns if c.required and c.source not in seen]
    if missing:
        raise ReconError(f"{source}: missing required columns {missing}", code="RECON_MISSING_COLUMN")


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _bad(source: str, row: int, col: str, why: str) -> ReconError:
    return ReconError(f"{source}:{row}: column {col!r}: {why}", code="RECON_BAD_VALUE")


def _parse_row(raw: dict[str, str], schema: TableSchema, source: str, row: int) -> Record:
    specs = schema.by_source()
    cur_spec = next(c for c in schema.columns if c.type == "currency")
    currency = (raw.get(cur_spec.source) or "").strip()
    try:
        exponent_of(currency)
    except GuardError:
        raise _bad(source, row, cur_spec.source, f"unknown currency {currency!r}") from None
    values: dict[str, Any] = {}
    for col, text in raw.items():
        spec = specs[col]
        text = (text or "").strip()
        if text == "":
            if spec.required:
                raise _bad(source, row, col, "empty required value")
            values[spec.field] = Money.zero(currency) if spec.type == "money" else None
            continue
        if spec.type in ("str", "currency"):
            values[spec.field] = text
        elif spec.type == "line_type":
            if text not in LINE_TYPES:
                raise _bad(source, row, col, f"line type must be one of {LINE_TYPES}")
            values[spec.field] = text
        elif spec.type == "date":
            if not _DATE_RE.match(text):
                raise _bad(source, row, col, "date must be YYYY-MM-DD")
            try:
                values[spec.field] = date.fromisoformat(text)
            except ValueError:
                raise _bad(source, row, col, "invalid calendar date") from None
        elif spec.type == "money":
            try:
                m = Money.parse(text, currency)
            except GuardError as e:
                raise _bad(source, row, col, f"{e.code}: {text!r}") from None
            values[spec.field] = -m if spec.negate else m
    for spec in schema.columns:  # optional columns absent from the header
        if spec.field not in values:
            values[spec.field] = Money.zero(currency) if spec.type == "money" else None
    return Record(source, row, values)


def ingest_csv(path: str | Path, schema: TableSchema) -> list[Record]:
    p = Path(path)
    with p.open(newline="", encoding="utf-8-sig") as fh:
        return _ingest_reader(csv.reader(fh), schema, p.name)


def ingest_text(text: str, schema: TableSchema, source: str) -> list[Record]:
    """Same rules as ingest_csv for CSV content already in memory (e.g. an upload)."""
    if text.startswith("\ufeff"):
        text = text[1:]
    return _ingest_reader(csv.reader(io.StringIO(text, newline="")), schema, source)


def _ingest_reader(reader: Any, schema: TableSchema, name: str) -> list[Record]:
    try:
        header = [h.strip() for h in next(reader)]
    except StopIteration:
        raise ReconError(f"{name}: empty file", code="RECON_EMPTY_INPUT") from None
    _check_header(header, schema, name)
    out = []
    while True:
        line = reader.line_num + 1  # physical line where this record starts
        try:
            row = next(reader)
        except StopIteration:
            break
        if not any(cell.strip() for cell in row):
            continue
        if len(row) != len(header):
            raise _bad(name, line, "*", f"expected {len(header)} cells, got {len(row)}")
        out.append(_parse_row(dict(zip(header, row)), schema, name, line))
    return out


def ingest_records(records: Iterable[dict[str, str]], schema: TableSchema, source: str) -> list[Record]:
    """Same rules as ingest_csv for already-tabular data (row numbers start at 2)."""
    out = []
    for i, rec in enumerate(records, start=2):
        _check_header(list(rec.keys()), schema, f"{source}:{i}")
        out.append(_parse_row({k: str(v) for k, v in rec.items()}, schema, source, i))
    return out


# ---- rule book -----------------------------------------------------------


@dataclass(frozen=True)
class FeeComponent:
    field: str
    base: str
    rate_bps: int
    rounding: str


@dataclass(frozen=True)
class RuleVersion:
    version: str
    valid_from: date
    valid_until: date | None  # exclusive
    components: tuple[FeeComponent, ...]

    def covers(self, d: date) -> bool:
        return self.valid_from <= d and (self.valid_until is None or d < self.valid_until)


@dataclass(frozen=True)
class RuleBook:
    currency: str
    verified: bool
    synthetic: bool
    versions: tuple[RuleVersion, ...]

    def select(self, d: date) -> RuleVersion | None:
        hits = [v for v in self.versions if v.covers(d)]
        return hits[0] if len(hits) == 1 else None


def _rules_invalid(why: str) -> ReconError:
    return ReconError(why, code="RECON_RULES_INVALID")


def load_rulebook(path: str | Path, *, allow_unverified: bool = False) -> RuleBook:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    verified = d.get("verified") is True
    if not verified and not allow_unverified:
        raise ReconError(f"{Path(path).name}: rule book is not verified", code="RECON_RULES_UNVERIFIED")
    exponent_of(d["currency"])
    versions = []
    for v in d.get("versions", []):
        comps = []
        for c in v["components"]:
            if type(c.get("rate_bps")) is not int or not 0 <= c["rate_bps"] <= BPS_DENOM:
                raise _rules_invalid(f"{v['version']}/{c.get('field')}: rate_bps must be an int in [0, {BPS_DENOM}]")
            if c.get("base") not in BASES or c.get("rounding") not in ROUNDING_MODES:
                raise _rules_invalid(f"{v['version']}/{c.get('field')}: bad base or rounding")
            comps.append(FeeComponent(c["field"], c["base"], c["rate_bps"], c["rounding"]))
        if len({c.field for c in comps}) != len(comps):
            raise _rules_invalid(f"{v['version']}: duplicate component field")
        try:
            vf = date.fromisoformat(v["valid_from"])
            vu = date.fromisoformat(v["valid_until"]) if v.get("valid_until") else None
        except (ValueError, TypeError, KeyError):
            raise _rules_invalid(f"{v.get('version')}: bad validity dates") from None
        if vu is not None and vu <= vf:
            raise _rules_invalid(f"{v['version']}: empty validity window")
        versions.append(RuleVersion(v["version"], vf, vu, tuple(comps)))
    ordered = sorted(versions, key=lambda x: x.valid_from)
    for a, b in zip(ordered, ordered[1:]):
        if a.valid_until is None or a.valid_until > b.valid_from:
            raise ReconError(f"rule versions {a.version} and {b.version} overlap", code="RECON_RULES_OVERLAP")
    if len({v.version for v in versions}) != len(versions):
        raise _rules_invalid("duplicate version id")
    return RuleBook(d["currency"], verified, d.get("synthetic") is True, tuple(ordered))


def apply_bps(amount_minor: int, bps: int, rounding: str) -> int:
    """Integer-only rate application. Sign is applied after rounding the magnitude."""
    if type(amount_minor) is not int or type(bps) is not int:
        raise ReconError("apply_bps takes ints only", code="RECON_RULES_INVALID")
    sign, mag = (-1 if amount_minor < 0 else 1), abs(amount_minor)
    q, r = divmod(mag * bps, BPS_DENOM)
    if rounding == "half_up":
        q += 1 if 2 * r >= BPS_DENOM else 0
    elif rounding == "ceil":
        q += 1 if r else 0
    elif rounding != "floor":
        raise ReconError(f"unknown rounding {rounding!r}", code="RECON_RULES_INVALID")
    return sign * q


def expected_settlement(order: dict[str, Any], rv: RuleVersion) -> dict[str, int]:
    sub = order["item_subtotal"].minor
    ship = order["shipping_fee_buyer"].minor
    sv = order["seller_voucher"].minor
    pv = order["platform_voucher"].minor
    bases = {"revenue": sub - sv, "buyer_paid": sub + ship - sv - pv}
    out: dict[str, int] = {}
    fees_so_far = 0
    for comp in rv.components:
        base = fees_so_far if comp.base == "fees" else bases[comp.base]
        out[comp.field] = apply_bps(base, comp.rate_bps, comp.rounding)
        if comp.base != "fees":
            fees_so_far += out[comp.field]
    out["payout_amount"] = bases["revenue"] - sum(out.values())
    return out


# ---- report --------------------------------------------------------------


KINDS = (
    "MISMATCH",
    "MISSING_SETTLEMENT",
    "DUPLICATE_SETTLEMENT",
    "DUPLICATE_ORDER",
    "ORPHAN_SETTLEMENT",
    "NO_RULE_VERSION",
    "CURRENCY_MISMATCH",
)


@dataclass(frozen=True, order=True)
class Discrepancy:
    order_id: str
    kind: str
    field: str
    source_file: str
    source_row: int
    rule_version: str | None
    expected_minor: int | None
    actual_minor: int | None
    currency: str


@dataclass(frozen=True)
class ReconReport:
    discrepancies: tuple[Discrepancy, ...]
    rule_versions: dict[str, str] = field(default_factory=dict)  # order_id -> version used
    clean_orders: tuple[str, ...] = ()

    def for_order(self, order_id: str) -> tuple[Discrepancy, ...]:
        return tuple(d for d in self.discrepancies if d.order_id == order_id)

    def to_dicts(self) -> list[dict[str, Any]]:
        return [asdict(d) for d in self.discrepancies]


def reconcile(orders: list[Record], settlements: list[Record], rules: RuleBook) -> ReconReport:
    out: list[Discrepancy] = []
    used: dict[str, str] = {}
    cur = rules.currency

    def add(o_id: str, kind: str, fld: str, rec: Record, rv: str | None, exp: int | None, act: int | None, c: str = cur) -> None:
        out.append(Discrepancy(o_id, kind, fld, rec.source_file, rec.source_row, rv, exp, act, c))

    by_order: dict[str, Record] = {}
    for o in sorted(orders, key=lambda r: (r.source_file, r.source_row)):
        oid = o.values["order_id"]
        if oid in by_order:
            add(oid, "DUPLICATE_ORDER", "order_row", o, None, None, None, o.values["currency"])
            continue
        by_order[oid] = o

    lines: dict[tuple[str, str], list[Record]] = defaultdict(list)
    for s in sorted(settlements, key=lambda r: (r.source_file, r.source_row)):
        sid = s.values["order_id"]
        if sid not in by_order:
            add(sid, "ORPHAN_SETTLEMENT", "settlement_row", s, None, None, s.values["payout_amount"].minor, s.values["currency"])
            continue
        lines[(sid, s.values["line_type"])].append(s)

    for oid, o in by_order.items():
        ov = o.values
        main = lines.get((oid, "order"), [])
        adjs = lines.get((oid, "adjustment"), [])
        currencies = {ov["currency"], *(s.values["currency"] for s in main + adjs)}
        if currencies != {cur}:
            bad = next((s for s in main + adjs if s.values["currency"] != cur), o)
            add(oid, "CURRENCY_MISMATCH", "currency", bad, None, None, None, ",".join(sorted(currencies)))
            continue
        rv = rules.select(ov["order_date"])
        if rv is None:
            add(oid, "NO_RULE_VERSION", "order_date", o, None, None, None)
            continue
        used[oid] = rv.version
        exp = expected_settlement(ov, rv)
        if not main:
            add(oid, "MISSING_SETTLEMENT", "payout_amount", o, rv.version, exp["payout_amount"], None)
        else:
            first = main[0]
            for extra in main[1:]:
                add(oid, "DUPLICATE_SETTLEMENT", "settlement_row", extra, rv.version, None, extra.values["payout_amount"].minor)
            for fld, want in exp.items():
                if fld not in first.values:
                    raise ReconError(f"rule field {fld!r} not in settlement schema", code="RECON_RULES_INVALID")
                got = first.values[fld].minor
                if got != want:
                    add(oid, "MISMATCH", fld, first, rv.version, want, got)
        refund = ov["refund_amount"].minor
        adj_total = sum(s.values["payout_amount"].minor for s in adjs)
        if refund or adjs:
            if adj_total != -refund:
                add(oid, "MISMATCH", "refund_adjustment", adjs[0] if adjs else o, rv.version, -refund, adj_total)

    flagged = {d.order_id for d in out}
    return ReconReport(tuple(sorted(out)), used, tuple(sorted(set(by_order) - flagged)))
