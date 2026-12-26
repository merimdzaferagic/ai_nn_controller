"""Contract tests use recorded synthetic replies. Only Docker runs the model."""

import json
import subprocess
import sys
from dataclasses import replace

import pytest

INSTANCE = "twin-" + "a" * 32
OTHER = "twin-" + "b" * 32


def cli(*args, frame=b""):
    result = subprocess.run(
        [sys.executable, "-S", "-m", "agentic_orchestrator.twin", *args],
        input=frame, capture_output=True, check=True, timeout=5,
    )
    return json.loads(result.stdout)


def reply(seed=1):
    from agentic_orchestrator.twin import QUALIFICATION, request

    return dict(request(INSTANCE, seed), model_sha=QUALIFICATION.model_sha,
                config_sha=QUALIFICATION.config_sha, prediction=8 if seed == 1 else 9)


def test_default_off_and_unavailable():
    assert cli() == {"status": "disabled"}
    assert cli("review", INSTANCE, "1")["status"] == "abstain"


@pytest.mark.parametrize("changes", [
    {"fidelity": None}, {"uncertainty": True}, {"uncertainty": -1}, {"actions": ("hold",)},
    {"score_range": (7, 10)}, {"calibration_source": ""},
    {"model_version": "v2"}, {"config_sha": "0" * 64},
    {"environments": ("physical",)},
])
def test_unqualified_profile(changes):
    from agentic_orchestrator.twin import QUALIFICATION, compare

    result = compare(INSTANCE, 1, reply(), now=101, profile=replace(QUALIFICATION, **changes))
    assert result["status"] == "abstain"


@pytest.mark.parametrize("now", [99, 105, True, float("nan")])
def test_calibration_window(now):
    from agentic_orchestrator.twin import compare

    assert compare(INSTANCE, 1, reply(), now=now)["status"] == "abstain"


@pytest.mark.parametrize("changes", [
    {"instance": OTHER}, {"environment": "physical"}, {"environment": "synthetic"},
    {"source": ""}, {"action": "SET_GAIN"}, {"score": 11}, {"seed": True},
    {"model_sha": "a" * 64}, {"config_sha": "b" * 64}, {"version": 2},
    {"prediction": True}, {"prediction": 11}, {"prediction": 6},
    {"authorized": True}, {"seed": 2},
])
def test_reject_mismatch_or_no_advantage(changes):
    from agentic_orchestrator.twin import compare

    assert compare(INSTANCE, 1, reply() | changes, now=101)["status"] == "abstain"


def test_explicit_hypothesis():
    assert cli("request", INSTANCE, "1")["instance"] == INSTANCE
    report = cli("review", INSTANCE, "1", frame=json.dumps(reply()).encode())
    assert report["status"] == "hypothetical"
    assert report["calibration_age"] == 1
    assert report["prediction"] == report["expected"] == 8
    assert report["baselines"] == {"hold": 6, "fixed": 5}
    assert report["authorized"] is False


def test_promising_prediction_fails_independent_case():
    report = cli("review", INSTANCE, "2", frame=json.dumps(reply(2)).encode())
    assert report["prediction"] == 9
    assert report["expected"] == 4
    assert report["status"] == "abstain"
    assert report["authorized"] is False


def test_bad_frames_and_cross_instance_replay():
    frame = json.dumps(reply()).encode()
    for data in (frame, b"x" * 4097, b"{}", b"null", b"\xff"):
        assert cli("review", OTHER, "1", frame=data)["status"] == "abstain"


def test_pins_match_isolated_image_inputs():
    from hashlib import sha256
    from pathlib import Path
    from agentic_orchestrator.twin import QUALIFICATION

    root = Path(__file__).resolve().parents[2] / "agentic_orchestrator" / "twin_fixture"
    assert sha256((root / "model.py").read_bytes()).hexdigest() == QUALIFICATION.model_sha
    assert sha256((root / "config.json").read_bytes()).hexdigest() == QUALIFICATION.config_sha


def test_uncertainty_can_erase_advantage():
    from agentic_orchestrator.twin import compare

    result = compare(INSTANCE, 1, reply() | {"prediction": 7}, now=101)
    assert result["reason"] == "no clear advantage"


def test_reject_ambiguous_source_and_extra_data():
    raw = json.dumps(reply()).encode()
    for data in (b'{"source":"other",' + raw[1:], raw + b"{}", raw + b" " * 4096):
        assert cli("review", INSTANCE, "1", frame=data)["status"] == "abstain"


def test_missing_source():
    from agentic_orchestrator.twin import compare

    data = reply()
    del data["source"]
    assert compare(INSTANCE, 1, data, now=101)["status"] == "abstain"
