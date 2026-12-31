"""One file and one command: check it, start it, ask how it is, stop it."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator_lab import Lab, lab_settings  # noqa: E402

SERVICE = ROOT / "agentic_orchestrator"
MAIN = SERVICE / "main.py"


class Loader(yaml.SafeLoader):
    """Knows the tag with which Compose drops a value of the base file."""


Loader.add_constructor("!reset", lambda loader, node: "RESET")


def main(*words, **env):
    return subprocess.run([sys.executable, "-I", "-S", str(MAIN), *words], capture_output=True, text=True, env=env, timeout=30)


def file(tmp_path, **changes):
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(lab_settings(lab, tmp_path, **changes), sort_keys=False))
    path.chmod(0o600)
    return path


# Check

def test_a_check_shows_what_would_run_and_starts_nothing(tmp_path):
    store = tmp_path / "goals"
    store.mkdir()
    done = main("--config", str(file(tmp_path, persistence={"goals": str(store)})), "--check")
    assert done.returncode == 0, done.stderr
    found = json.loads(done.stdout)
    assert found["valid"] is True and found["enabled"] is True and found["profile"] == "none"
    assert found["parts"] == [["goals", []], ["context", []], ["readings", ["context"]], ["evidence", ["context", "readings"]],
                              ["operators", ["goals", "context"]], ["reasoner", ["goals", "context", "readings", "evidence"]], ["loop", ["goals", "context", "evidence", "operators", "reasoner"]]]
    assert found["stages"] == {"reasoner": {"mode": "deterministic"}} and found["models"] == {}
    assert found["controllers"] == {"lab": {"origin": "http://127.0.0.1:1", "nodes": ["3", "8"]}}
    assert found["settings"]["review"]["interval"] == 1
    assert "t" * 40 not in done.stdout and "alice.token" not in done.stdout and not list(store.iterdir())


def test_a_check_names_the_model_of_each_stage_but_no_key(tmp_path):
    path = file(tmp_path, stages={"reasoner": {"enabled": True}}, review={"timeout": 40, "freshness": 30}, models={
        "default": {"endpoint": "https://model.invalid/v1/x", "model": "a", "api_key_env": "MODEL_KEY"}, "spare": {"endpoint": "https://spare.invalid/v1/x", "model": "b"}})
    done = main("--config", str(path), "--check", MODEL_KEY="hidden-key")
    found = json.loads(done.stdout)
    assert found["stages"] == {"reasoner": {"mode": "llm", "model": "default"}}
    assert found["models"] == {"default": {"model": "a", "endpoint": "https://model.invalid/v1/x"}}
    assert "hidden-key" not in done.stdout and "MODEL_KEY" not in done.stdout
    done = main("--config", str(path), "--check")
    assert (done.returncode, done.stdout) == (2, "") and done.stderr == "Invalid configuration: models.default: the secret cannot be read\n"


@pytest.mark.parametrize("changes, words", [
    ({"nonsense": 1}, "nonsense"), ({"operators": [{"name": "a", "token_file": "/missing"}]}, "operators[0]: the secret cannot be read"),
    ({"stages": {"tools": {"enabled": True}}}, "stages.tools.enabled: needs stages.reasoner")])
def test_a_check_and_a_start_refuse_the_same_file_with_the_same_words(tmp_path, changes, words):
    path = file(tmp_path, **changes)
    check, start = main("--config", str(path), "--check"), main("--config", str(path))
    assert check.returncode == start.returncode == 2 and check.stderr == start.stderr and words in check.stderr
    assert check.stdout == start.stdout == ""


def test_a_file_that_is_off_can_still_be_checked(tmp_path):
    path = file(tmp_path, enabled=False)
    assert json.loads(main("--config", str(path), "--check").stdout)["enabled"] is False
    assert main("--config", str(path)).stdout == "Agentic Orchestrator disabled\n"


def test_the_option_and_the_variable_name_the_same_file(tmp_path):
    path = str(file(tmp_path))
    assert main("--check", AGENTIC_CONFIG=path).stdout == main("--config", path, "--check").stdout
    done = main("--config", path, "--check", AGENTIC_COORDINATOR="/x")
    assert done.returncode == 2 and "AGENTIC_COORDINATOR" in done.stderr


@pytest.mark.parametrize("words", [["--check"], ["--config"], ["--what"], ["more"], ["--check", "--status"]])
def test_an_unusable_command_line_is_refused(words):
    done = main(*words)
    assert done.returncode == 2 and done.stdout == "" and "Traceback" not in done.stderr


def test_the_switch_wins_over_the_command_line(tmp_path):
    assert main("--config", str(file(tmp_path)), AGENTIC_ORCHESTRATOR_ENABLED="false").stdout == "Agentic Orchestrator disabled\n"


# Status

def start(path):
    process = subprocess.Popen([sys.executable, "-I", "-S", str(MAIN), "--config", str(path)], text=True, env={},
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return process, process.stdout.readline()


def test_a_running_service_says_what_it_is_made_of_and_whether_it_is_ready(tmp_path):
    process, line = start(file(tmp_path, inspection=True))
    try:
        assert "running" in line
        done = main("--status", str(process.pid))
        found = json.loads(done.stdout)["service"]
        # The controller of this test is away, so the service runs but is not ready.
        assert found["ready"] is False and found["profile"] == "none" and found["parts"][-1] == "loop"
        assert found["stages"] == {"reasoner": {"mode": "deterministic"}} and done.returncode == 0
        assert "t" * 40 not in done.stdout and "alice.token" not in done.stdout
    finally:
        process.send_signal(signal.SIGTERM)
        assert process.wait(10) == 0
    done = main("--status", str(process.pid))
    assert done.returncode == 1 and done.stderr == "No status. The service is not running, or the file does not say inspection: true\n"


# Compose

def test_the_overlay_starts_from_the_closed_base_and_opens_only_one_network():
    overlay = yaml.load((SERVICE / "compose.experiment.yaml").read_text(), Loader)
    service = overlay["services"]["agentic_orchestrator"]
    assert overlay["services"].keys() == {"agentic_orchestrator"} and overlay["name"] == "aic-experiment"
    assert service["extends"] == {"file": "compose.yaml", "service": "agentic_orchestrator"}
    assert service["network_mode"] == "RESET" and service["networks"] == ["controllers"]
    assert overlay["networks"]["controllers"]["external"] is True
    assert not {"ports", "privileged", "user", "cap_add", "command"} & service.keys()
    text = (SERVICE / "compose.experiment.yaml").read_text()
    assert "docker.sock" not in text and "KEY=" not in text and "TOKEN=" not in text
    assert [v.split(":")[-1] if v.endswith("ro") else v for v in service["volumes"]] == ["ro", "goals:/state", "journal:/journal", "context:/context", "memory:/memory", "outcomes:/outcomes", "execution:/execution"]
    base = yaml.safe_load((SERVICE / "compose.yaml").read_text())["services"]["agentic_orchestrator"]
    assert base["network_mode"] == "none" and base["environment"] == {"AGENTIC_ORCHESTRATOR_ENABLED": "${AGENTIC_ORCHESTRATOR_ENABLED-false}"}


@pytest.mark.skipif(subprocess.run(["sh", "-c", "docker compose version"], capture_output=True).returncode != 0, reason="needs Docker Compose")
def test_compose_reads_the_overlay_as_intended(tmp_path):
    def config(**env):
        done = subprocess.run(["docker", "compose", "-f", str(SERVICE / "compose.experiment.yaml"), "config", "--format", "json"],
                              capture_output=True, text=True, env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), **env})
        return done if done.returncode else json.loads(done.stdout)["services"]["agentic_orchestrator"]
    assert "AGENTIC_EXPERIMENT" in config(AGENTIC_CONTROLLER_NETWORK="n").stderr
    assert "AGENTIC_CONTROLLER_NETWORK" in config(AGENTIC_EXPERIMENT=str(tmp_path)).stderr
    given = {"AGENTIC_EXPERIMENT": str(tmp_path), "AGENTIC_CONTROLLER_NETWORK": "n"}
    found = config(**given)
    assert "network_mode" not in found and found["read_only"] and found["cap_drop"] == ["ALL"] and "ports" not in found
    assert {k: v for k, v in found["environment"].items() if v is not None} == {"AGENTIC_CONFIG": "/config/experiment.yaml"}
    assert config(**given, AGENTIC_ORCHESTRATOR_ENABLED="false")["environment"]["AGENTIC_ORCHESTRATOR_ENABLED"] == "false"
    (tmp_path / "keys.env").write_text("MODEL_KEY=dummy\n")
    assert config(**given)["environment"]["MODEL_KEY"] == "dummy"
