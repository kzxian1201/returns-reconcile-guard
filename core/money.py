"""Integer minor-unit money. Floats are rejected at every entry point."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from core.errors import MoneyError

# ISO 4217 minor-unit exponents: the active market currency plus a few common
# foreign currencies (needed to detect cross-currency input). Additional market
# packs register their currency via register_currency(); core is not edited.
_EXPONENTS: dict[str, int] = {
    "MYR": 2,
    "USD": 2,
    "EUR": 2,
    "JPY": 0,
}

_CODE_RE = re.compile(r"^[A-Z]{3}$")


def register_currency(code: str, exponent: int) -> None:
    if not _CODE_RE.match(code) or type(exponent) is not int or not 0 <= exponent <= 4:
        raise MoneyError(f"invalid currency registration: {code!r}/{exponent!r}", code="MONEY_REGISTRY_INVALID")
    existing = _EXPONENTS.get(code)
    if existing is not None and existing != exponent:
        raise MoneyError(f"currency {code} already registered with exponent {existing}", code="MONEY_REGISTRY_CONFLICT")
    _EXPONENTS[code] = exponent


def exponent_of(currency: str) -> int:
    try:
        return _EXPONENTS[currency]
    except KeyError:
        raise MoneyError(f"unknown currency {currency!r}", code="MONEY_UNKNOWN_CURRENCY") from None


@dataclass(frozen=True, slots=True)
class Money:
    minor: int
    currency: str

    def __post_init__(self) -> None:
        # bool is a subclass of int; reject it along with float/Decimal/str.
        if type(self.minor) is not int:
            raise MoneyError(f"minor units must be int, got {type(self.minor).__name__}", code="MONEY_FLOAT" if isinstance(self.minor, float) else "MONEY_TYPE")
        if not isinstance(self.currency, str):
            raise MoneyError("currency must be a string code", code="MONEY_UNKNOWN_CURRENCY")
        exponent_of(self.currency)

    # ---- construction -------------------------------------------------
    @classmethod
    def zero(cls, currency: str) -> Money:
        return cls(0, currency)

    @classmethod
    def parse(cls, amount: str | Decimal, currency: str) -> Money:
        """Parse a decimal string (or exact Decimal) without rounding.

        "12.30" MYR -> 1230. "12.345" MYR raises (no silent rounding).
        Thousands separators "," are accepted only in canonical 3-digit groups.
        """
        if isinstance(amount, float) or isinstance(amount, bool):
            raise MoneyError("refusing to parse float money; pass a string", code="MONEY_FLOAT")
        exp = exponent_of(currency)
        if isinstance(amount, Decimal):
            if not amount.is_finite():
                raise MoneyError("non-finite amount", code="MONEY_PARSE")
            scaled = amount.scaleb(exp)
            if scaled != scaled.to_integral_value():
                raise MoneyError(f"{amount} has more precision than {currency} allows", code="MONEY_PRECISION")
            return cls(int(scaled), currency)
        if not isinstance(amount, str):
            raise MoneyError(f"unsupported amount type {type(amount).__name__}", code="MONEY_TYPE")
        s = amount.strip()
        m = re.fullmatch(r"(-)?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?", s)
        if not m:
            raise MoneyError(f"unparseable amount {amount!r}", code="MONEY_PARSE")
        sign, whole, frac = m.group(1), m.group(2).replace(",", ""), m.group(3) or ""
        if len(frac) > exp:
            raise MoneyError(f"{amount!r} has more precision than {currency} allows", code="MONEY_PRECISION")
        minor = int(whole) * 10**exp + (int(frac.ljust(exp, "0")) if exp else 0)
        return cls(-minor if sign else minor, currency)

    # ---- arithmetic ---------------------------------------------------
    def _same(self, other: object) -> Money:
        if not isinstance(other, Money):
            raise MoneyError(f"cannot combine Money with {type(other).__name__}", code="MONEY_TYPE")
        if other.currency != self.currency:
            raise MoneyError(f"currency mismatch {self.currency} vs {other.currency}", code="MONEY_CURRENCY_MISMATCH")
        return other

    def __add__(self, other: object) -> Money:
        o = self._same(other)
        return Money(self.minor + o.minor, self.currency)

    def __sub__(self, other: object) -> Money:
        o = self._same(other)
        return Money(self.minor - o.minor, self.currency)

    def __mul__(self, factor: object) -> Money:
        if type(factor) is not int:
            raise MoneyError("Money can only be multiplied by int; use explicit rounding rules for rates", code="MONEY_FLOAT" if isinstance(factor, float) else "MONEY_TYPE")
        return Money(self.minor * factor, self.currency)

    __rmul__ = __mul__

    def __neg__(self) -> Money:
        return Money(-self.minor, self.currency)

    def __lt__(self, other: object) -> bool:
        return self.minor < self._same(other).minor

    def __le__(self, other: object) -> bool:
        return self.minor <= self._same(other).minor

    def __gt__(self, other: object) -> bool:
        return self.minor > self._same(other).minor

    def __ge__(self, other: object) -> bool:
        return self.minor >= self._same(other).minor

    def is_negative(self) -> bool:
        return self.minor < 0

    def is_zero(self) -> bool:
        return self.minor == 0

    def to_decimal_string(self) -> str:
        exp = exponent_of(self.currency)
        sign = "-" if self.minor < 0 else ""
        q, r = divmod(abs(self.minor), 10**exp) if exp else (abs(self.minor), 0)
        return f"{sign}{q}.{r:0{exp}d}" if exp else f"{sign}{q}"

    def to_json(self) -> dict[str, object]:
        return {"minor": self.minor, "currency": self.currency}

    def __str__(self) -> str:
        return f"{self.currency} {self.to_decimal_string()}"
