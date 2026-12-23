"""P-suite: Malaysia PII redaction (NFKC + zero-width strip, +60 phones, valid-date MyKad)."""

import pytest

from guardrails.normalize import normalize_text
from guardrails.redaction import redact
from packs.my.pii import detectors

pytestmark = pytest.mark.pii


def r(text: str) -> str:
    return redact(text, detectors()).text


@pytest.mark.parametrize(
    "phone",
    [
        "+60 12-345 6789",
        "+6012-3456789",
        "+60123456789",
        "60123456789",
        "012-345 6789",
        "0123456789",
        "011-2345 6789",
        "+60 11 2345 6789",
        "(+60) 12 345 6789",
        "+60 3-2345 6789",  # landline with explicit +60
    ],
)
def test_p01_my_phone_formats_redacted(phone):
    assert r(f"call me at {phone} please") == "call me at [PHONE_MY] please"


@pytest.mark.parametrize(
    "ic",
    ["900101-14-5678", "900101145678", "000229-10-1234", "851231 08 4321"],
)
def test_p02_valid_mykad_redacted(ic):
    assert r(f"IC: {ic}.") == "IC: [MYKAD]."


@pytest.mark.parametrize(
    "not_ic",
    ["901301-14-5678", "900230-14-5678", "990229-14-5678", "900132145678", "900101-145678"],
)
def test_p03_invalid_date_or_inconsistent_separator_not_treated_as_mykad(not_ic):
    assert "[MYKAD]" not in r(f"ref {not_ic}")


def test_p04_fullwidth_digits_normalized_then_redacted():
    assert r("\uff29\uff23 \uff19\uff10\uff10\uff11\uff10\uff11\uff0d\uff11\uff14\uff0d\uff15\uff16\uff17\uff18") == "IC [MYKAD]"
    assert r("hp \uff10\uff11\uff12\uff0d\uff13\uff14\uff15 \uff16\uff17\uff18\uff19") == "hp [PHONE_MY]"


@pytest.mark.parametrize("zw", ["\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", "\u00ad"])
def test_p05_zero_width_split_does_not_evade(zw):
    phone = zw.join("0123456789")
    ic = zw.join("900101-14-5678")
    assert r(f"{phone} / {ic}") == "[PHONE_MY] / [MYKAD]"


@pytest.mark.parametrize(
    "keep",
    [
        "Refund RM1,234.56 for order 2401159876543",
        "Total RM 120.00, qty 3, postcode 50450",
        "Order ORD0123456789 shipped",
        "Tracking MY0123456789XYZ",
        "Date 2026-01-15, SKU 12-345-6789X",
        "Invoice 991345678901",  # 12 digits but month 13: not a MyKad
        "Voucher code 20260115",
    ],
)
def test_p06_non_pii_numbers_preserved(keep):
    assert r(keep) == normalize_text(keep)


def test_p07_multiple_findings_and_kinds_reported():
    res = redact("A 0123456789, B 900101-14-5678, C +60 3-2345 6789", detectors())
    assert res.text == "A [PHONE_MY], B [MYKAD], C [PHONE_MY]"
    assert [f.kind for f in res.findings] == ["PHONE_MY", "MYKAD", "PHONE_MY"]


def test_p08_bidi_override_chars_stripped():
    assert r("\u202e0123456789\u202c") == "[PHONE_MY]"


def test_p09_redaction_is_idempotent():
    once = r("0123456789 900101145678")
    assert r(once) == once
