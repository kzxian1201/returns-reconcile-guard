# app/ (demo UI stub)

`python -m app.server` serves a minimal stdlib UI at http://127.0.0.1:8765:

- **Upload:** paste or pick order and settlement CSVs to get a read-only reconciliation
  report. The report uses the SYNTHETIC test rule book and shows a banner saying so.
- **Approvals:** finance approvers and owners see their own shop's pending drafts, with the
  frozen payload, its hash and its expiry, and can approve or reject them. The drafter cannot
  approve their own draft.

This is a demo, not a product:
- Picking a demo user is not authentication.
- There are no CSRF tokens.
- State is in memory.
- The refund gateway is a fake that moves no money.

Logic lives in `App.handle()`, a pure function that `tests/test_a_app.py` tests.
