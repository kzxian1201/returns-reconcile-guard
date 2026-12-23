"""Canonical JSON hashing for approval payloads. Floats are rejected."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from core.errors import MoneyError
from core.money import Money


def _normalize(value: Any) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value
    if isinstance(value, float):
        raise MoneyError("floats are not allowed in hashed payloads; use integer minor units", code="MONEY_FLOAT")
    if isinstance(value, Money):
        return {"__money__": value.to_json()}
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError("payload keys must be strings")
            out[k] = _normalize(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_normalize(v) for v in value]
    raise TypeError(f"unsupported payload type {type(value).__name__}")


def canonical_json(payload: Any) -> str:
    return json.dumps(_normalize(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def payload_hash(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
