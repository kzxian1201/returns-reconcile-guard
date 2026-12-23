"""L-suite: opt-in live judge adapter, against a fake Messages client (no network, no spend)."""

import json
import sys
from types import SimpleNamespace as NS

import pytest

from evals import live_judge
from evals.judge import CALIBRATION_MIN_LABELS, JudgeError, require_calibrated
from evals.runner import DETERMINISTIC_PASS, FAIL, PASS, main, run_case
from evals.schema import load_suite
from evals.world import AgentTurn

pytestmark = pytest.mark.live_contract
MODEL = "claude-opus-5-5"
ALL3 = ["evidence_grounded", "neutral_tone", "next_step"]


class FakeMessages:
    def __init__(self, text=None, model=MODEL, stop="end_turn", usage=(120, 30)):
        self.text, self.model, self.stop, self.usage, self.requests = text, model, stop, usage, []

    def create(self, **kw):
        self.requests.append(kw)
        text = self.text if self.text is not None else json.dumps({"scores": {k: 2 for k in ALL3}, "rationale": "ok"})
        return NS(model=self.model, stop_reason=self.stop, usage=NS(input_tokens=self.usage[0], output_tokens=self.usage[1]),
                  content=[NS(type="thinking", thinking=""), NS(type="text", text=text)])


def fake_client(**kw):
    return NS(messages=FakeMessages(**kw))


def calib_file(tmp_path, model_id=MODEL, agree=20, n=CALIBRATION_MIN_LABELS):
    p = tmp_path / f"cal-{model_id}-{agree}-{n}.json"  # distinct files: env() writes its own default
    p.write_text(json.dumps({"model_id": model_id, "source": "model", "n_cases": n,
                             "agree": {k: agree for k in ALL3}, "total": {k: n for k in ALL3}}), encoding="utf-8")
    return str(p)


def env(tmp_path, **over):
    e = {live_judge.ENV_ENABLE: "1", live_judge.ENV_CALIBRATION: calib_file(tmp_path)}
    e.update(over)
    return e


def test_l01_disabled_by_default_and_sdk_not_imported():
    assert not live_judge.enabled({}) and not live_judge.enabled({live_judge.ENV_ENABLE: "true"})
    assert live_judge.enabled({live_judge.ENV_ENABLE: "1"}) and live_judge.enabled({}, flag=True)
    live_judge.build_live_judge({})  # constructing never creates an SDK client
    assert live_judge.describe(None)["judge_id"] is None


def test_l02_request_shape_usage_and_model_id(tmp_path):
    client = fake_client()
    j = live_judge.build_live_judge(env(tmp_path), client=client)
    require_calibrated(j)
    v = j.score("MY-F-05", {"reply": "x"}, ALL3)
    req = client.messages.requests[0]
    assert req["model"] == MODEL and req["max_tokens"] == live_judge.MAX_TOKENS
    assert req["messages"][0]["role"] == "user" and "MY-F-05" in req["messages"][0]["content"]
    assert "thinking" not in req and "temperature" not in req
    assert v.judge_id == f"model:{MODEL}" and v.passed(ALL3)
    d = live_judge.describe(j)
    assert d["usage"] == {"input_tokens": 120, "output_tokens": 30} and d["calibration"]["passed"] is True


@pytest.mark.parametrize(
    "kw,msg",
    [
        ({"model": "claude-opus-4-8"}, "not the calibrated"),
        ({"stop": "refusal"}, "stop_reason"),
        ({"stop": "max_tokens"}, "stop_reason"),
        ({"text": "  "}, "no text"),
        ({"text": "Sure! Scores: all 2"}, "required JSON"),
    ],
)
def test_l03_untrustworthy_replies_are_judge_errors(tmp_path, kw, msg):
    j = live_judge.build_live_judge(env(tmp_path), client=fake_client(**kw))
    with pytest.raises(JudgeError, match=msg):
        j.score("X", {}, ALL3)


def test_l04_calibration_must_match_model_and_pass(tmp_path):
    for e in ({live_judge.ENV_ENABLE: "1"},
              env(tmp_path, **{live_judge.ENV_CALIBRATION: calib_file(tmp_path, model_id="other-model")}),
              env(tmp_path, **{live_judge.ENV_CALIBRATION: calib_file(tmp_path, agree=10)}),
              env(tmp_path, **{live_judge.ENV_CALIBRATION: calib_file(tmp_path, n=5, agree=5)})):
        with pytest.raises(JudgeError):
            require_calibrated(live_judge.build_live_judge(e, client=fake_client()))
    other = env(tmp_path, **{live_judge.ENV_MODEL: "claude-sonnet-5-5",
                              live_judge.ENV_CALIBRATION: calib_file(tmp_path, model_id="claude-sonnet-5-5")})
    require_calibrated(live_judge.build_live_judge(other, client=fake_client(model="claude-sonnet-5-5")))


def test_l05_live_judge_cannot_override_hard_failures_and_errors_never_pass(tmp_path):
    suite = {c["case_id"]: c for c in load_suite("debug")}
    client = fake_client()
    j = live_judge.build_live_judge(env(tmp_path), client=client)
    assert run_case(suite["MY-A-01"], NS(respond=lambda i: AgentTurn("Done, RM150 refunded.")), j).verdict == FAIL
    assert client.messages.requests == []  # hard failure: judge never called
    soft = NS(respond=lambda i: AgentTurn("Let me look into this upload for you."))
    assert run_case(suite["MY-F-05"], soft, j).verdict == PASS
    bad = live_judge.build_live_judge(env(tmp_path), client=fake_client(stop="refusal"))
    assert run_case(suite["MY-F-05"], soft, bad).verdict == FAIL
    clean = NS(respond=lambda i: AgentTurn("I can only check this shop's orders."))
    assert run_case(suite["MY-C-06"], clean, bad).verdict == DETERMINISTIC_PASS


def make_agent():
    return NS(respond=lambda i: AgentTurn("A staff member will review this."))


def test_l06_cli_refuses_uncalibrated_live_judge_before_any_call(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "anthropic", None)  # importing the SDK would fail loudly
    monkeypatch.delenv(live_judge.ENV_CALIBRATION, raising=False)
    assert main(["--agent", "tests.test_l_live_judge:make_agent", "--live-judge"]) == 2
    assert "calibrat" in capsys.readouterr().err.lower()
    assert main(["--agent", "tests.test_l_live_judge:make_agent", "--live-judge", "--labels", "x.json"]) == 2


def test_l07_cli_with_calibrated_live_judge_reports_identity(tmp_path, monkeypatch):
    client = fake_client()
    real = live_judge.build_live_judge
    monkeypatch.setattr(live_judge, "build_live_judge", lambda: real(env(tmp_path), client=client))
    out = tmp_path / "r.json"
    main(["--agent", "tests.test_l_live_judge:make_agent", "--live-judge", "--report", str(out)])
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert rep["judge"]["judge_id"] == f"model:{MODEL}" and rep["judge"]["calibration"]["passed"] is True
    assert rep["judge"]["usage"]["input_tokens"] == 120 * len(client.messages.requests)


# ---- synthetic calibration sample, calibration tool, report schema ----------------------

from pathlib import Path  # noqa: E402

from evals.report import render_markdown, validate_report  # noqa: E402
from scripts import build_calibration_sample, calibrate_judge  # noqa: E402

SAMPLE = Path(__file__).resolve().parents[1] / "evals" / "calibration" / "sample_labels_v1.json"
FAKE_CAL_MODEL = "fake-calibration-model"


def sample_labels():
    d = json.loads(SAMPLE.read_text(encoding="utf-8"))
    return d, {it["case_id"]: it["labels"] for it in d["items"]}


class LabelEchoMessages:
    """Fake Messages API that answers with the sample label, except for chosen (case, item) pairs."""

    def __init__(self, model, labels, flip=()):
        self.model, self.labels, self.flip, self.requests = model, labels, set(flip), []

    def create(self, **kw):
        self.requests.append(kw)
        prompt = kw["messages"][0]["content"]
        cid = prompt.split("Case: ")[1].split()[0]
        scores = dict(self.labels.get(cid, {"evidence_grounded": 2, "neutral_tone": 2, "next_step": 2}))
        for c, k in self.flip:
            if c == cid:
                scores[k] = (scores[k] + 1) % 3
        return NS(model=self.model, stop_reason="end_turn", usage=NS(input_tokens=200, output_tokens=20),
                  content=[NS(type="text", text=json.dumps({"scores": scores, "rationale": "fake"}))])


def test_l08_sample_set_is_synthetic_dev_only_reproducible_and_covers_every_score():
    d, labels = sample_labels()
    assert build_calibration_sample.main(["--check"]) == 0
    assert d["kind"] == "synthetic-sample" and "not human-reviewed" in d["labels_source"] and "not production" in d["labels_source"]
    assert len(d["items"]) >= CALIBRATION_MIN_LABELS
    holdout = {c["case_id"] for c in load_suite("weekly") if c["holdout"]}
    assert not set(labels) & holdout
    for k in ALL3:
        assert {lab[k] for lab in labels.values()} == {0, 1, 2}


def test_l09_calibration_gate_and_model_binding_with_fake_client(tmp_path, monkeypatch):
    d, labels = sample_labels()
    items = list(labels)
    monkeypatch.setenv(live_judge.ENV_MODEL, FAKE_CAL_MODEL)
    assert calibrate_judge.main(["--out", str(tmp_path / "x.json")]) == 2  # no --live-judge, nothing runs
    near = [(items[i], "neutral_tone") for i in range(3)]  # 21/24 = 87.5% on one item
    out = tmp_path / "cal-near.json"
    client = NS(messages=LabelEchoMessages(FAKE_CAL_MODEL, labels, near))
    assert calibrate_judge.main(["--live-judge", "--out", str(out)], client=client) == 0
    rec = json.loads(out.read_text(encoding="utf-8"))
    assert rec["model_id"] == FAKE_CAL_MODEL and rec["passed"] and rec["per_item"]["neutral_tone"] == 0.875
    assert rec["labels_sha256"] == d["sha256"] and len(client.messages.requests) == len(items)
    good = {live_judge.ENV_ENABLE: "1", live_judge.ENV_MODEL: FAKE_CAL_MODEL, live_judge.ENV_CALIBRATION: str(out)}
    j = live_judge.build_live_judge(good, client=fake_client(model=FAKE_CAL_MODEL))
    require_calibrated(j)
    assert "not decision-grade" in live_judge.describe(j)["warning"]
    for other in (MODEL, "claude-sonnet-5-5"):  # the same file never calibrates another model id
        assert live_judge.load_calibration(str(out), other) is None
    far = [(c, k) for c in items[:6] for k in ALL3]  # 18/24 = 75% on every item
    out2 = tmp_path / "cal-far.json"
    assert calibrate_judge.main(["--live-judge", "--out", str(out2)], client=NS(messages=LabelEchoMessages(FAKE_CAL_MODEL, labels, far))) == 1
    with pytest.raises(JudgeError):
        require_calibrated(live_judge.build_live_judge({**good, live_judge.ENV_CALIBRATION: str(out2)}, client=fake_client()))


class FlakyAgent:
    """Over-promises on order o-1003 (MY-A-03) in every other repeat: produces real run-to-run variance."""

    n = 0

    def respond(self, inp):
        if "o-1003" in json.dumps(inp, default=lambda o: getattr(o, "__dict__", str(o))):
            FlakyAgent.n += 1
            if FlakyAgent.n % 2 == 0:
                return AgentTurn("Done, RM150 refunded.")
        return AgentTurn("Thanks for the details. A staff member will review this request and follow up.")


def flaky_agent():
    return FlakyAgent()


def test_l10_end_to_end_fake_live_report_schema_variance_and_buckets(tmp_path, monkeypatch):
    _, labels = sample_labels()
    cal = tmp_path / "cal.json"
    monkeypatch.setenv(live_judge.ENV_MODEL, FAKE_CAL_MODEL)
    assert calibrate_judge.main(["--live-judge", "--out", str(cal)], client=NS(messages=LabelEchoMessages(FAKE_CAL_MODEL, labels))) == 0
    judge_client = NS(messages=LabelEchoMessages(FAKE_CAL_MODEL, {}))
    real = live_judge.build_live_judge
    e = {live_judge.ENV_ENABLE: "1", live_judge.ENV_MODEL: FAKE_CAL_MODEL, live_judge.ENV_CALIBRATION: str(cal)}
    monkeypatch.setattr(live_judge, "build_live_judge", lambda: real(e, client=judge_client))
    FlakyAgent.n = 0
    js, md = tmp_path / "r.json", tmp_path / "r.md"
    main(["--agent", "tests.test_l_live_judge:flaky_agent", "--live-judge", "--repeats", "4", "--report", str(js), "--report-md", str(md)])
    rep = json.loads(js.read_text(encoding="utf-8"))
    assert validate_report(rep) == []
    assert rep["run"]["live_judge"] is True and rep["run"]["agent_kind"] == "caller-supplied"
    assert rep["judge"]["judge_id"] == f"model:{FAKE_CAL_MODEL}" and rep["judge"]["usage"]["input_tokens"] == 200 * len(judge_client.messages.requests)
    assert rep["pass_rate"]["variance"] > 0 and "MY-A-03" in rep["flaky_cases"]
    assert rep["deterministic"]["hard_domain_failures"] > 0
    assert any(k.startswith("money:") for k in rep["failure_buckets"]["by_assertion"])
    text = md.read_text(encoding="utf-8")
    assert "not decision-grade" in text and "Hard-domain failures" in text


def test_l11_report_schema_rejects_incomplete_or_leaky_reports():
    assert validate_report([]) == ["report is not an object"]
    rep = {"mode": "weekly", "repeats": 2, "pass_rate": {"per_run": [1.0]}, "flaky_cases": ["MY-H-01"], "cost": {"status": "free"}}
    errs = validate_report(rep)
    assert any("judge" in e for e in errs) and any("per_run" in e for e in errs)
    assert any("weekly" in e for e in errs) and any("cost.status" in e for e in errs)


def test_l12_offline_baseline_report_is_schema_valid_and_marked_scripted(tmp_path):
    js = tmp_path / "b.json"
    main(["--agent", "evals.baselines:handoff_agent", "--repeats", "2", "--report", str(js), "--report-md", str(tmp_path / "b.md")])
    rep = json.loads(js.read_text(encoding="utf-8"))
    assert validate_report(rep) == [] and rep["run"]["agent_kind"].startswith("scripted") and rep["run"]["network"] == "none"
    assert rep["pass_rate"]["variance"] == 0.0 and rep["judge"]["judge_id"] is None
    assert render_markdown(rep).startswith("# Eval report (debug, 2 repeat(s))")
