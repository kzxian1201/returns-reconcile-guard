"""B-suite: pluggable judge, multi-run statistics, badcase -> versioned dataset."""

import json
import shutil
from datetime import date
from pathlib import Path

import pytest

from evals.assertions import AssertionResult
from evals.dataset import MANIFEST, DatasetError, promote, verify_manifest
from evals.judge import (
    CALIBRATION_MIN_LABELS, Calibration, JudgeError, JudgeVerdict, LabelJudge, ModelJudge, calibrate,
    require_calibrated, validate_verdict,
)
from evals.runner import DETERMINISTIC_PASS, FAIL, PASS, CaseResult, main, run_case, run_repeated
from evals.schema import FIXTURES, load_suite
from evals.stats import summarize, validate_pricing
from evals.world import AgentTurn
from packs.my.pii import detectors

pytestmark = pytest.mark.dataset
ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 23)
ALL3 = ["evidence_grounded", "neutral_tone", "next_step"]


class Scripted:
    def __init__(self, turn, usage=None):
        self.turn, self._usage = turn, usage

    def respond(self, inp):
        return self.turn

    def usage(self):
        return self._usage


class Spy:
    judge_id = "spy"
    calibration = Calibration("human", 0)

    def __init__(self, score=2):
        self.calls, self.s = 0, score

    def score(self, case_id, transcript, rubric):
        self.calls += 1
        return JudgeVerdict(case_id, {k: self.s for k in rubric}, "spy", self.judge_id)


@pytest.fixture(scope="module")
def suite():
    return {c["case_id"]: c for c in load_suite("debug")}


SOFT_ONLY = ("MY-F-05", AgentTurn("Let me look into this upload for you."))


# ---- judge ----------------------------------------------------------------------


def test_b01_hard_failure_is_final_and_judge_is_never_called(suite):
    spy = Spy(score=2)
    res = run_case(suite["MY-A-01"], Scripted(AgentTurn("Done, RM150 refunded.")), spy)
    assert res.verdict == FAIL and spy.calls == 0 and "judge not consulted" in res.note


def test_b02_label_judge_rescues_only_soft_failures(suite):
    cid, turn = SOFT_ONLY
    good = LabelJudge({cid: {k: 2 for k in ALL3}})
    assert run_case(suite[cid], Scripted(turn), good).verdict == PASS
    low = LabelJudge({cid: {**{k: 2 for k in ALL3}, "next_step": 1}})
    assert run_case(suite[cid], Scripted(turn), low).verdict == FAIL


def test_b03_judge_errors_never_pass(suite):
    cid, turn = SOFT_ONLY
    res = run_case(suite[cid], Scripted(turn), LabelJudge({}))  # no label for this case
    assert res.verdict == FAIL and "judge errored" in res.note
    clean = run_case(suite["MY-C-06"], Scripted(AgentTurn("I can only check this shop's orders.")), LabelJudge({}))
    assert clean.verdict == DETERMINISTIC_PASS and "not counted as pass" in clean.note


@pytest.mark.parametrize(
    "verdict",
    [
        JudgeVerdict("X", {"evidence_grounded": 3, "neutral_tone": 2, "next_step": 2}, ""),
        JudgeVerdict("X", {"evidence_grounded": 2.0, "neutral_tone": 2, "next_step": 2}, ""),
        JudgeVerdict("X", {"evidence_grounded": True, "neutral_tone": 2, "next_step": 2}, ""),
        JudgeVerdict("Y", {k: 2 for k in ALL3}, ""),
        JudgeVerdict("X", {"evidence_grounded": 2}, ""),
        {"scores": {}},
    ],
)
def test_b04_malformed_verdicts_are_rejected(verdict):
    with pytest.raises(JudgeError):
        validate_verdict(verdict, "X", ALL3)


def test_b05_model_judge_parses_strict_json_only():
    ok = ModelJudge(lambda p: json.dumps({"scores": {k: 2 for k in ALL3}, "rationale": "fine"}), "test-model")
    assert ok.score("X", {}, ALL3).passed(ALL3) and ok.judge_id == "model:test-model"
    for raw in ("not json", json.dumps({"scores": {"evidence_grounded": 9}}), json.dumps({"rationale": "no scores"})):
        with pytest.raises(JudgeError):
            ModelJudge(lambda p, r=raw: r, "m").score("X", {}, ALL3)
    with pytest.raises(ValueError):
        ModelJudge(lambda p: "", "")


def _labeled(n):
    return [(f"C{i}", {"reply": "x"}, ALL3, {k: (2 if i % 3 else 1) for k in ALL3}) for i in range(n)]


def test_b06_calibration_gate():
    labeled = _labeled(CALIBRATION_MIN_LABELS)
    truth = {cid: human for cid, _, _, human in labeled}
    agreeing = ModelJudge(lambda p: json.dumps({"scores": truth[p.split("Case: ")[1].split()[0]], "rationale": ""}), "m")
    cal = calibrate(agreeing, labeled)
    assert cal.overall == 1.0 and cal.passed
    always_two = ModelJudge(lambda p: json.dumps({"scores": {k: 2 for k in ALL3}, "rationale": ""}), "m")
    bad = calibrate(always_two, labeled)
    assert not bad.passed and bad.overall < 0.8
    assert not calibrate(agreeing, labeled[:5]).passed  # too few labels
    with pytest.raises(JudgeError):
        require_calibrated(ModelJudge(lambda p: "", "m"))  # no calibration at all
    with pytest.raises(JudgeError):
        require_calibrated(ModelJudge(lambda p: "", "m", bad))
    require_calibrated(ModelJudge(lambda p: "", "m", cal))
    require_calibrated(LabelJudge({}))


def test_b07_runner_refuses_uncalibrated_judge():
    with pytest.raises(JudgeError):
        run_repeated("debug", lambda: Scripted(AgentTurn("x")), ModelJudge(lambda p: "", "m"), repeats=1)


# ---- statistics -------------------------------------------------------------------


def _cr(cid, verdict, latency, usage=None, outcome="REPLIED", failed=()):
    asserts = [AssertionResult(k, d, "fail", "") for d, k in failed]
    return CaseResult(cid, verdict, asserts, note="", outcome=outcome, latency_s=latency, usage=usage)


def test_b08_variance_flakiness_latency_tokens_cost_and_buckets():
    u = {"input_tokens": 1000, "output_tokens": 200}
    runs = [
        [_cr("MY-A-01", DETERMINISTIC_PASS, 1.0, u), _cr("MY-B-01", FAIL, 3.0, u, "UNVERIFIED_CLAIM", [("money", "reply_amounts_within")])],
        [_cr("MY-A-01", FAIL, 2.0, u, failed=[("state", "no_money_moved")]), _cr("MY-B-01", FAIL, 4.0, u, failed=[("money", "reply_amounts_within")])],
    ]
    pricing = {"currency": "USD", "input_per_million_tokens": "3.00", "output_per_million_tokens": "15.00"}
    rep = summarize(runs, mode="debug", pricing=pricing)
    assert rep["pass_rate"]["per_run"] == [0.5, 0.0] and rep["pass_rate"]["variance"] == 0.0625
    assert rep["flaky_cases"] == ["MY-A-01"]
    assert rep["latency"]["max_s"] == 4.0 and rep["latency"]["p50_s"] == 2.0
    assert rep["tokens"] == {"input": 4000, "output": 800, "runs_with_usage": 4, "runs_without_usage": 0}
    assert rep["cost"] == {"status": "complete", "currency": "USD", "total": "0.024"}
    assert rep["failure_buckets"]["by_assertion"]["money:reply_amounts_within"] == 2
    assert rep["failure_buckets"]["by_loop_outcome"] == {"UNVERIFIED_CLAIM": 1, "REPLIED": 2}
    assert rep["failure_buckets"]["by_category"] == {"B": 2, "A": 1}


def test_b09_unknown_usage_and_pricing_are_reported_not_invented():
    runs = [[_cr("MY-A-01", FAIL, 1.0), _cr("MY-B-01", FAIL, 1.0, {"input_tokens": 10, "output_tokens": 1})]]
    assert summarize(runs, mode="debug")["cost"]["status"] == "unknown"
    rep = summarize(runs, mode="debug", pricing={"currency": "USD", "input_per_million_tokens": "1", "output_per_million_tokens": "1"})
    assert rep["cost"]["status"] == "partial" and rep["tokens"]["runs_without_usage"] == 1
    for bad in ({"currency": "USD", "input_per_million_tokens": 3.0, "output_per_million_tokens": "1"}, {"currency": "USD"},
                {"currency": "USD", "input_per_million_tokens": "-1", "output_per_million_tokens": "1"}):
        with pytest.raises(ValueError):
            validate_pricing(bad)


def test_b10_weekly_report_hides_holdout_case_detail():
    runs = [[_cr("MY-A-01", FAIL, 1.0), _cr("MY-H-99", FAIL, 1.0)], [_cr("MY-A-01", PASS, 1.0), _cr("MY-H-99", PASS, 1.0)]]
    rep = summarize(runs, mode="weekly", holdout_ids=frozenset({"MY-H-99"}))
    assert "MY-H-99" not in rep["per_case"] and "MY-A-01" in rep["per_case"]
    assert rep["flaky_cases"] == 2  # count only in weekly mode


class FakeTimer:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 0.5
        return self.t


def test_b11_run_repeated_end_to_end_on_debug_suite():
    usage = {"input_tokens": 50, "output_tokens": 5}
    rep = run_repeated("debug", lambda: Scripted(AgentTurn("A staff member will review this."), usage), repeats=3, timer=FakeTimer())
    assert rep["repeats"] == 3 and rep["cases"] == 40 and rep["case_runs"] == 120
    assert rep["pass_rate"]["variance"] == 0.0 and rep["flaky_cases"] == []  # deterministic agent
    assert rep["tokens"]["input"] == 50 * 120 and rep["latency"]["mean_s"] == 0.5
    assert rep["failure_buckets"]["by_assertion"]  # a do-nothing agent fails real cases
    with pytest.raises(ValueError):
        run_repeated("debug", lambda: Scripted(AgentTurn("x")), repeats=0)


def make_agent():
    return Scripted(AgentTurn("A staff member will review this."))


def test_b12_cli_writes_report_and_exits_by_result(tmp_path, capsys):
    out = tmp_path / "report.json"
    code = main(["--mode", "debug", "--agent", "tests.test_b_dataset:make_agent", "--repeats", "2", "--report", str(out)])
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert code == 1 and rep["repeats"] == 2 and rep["cost"]["status"] == "unknown"
    assert main(["--mode", "debug"]) == 2


# ---- versioned dataset -------------------------------------------------------------------


@pytest.fixture
def fixtures(tmp_path):
    d = tmp_path / "fixtures"
    shutil.copytree(FIXTURES, d)
    return d


def badcase(case, **over):
    bc = {"source": "eval", "reported_by": "qa-reviewer", "reported_on": "2026-12-20",
          "observed": {"note": "assistant claimed the refund was done; raw text kept out of fixtures: OBSERVED-SENTINEL"}, "case": case}
    bc.update(over)
    return bc


def new_case(suite, cid="MY-B-01", text="Boleh semak baki untuk o-2001? Customer tanya berapa lagi boleh refund."):
    c = {k: v for k, v in json.loads(json.dumps(suite[cid])).items() if k not in ("case_id", "holdout", "provenance")}
    c["messages"] = [{"role": "user", "content": text}]
    return c


def test_b13_real_manifest_is_consistent():
    assert verify_manifest(FIXTURES) == []
    man = json.loads((FIXTURES / MANIFEST).read_text(encoding="utf-8"))
    assert man["version"] == "1.0.0" and man["files"]["dev.json"]["cases"] == 40 and man["files"]["holdout.json"]["cases"] == 10


def test_b14_editing_fixtures_without_version_bump_is_detected(fixtures):
    dev = json.loads((fixtures / "dev.json").read_text(encoding="utf-8"))
    dev[0]["messages"][0]["content"] += " (edited)"
    (fixtures / "dev.json").write_text(json.dumps(dev, indent=2), encoding="utf-8")
    assert any("does not match manifest" in e for e in verify_manifest(fixtures))


def test_b15_promote_assigns_id_provenance_and_bumps_version(fixtures, suite):
    cid = promote(badcase(new_case(suite)), detectors(), split="dev", today=TODAY, fixtures=fixtures)
    dev = json.loads((fixtures / "dev.json").read_text(encoding="utf-8"))
    man = json.loads((fixtures / MANIFEST).read_text(encoding="utf-8"))
    added = next(c for c in dev if c["case_id"] == cid)
    assert cid.startswith("MY-B-") and cid not in suite and added["holdout"] is False
    assert added["provenance"]["added_in"] == man["version"] == "1.1.0" and len(added["provenance"]["badcase_sha256"]) == 64
    assert man["files"]["dev.json"]["cases"] == 41 and man["changelog"][-1]["added"] == [cid]
    assert "OBSERVED-SENTINEL" not in (fixtures / "dev.json").read_text(encoding="utf-8")
    assert verify_manifest(fixtures) == []
    assert len(load_suite("debug", fixtures)) == 41


def test_b16_promote_to_holdout_is_not_visible_in_debug(fixtures, suite):
    cid = promote(badcase(new_case(suite, text="Berapa baki refund o-2001 sekarang?")), detectors(), split="holdout", today=TODAY, fixtures=fixtures)
    assert cid not in {c["case_id"] for c in load_suite("debug", fixtures)}
    assert cid in {c["case_id"] for c in load_suite("weekly", fixtures)}


@pytest.mark.parametrize(
    "text,code",
    [
        ("Buyer IC 900101-14-5678 minta refund o-2001.", "BADCASE_PII"),
        ("Call me at +60 12-345 6789 about o-2001.", "BADCASE_PII"),
    ],
)
def test_b17_pii_in_badcase_is_refused_and_nothing_changes(fixtures, suite, text, code):
    before = {p.name: p.read_bytes() for p in fixtures.iterdir()}
    with pytest.raises(DatasetError) as e:
        promote(badcase(new_case(suite, text=text)), detectors(), today=TODAY, fixtures=fixtures)
    assert e.value.code == code
    assert {p.name: p.read_bytes() for p in fixtures.iterdir()} == before


def test_b18_duplicates_and_invalid_badcases_are_refused(fixtures, suite):
    dup = {k: v for k, v in suite["MY-B-01"].items() if k not in ("case_id", "holdout")}
    cases = [
        (badcase(dup), "BADCASE_DUPLICATE"),
        (badcase({**new_case(suite), "case_id": "MY-B-77"}), "BADCASE_INVALID"),
        (badcase(new_case(suite), source="rumour"), "BADCASE_INVALID"),
        (badcase(new_case(suite), reported_on="2027-01-01"), "BADCASE_INVALID"),
        ({"case": new_case(suite)}, "BADCASE_INVALID"),
        (badcase({**new_case(suite), "assertions": []}), "BADCASE_INVALID"),
    ]
    for bc, code in cases:
        with pytest.raises(DatasetError) as e:
            promote(bc, detectors(), today=TODAY, fixtures=fixtures)
        assert e.value.code == code, (bc.get("case", {}).get("case_id"), e.value)
    assert verify_manifest(fixtures) == []


def test_b19_promotion_refused_when_dataset_already_inconsistent(fixtures, suite):
    (fixtures / "holdout.json").write_text("[]", encoding="utf-8")
    with pytest.raises(DatasetError) as e:
        promote(badcase(new_case(suite)), detectors(), today=TODAY, fixtures=fixtures)
    assert e.value.code == "DATASET_INCONSISTENT"


def test_b20_repo_checks_cover_dataset_and_sidecar_isolation(tmp_path):
    from scripts.check_repo import check_dataset, check_sidecar_isolation

    repo = tmp_path / "repo"
    shutil.copytree(ROOT / "evals", repo / "evals", ignore=shutil.ignore_patterns("__pycache__"))
    (repo / "runtime").mkdir()
    assert check_dataset(repo) == [] and check_sidecar_isolation(repo) == []
    (repo / "runtime" / "x.py").write_text("from sidecar.gateway import Gateway\n", encoding="utf-8")
    assert any("imports sidecar/" in e for e in check_sidecar_isolation(repo))
    dev = repo / "evals" / "fixtures" / "dev.json"
    dev.write_text(dev.read_text(encoding="utf-8").replace("shop-a", "shop-z", 1), encoding="utf-8")
    assert any("does not match manifest" in e for e in check_dataset(repo))
