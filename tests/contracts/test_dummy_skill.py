"""DUMMY advisory demonstration, synthetic only."""

from dataclasses import replace
import json
import subprocess
import sys

import pytest


def run(*args, frame=b""):
    result = subprocess.run(
        [sys.executable, "-S", "-m", "agentic_orchestrator.dummy_skill", *args],
        input=frame, capture_output=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_explicit_dummy_entry_point():
    assert run() == {"DUMMY": "disabled"}
    result = run("--fixture")
    assert result["DUMMY"] == "review"
    assert result["report"]["candidate"]["name"] == "gain-review"
    assert result["report"]["replay"] == [2, 2]
    assert result["report"]["holdout"] == [4, 4]
    assert result["report"]["approval"] == "pending"
    assert result["report"]["guidance"] is None


def test_stock_frame_cannot_supply_provenance():
    frame = b'3;{"source":"3","message_type":"measurement","payload":{"amp1_target_gain":21.5}}'
    assert run("--stock", frame=frame) == {
        "DUMMY": "abstain", "reason": "unqualified Amp1 target",
    }
    for invalid in (frame.replace(b"3;", b"4;"), b"x" * 4097, b"{}"):
        assert run("--stock", frame=invalid) == {"DUMMY": "abstain", "reason": "invalid frame"}


@pytest.mark.parametrize("changes", [
    {"identity": "node:4"}, {"environment_type": "physical"}, {"source_id": "other"},
    {"provenance": "untrusted"}, {"valid_until": 101}, {"observed_at": 102},
    {"gain": True}, {"gain": 99},
])
def test_dummy_abstains_without_qualified_fixture(changes):
    from agentic_orchestrator.dummy_skill import SAMPLE, assess

    assert assess(replace(SAMPLE, **changes), now=101)["DUMMY"] == "abstain"


def test_lower_fixture_value_recommends_more_observation():
    from agentic_orchestrator.dummy_skill import SAMPLE, assess

    assert assess(replace(SAMPLE, gain=4), now=101)["DUMMY"] == "observe"
