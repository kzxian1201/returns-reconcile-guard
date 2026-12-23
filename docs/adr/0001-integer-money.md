# ADR 0001: Integer minor-unit money

Status: accepted (Phase 1)

Decision: represent all amounts as `Money(minor: int, currency: str)`. Reject floats and
bools at construction, parsing, multiplication, and payload hashing. Parsing never rounds;
excess precision is an error.

Consequence: fee/tax rates must be expressed as integers (basis points) with a named
rounding rule per rule version (Phase 3).
