# sidecar/ (experimental, outside the main gate)

Concept prototypes that are deliberately kept out of the refund chain:

- `labeling.py`: data-labeling export contract. Owner only, own shop only, consent required, redacted, declared labels, manifest and audit.
- `gateway.py`: shared model/tool gateway with routing. Session scope, policy-only cache, no resend or rollback of side-effecting tools, redaction before delivery and caching, model id on every reply.

Rules:
- Nothing in `core/`, `guardrails/`, `runtime/`, `packs/`, `evals/`, `app/` or `scripts/` may import `sidecar` (`scripts/check_repo.py`, check `sidecar_isolation`). The sidecar may import core types.
- Its contract tests are not in the main `testpaths`. Run them separately:

```
python -m pytest sidecar/tests
```

- Each prototype is tested against ADR 0004 (`docs/adr/0004-reference-integration-guardrails.md`).

Not implemented: storage, delivery, network backends, auth, quotas, a UI. Nothing here is production code.
