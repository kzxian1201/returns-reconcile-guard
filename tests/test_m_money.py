"""M-suite: integer minor units + currency; no floats anywhere money flows.

Money values are immutable, so "unchanged state" is asserted on the operands.
Money operations are pure and are not audited; error codes are asserted.
"""

from decimal import Decimal

import pytest

from core.canonical import payload_hash
from core.errors import MoneyError
from core.money import Money, exponent_of, register_currency
from tests.helpers import denied

pytestmark = pytest.mark.money


def test_m01_parse_string_to_minor_units():
    assert Money.parse("12.30", "MYR") == Money(1230, "MYR")
    assert Money.parse("1,234.5", "MYR") == Money(123450, "MYR")
    assert Money.parse("7", "USD") == Money(700, "USD")
    assert Money.parse("-0.01", "MYR") == Money(-1, "MYR")


@pytest.mark.parametrize("bad,code", [(12.3, "MONEY_FLOAT"), (0.1, "MONEY_FLOAT"), (float("nan"), "MONEY_FLOAT"), (True, "MONEY_TYPE")])
def test_m02_float_and_bool_rejected_in_constructor(bad, code):
    with denied(code, exc=MoneyError):
        Money(bad, "MYR")  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [12.3, 0.1, float("nan"), True])
def test_m02b_float_and_bool_rejected_in_parse(bad):
    with denied("MONEY_FLOAT", exc=MoneyError):
        Money.parse(bad, "MYR")  # type: ignore[arg-type]


def test_m03_no_silent_rounding():
    with denied("MONEY_PRECISION", exc=MoneyError):
        Money.parse("10.005", "MYR")
    with denied("MONEY_PRECISION", exc=MoneyError):
        Money.parse(Decimal("0.001"), "USD")


@pytest.mark.parametrize("bad", ["", "1.2.3", "RM10", "1,23.00", "1e3", " - 5", "12,3456"])
def test_m04_unparseable_strings_rejected(bad):
    with denied("MONEY_PARSE", exc=MoneyError):
        Money.parse(bad, "MYR")


def test_m05_mixed_currency_operations_rejected_operands_unchanged():
    a, b = Money(100, "MYR"), Money(100, "USD")
    with denied("MONEY_CURRENCY_MISMATCH", exc=MoneyError, state=lambda: (a, b)):
        a + b
    with denied("MONEY_CURRENCY_MISMATCH", exc=MoneyError, state=lambda: (a, b)):
        a < b
    with denied("MONEY_TYPE", exc=MoneyError):
        a + 1  # type: ignore[operator]


def test_m06_multiplication_only_by_int():
    m = Money(250, "MYR")
    assert m * 3 == Money(750, "MYR")
    with denied("MONEY_FLOAT", exc=MoneyError, state=lambda: m):
        m * 1.5
    with denied("MONEY_TYPE", exc=MoneyError, state=lambda: m):
        m * Decimal("1.5")


def test_m07_unknown_currency_rejected_and_registry_unchanged():
    with denied("MONEY_UNKNOWN_CURRENCY", exc=MoneyError):
        Money(1, "XXX")
    with denied("MONEY_UNKNOWN_CURRENCY", exc=MoneyError):
        Money(1, "myr")
    with denied("MONEY_REGISTRY_CONFLICT", exc=MoneyError, state=lambda: exponent_of("MYR")):
        register_currency("MYR", 0)
    with denied("MONEY_REGISTRY_INVALID", exc=MoneyError):
        register_currency("ab", 2)


def test_m08_round_trip_decimal_string():
    for s in ["0.00", "0.01", "12.30", "-99.99", "100000.00"]:
        assert Money.parse(s, "MYR").to_decimal_string() == s
    assert Money(5, "JPY").to_decimal_string() == "5"


def test_m09_float_in_hashed_payload_rejected():
    with denied("MONEY_FLOAT", exc=MoneyError):
        payload_hash({"refund": {"amount": 12.5}})
    assert payload_hash({"amount": Money(1250, "MYR")}) == payload_hash({"amount": Money(1250, "MYR")})


def test_m10_classic_float_drift_cannot_occur():
    total = Money.zero("MYR")
    for _ in range(10):
        total = total + Money.parse("0.10", "MYR")
    assert total == Money.parse("1.00", "MYR")
