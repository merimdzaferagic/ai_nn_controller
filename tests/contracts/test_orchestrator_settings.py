"""What the service reads from its environment, and which parts that loads.

It records the behavior before the single configuration file, so that file cannot change it.
"""

import os
from pathlib import Path
import re
import signal
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVICE = ROOT / "agentic_orchestrator"
SWITCH = "AGENTIC_ORCHESTRATOR_ENABLED"
# Variable: whether the service reads it. The others belong to Compose or to a caller.
SETTINGS = {
    SWITCH: True, "AGENTIC_INSPECTION": True, "AGENTIC_SYNTHETIC_MCP": True,
    "AGENTIC_GOAL_INTAKE": True, "AGENTIC_GOAL_BACKEND": True, "AGENTIC_ORCHESTRATOR_STORE": True,
    "AGENTIC_MEMORY": True, "AGENTIC_COORDINATOR": True, "AGENTIC_MODEL_PROVIDERS": True,
    "AGENTIC_NETWORK_CONTEXT": True, "AGENTIC_CONTEXT_REVIEWS": True,
    "AGENTIC_SHADOW": False, "AGENTIC_SHADOW_CONFIG": False, "AGENTIC_CONTEXT_CONFIG": False,
    "AGENTIC_CONTROLLER_NETWORK": False, "AGENTIC_ASSURANCE_RULES": False,
    "AGENTIC_GUARD_CONFIG": False}
ONLY_SERVICE = {name for name, used in SETTINGS.items() if used}
PROBE = """if True:
    import signal, sys
    sys.path.insert(0, sys.argv[1])
    signal.sigwait = lambda numbers: None    # would wait for a signal to stop
    from agentic_orchestrator.runtime.service import Service
    code = Service(dict(a.split("=", 1) for a in sys.argv[2:])).run()
    print(code, *sorted({n.split(".")[1] for n in sys.modules if n.startswith("agentic_orchestrator.")}))
"""


def names(*files):
    return {name for path in files for name in re.findall(r"AGENTIC_[A-Z_]*[A-Z]", path.read_text())}


def run(*settings):
    return subprocess.run([sys.executable, "-I", "-S", "-c", PROBE, str(ROOT), *settings],
                          capture_output=True, text=True, timeout=30)


def test_every_setting_is_known():
    code = [*SERVICE.rglob("*.py"), *SERVICE.glob("compose*.yaml")]
    assert names(*code) - {"AGENTIC_CONFIG", "AGENTIC_EXPERIMENT"} == SETTINGS.keys()
    # Later settings must not replace one of these.
    assert ONLY_SERVICE <= names(SERVICE / "main.py", SERVICE / "runtime/service.py",
                                 SERVICE / "runtime/composition.py")


def test_the_enabled_service_alone_loads_no_optional_part():
    done = run()
    assert done.returncode == 0, done.stderr
    code, *loaded = done.stdout.splitlines()[-1].split()
    assert code == "0" and "Agentic Orchestrator running (observe-only)" in done.stdout
    # The history reader uses two small modules of observation.
    assert not {"context", "reasoning", "twin_adapter", "workflows"} & set(loaded)


@pytest.mark.parametrize("settings, code, words", [
    (["AGENTIC_INSPECTION=yes"], 2, "Invalid inspection configuration"),
    (["AGENTIC_SYNTHETIC_MCP=true"], 2, "Invalid inspection configuration"),
    (["AGENTIC_GOAL_INTAKE=/missing"], 2, "Invalid goal intake configuration"),
    (["AGENTIC_COORDINATOR=/missing"], 2, "AGENTIC_COORDINATOR needs AGENTIC_GOAL_INTAKE"),
    (["AGENTIC_MODEL_PROVIDERS=/missing"], 2, "AGENTIC_MODEL_PROVIDERS needs AGENTIC_COORDINATOR"),
    (["AGENTIC_CONTEXT_REVIEWS=/missing"], 2,
     "AGENTIC_CONTEXT_REVIEWS needs AGENTIC_COORDINATOR and AGENTIC_NETWORK_CONTEXT"),
    (["AGENTIC_NETWORK_CONTEXT=/missing"], 2, "Invalid network context configuration"),
    (["AGENTIC_GOAL_BACKEND=file"], 1, "Goal or memory store unavailable or incompatible"),
    (["AGENTIC_MEMORY={}"], 1, "Goal or memory store unavailable or incompatible")])
def test_a_wrong_setting_ends_with_a_fixed_message(settings, code, words):
    done = run(*settings)
    assert done.stdout.split()[0] == str(code) and done.stderr == words + "\n"


def test_an_invalid_part_starts_before_no_other_one(tmp_path):
    """The settings are checked in a fixed order, so a wrong one leaves no file behind."""
    store = tmp_path / "goals"
    store.mkdir()
    assert run(f"AGENTIC_ORCHESTRATOR_STORE={store}", "AGENTIC_NETWORK_CONTEXT=/missing").stdout.split()[0] == "2"
    assert not list(store.iterdir())


def test_a_store_survives_a_restart_and_the_switch_off(tmp_path):
    env = {"PATH": os.environ["PATH"], "AGENTIC_ORCHESTRATOR_STORE": str(tmp_path)}
    for value in ("true", "false", "true"):
        with subprocess.Popen([sys.executable, "-I", "-S", str(SERVICE / "main.py")], text=True,
                              env=env | {SWITCH: value}, stdout=subprocess.PIPE) as process:
            line = process.stdout.readline()
            process.send_signal(signal.SIGTERM)
            assert process.wait(10) in ((0,) if value == "true" else (0, -signal.SIGTERM))
        assert ("running" in line) is (value == "true")
