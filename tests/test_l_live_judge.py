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
