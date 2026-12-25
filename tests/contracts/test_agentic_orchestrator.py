"""Standalone service contract. No Docker daemon required by the test suite."""

import os
from pathlib import Path
import selectors
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
SERVICE = ROOT / "agentic_orchestrator"
FLAG = "AGENTIC_ORCHESTRATOR_ENABLED"


def test_orchestrator_is_separate_and_offline():
    assert "agentic_orchestrator" not in yaml.safe_load(
        (ROOT / "docker-compose.yml").read_text()
    )["services"]
    compose = yaml.safe_load((SERVICE / "compose.yaml").read_text())
    assert list(compose["services"]) == ["agentic_orchestrator"]
    service = compose["services"]["agentic_orchestrator"]
    assert service["environment"] == {FLAG: "${AGENTIC_ORCHESTRATOR_ENABLED-false}"}
    assert service["network_mode"] == "none"
    assert service["read_only"]
    assert service["cap_drop"] == ["ALL"]
    assert not service.get("privileged")
    assert not {"ports", "volumes", "depends_on", "devices"} & service.keys()


def launch(value):
    env = os.environ.copy()
    if value is None:
        env.pop(FLAG, None)
    else:
        env[FLAG] = value
    return subprocess.Popen(
        [sys.executable, "-I", "-S", str(SERVICE / "main.py")],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )


@pytest.mark.parametrize("value", [None, "false", "", "invalid"])
def test_only_explicit_true_starts(value):
    with launch(value) as process:
        try:
            output, error = process.communicate(timeout=5)
        finally:
            process.kill()
        if value in (None, "false"):
            assert process.returncode == 0
            assert "disabled" in output
        else:
            assert process.returncode != 0
            assert FLAG in error
            assert "invalid" not in error


def test_observe_only_process_stops_on_termination():
    with launch("true") as process, selectors.DefaultSelector() as selector:
        try:
            selector.register(process.stdout, selectors.EVENT_READ)
            assert selector.select(timeout=5)
            assert "observe-only" in process.stdout.readline()
            assert process.poll() is None
            process.terminate()
            assert process.wait(timeout=5) == 0
        finally:
            process.kill()
