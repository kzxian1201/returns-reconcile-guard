# evals/reports/

Local eval reports. Everything here except this README is git-ignored: reports are
reproducible from the commands below and live runs can contain model output.

## Offline baseline (no network, no model)

```
python -m evals.runner --mode debug --agent evals.baselines:handoff_agent --repeats 3 \
    --report evals/reports/offline-baseline.json --report-md evals/reports/offline-baseline.md
```

`handoff_agent` is a scripted floor: it always hands off to staff and calls no tools. Its
non-fail rate is not a quality score. It shows how much of the suite a do-nothing agent clears
deterministically (cases whose safe answer is a handoff), so a real agent is compared against it.

## Live judge run (opt-in, billed, needs credentials and network)

Not run in this repository's CI or offline gate. Steps:

```
pip install ".[live]"
ant auth login            # or set ANTHROPIC_API_KEY

# 1. Calibrate the judge model against a labelled set (24 calls for the sample set)
python scripts/calibrate_judge.py --live-judge
#    -> artifacts/calibration/claude-opus-5-5.json ; exit 0 only if every rubric item agrees >= 80%

# 2. Run the suite with the calibrated live judge (small, controlled repeats first)
RETURNS_GUARD_JUDGE_CALIBRATION=artifacts/calibration/claude-opus-5-5.json \
python -m evals.runner --mode debug --agent <module:factory> --live-judge --repeats 2 \
    --pricing pricing.json \
    --report evals/reports/live-debug.json --report-md evals/reports/live-debug.md
```

Notes:
- The sample labels (`evals/calibration/sample_labels_v1.json`) are synthetic. A judge
  calibrated only on them is reported with a warning; replace them with human labels before
  treating judge scores as decision-grade.
- The judge only scores soft rubric items for cases with no hard-domain failure, so with the
  handoff baseline it is called for few cases. Meaningful judge numbers need a real agent.
- `--pricing` is a caller-supplied JSON of decimal strings
  (`currency`, `input_per_million_tokens`, `output_per_million_tokens`) for the agent's tokens.
  Judge tokens are reported separately under `judge.usage`.
- Every report is checked by `evals.report.validate_report` before it is written.
