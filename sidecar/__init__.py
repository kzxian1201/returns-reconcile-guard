"""Experimental sidecar prototypes. Not part of the refund chain.

Main-repo code (core, guardrails, runtime, packs, evals, app, scripts) must never
import this package; scripts/check_repo.py enforces that. The sidecar may depend on
core types (ServerSession, AuditLog), never the other way round.
"""
