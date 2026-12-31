"""The one configuration file: its reader, its defaults, its profiles and what it refuses."""

from dataclasses import FrozenInstanceError, fields, is_dataclass
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

from agentic_orchestrator.config import resolve
from agentic_orchestrator.config.fields import Data
from agentic_orchestrator.config.legacy import CONFIG, Conflict, chosen
from agentic_orchestrator.config.model import Settings
from agentic_orchestrator.config.reader import MAX_DEPTH, read
from agentic_orchestrator.config.secrets import secret

ROOT = Path(__file__).resolve().parents[2]
CONFIGS = ROOT / "agentic_orchestrator/config"
SMALL = """\
version: 1
enabled: true
profile: minimal
controllers:
  - {name: lab, origin: "http://aic_server:8000", nodes: [3, 8]}
operators:
  - name: alice
    token_file: /config/alice.token
models:
  default: {provider: chat-completions, endpoint: "http://model:8080/v1/chat/completions", model: dummy, api_key_file: /config/key}
"""


# The reader

@pytest.mark.parametrize("text", [
    "a: 1\nb: -2.5\nc: true\nd: false\ne: null\nf: ~\ng:\n", "a: text with spaces   # comment\nb: a#b\nc: http://x:8/y\n",
    "a:\n  b:\n    c: 1\n  d: 2\ne: 3\n", "a:\n- 1\n- 2\nb:\n  - x\n  - z\n", "a:\n  - b: 1\n    c: 2\n  - b: 3\n",
    "a:\n  -\n    b: 1\n  - - 1\n    - 2\n", "a: [1, two, 'three, four', \"five\"]\nb: {c: 1, d: [x, {e: f}]}\nc: []\nd: {}\n",
    "'a b': 'it''s'\n\"c\\n\": \"x\\ty\\u00e9\"\n", "---\n# only\n\na: 1\n\n# end\n", "a: 1e3\nb: 1.0e+3\nc: 0\nd: -0.5\n",
    "a: x-y\nb: 3.11.2\nc: 10.0.0.1\nd: a:b\n", "a: 'b' # c\nd: \"# no\"\n", SMALL])
def test_it_reads_what_a_full_reader_reads(text):
    ours, full = read(text), yaml.safe_load(text)
    if "1e3" in text:    # YAML 1.1 takes this for text, YAML 1.2 for a number
        full["a"] = 1000.0
    assert ours == full and json.dumps(ours) == json.dumps(full)


@pytest.mark.parametrize("text", [
    "a: 1\na: 2\n", "a: {b: 1, b: 2}\n", "a: !!python/object/apply:os.system [x]\n", "a: !tag x\n", "a: &b 1\n", "a: *b\n",
    "a: {<<: 1}\n", "<<: {a: 1}\n", "? a\n: b\n", "a: |\n  x\n", "a: >\n  x\n", "%YAML 1.1\n---\na: 1\n", "a: 1\n---\nb: 1\n",
    "a: 1\n...\n", "a:\n\t- 1\n", "\ta: 1\n", "a: 1\n  b: 2\n", "a:\n    b: 1\n  c: 2\n", "- 1\n", "text\n", "", "# only\n",
    "a: [1, 2\n", "a: {b: 1\n", "a: [1 2, ]x\n", "a: 'x\n", "a: 'x' y\n", "a: \"\\q\"\n", "a: b: c\n", "1: a\n", "true: a\n",
    "a: x\x00y\n", "a: @x\n", "a: `x`\n", "a: [&x 1]\n", "a: x\n b\n", "a: [1,, 2]\n", "null: 1\n", "a: ,\n", "a: ]\n"])
def test_it_refuses_what_is_unsafe_or_unclear(text):
    with pytest.raises(ValueError):
        read(text)


@pytest.mark.parametrize("word", ["yes", "no", "on", "off", "True", "FALSE", "Null", "y", "N", "012", "0x1f", "0o7", "1_000",
                                  "+1", ".5", "1.", "1:30", "2026-01-01", ".inf", "-.INF", ".nan"])
def test_a_word_that_readers_understand_differently_needs_quotes(word):
    with pytest.raises(ValueError, match="quotes"):
        read(f"a: {word}\n")
    assert read(f"a: '{word}'\n") == {"a": word}


def test_its_limits_and_messages():
    with pytest.raises(ValueError, match="oversized"):
        read("a: " + "x" * 70000)
    with pytest.raises(ValueError):
        read("a: " + "[" * (MAX_DEPTH + 1) + "]" * (MAX_DEPTH + 1) + "\n")
    with pytest.raises(ValueError):
        read("".join(" " * n + f"a{n}:\n" for n in range(MAX_DEPTH + 2)))
    with pytest.raises(ValueError) as caught:
        read("a: 1\nkey: !secret hunter2\n")
    assert "line 2" in str(caught.value) and "hunter2" not in str(caught.value)
    with pytest.raises(ValueError):
        read(b"a: \xff\n")


# Defaults and profiles

def test_the_file_of_defaults_is_complete_and_true():
    text = (CONFIGS / "defaults.yaml").read_text()
    assert resolve.settings(read(text)) == Settings() == resolve.settings({"version": 1})
    assert read(text) == yaml.safe_load(text)

    def complete(cls, doc):
        assert list(doc) == [f.name for f in fields(cls)], cls.__name__
        for f in fields(cls):
            value = getattr(cls(), f.name)
            if is_dataclass(value) and type(value) is not Data:
                complete(type(value), doc[f.name])
    complete(Settings, read(text))


def test_every_stage_is_off_by_default():
    found = Settings()
    assert found.enabled is False and found.profile == "none" and found.inspection is False
    assert not any(getattr(found.stages, f.name).enabled for f in fields(found.stages))
    assert found.stages.intent.activation == "manual"
    assert all(getattr(found.persistence, f.name) is None for f in fields(found.persistence))


def test_a_small_file_changes_only_what_it_names():
    found = resolve.settings(read(SMALL))
    on = {f.name for f in fields(found.stages) if getattr(found.stages, f.name).enabled}
    assert on == {"intent", "tools", "reasoner"} and found.stages.intent.activation == "automatic"
    assert found.controllers[0].nodes == ("3", "8") and found.budgets == Settings().budgets
    assert found.stages.reasoner.model == "default" and not found.stages.twin.enabled
    assert found == resolve.settings(read(SMALL)) and hash(found) == hash(resolve.settings(read(SMALL)))
    with pytest.raises(FrozenInstanceError):
        found.enabled = False


def test_a_profile_never_turns_the_service_on_and_the_file_wins():
    doc = read(SMALL)
    del doc["enabled"]
    assert resolve.settings(doc).enabled is False
    doc["stages"] = {"tools": {"enabled": False}, "intent": {"mode": "deterministic"}}
    found = resolve.settings(doc)
    assert not found.stages.tools.enabled and found.stages.intent.mode == "deterministic" and found.stages.intent.enabled


# Refusals

@pytest.mark.parametrize("change, where", [
    ({"version": 2}, "version"), ({"version": True}, "version"), ({"version": None}, "version"), ({"extra": 1}, "extra"),
    ({"enabled": "true"}, "enabled"), ({"enabled": 1}, "enabled"), ({"profile": "full"}, "profile"),
    ({"stages": {"twins": {}}}, "stages.twins"), ({"stages": {"intent": {"mode": "off"}}}, "stages.intent.mode"),
    ({"stages": {"intent": {"enabled": 1}}}, "stages.intent.enabled"), ({"stages": []}, "stages"),
    ({"controllers": {}}, "controllers"), ({"controllers": [{"name": "lab"}]}, "controllers[0].origin"),
    ({"controllers": [{"name": "a", "origin": "http://a", "nodes": [1.5]}]}, "controllers[0].nodes[0]"),
    ({"controllers": [{"name": "a", "origin": "ftp://a", "nodes": [1]}]}, "controllers[0].origin"),
    ({"controllers": [{"name": "a", "origin": "http://u:p@a", "nodes": [1]}]}, "controllers[0].origin"),
    ({"controllers": [{"name": "a", "origin": "http://a", "nodes": [1]}] * 2}, "controllers"),
    ({"goals": {"budget": 0}}, "goals.budget"), ({"goals": {"budget": 1.5}}, "goals.budget"),
    ({"budgets": {"input_tokens": -1}}, "budgets.input_tokens"),
    ({"persistence": {"goals": "state"}}, "persistence.goals"),
    ({"models": {"default": {"model": "m", "endpoint": "http://m/v1", "provider": "x"}}}, "models.default.provider"),
    ({"models": {"default": {"model": "m", "endpoint": "http://m/v1", "api_key": "sk-1"}}}, "models.default.api_key"),
    ({"models": {"default": {"model": "m", "endpoint": "http://m/v1?key=1"}}}, "models.default.endpoint"),
    ({"models": {"default": {"model": "m", "endpoint": "http://m/v1", "api_key_file": "/a", "api_key_env": "A"}}}, "models.default"),
    ({"operators": [{"name": "alice"}]}, "operators[0]"),
    ({"operators": [{"name": "a", "token_file": "/a"}], "enabled": "yes"}, "enabled")])
def test_a_wrong_value_is_named_but_never_repeated(change, where):
    with pytest.raises(resolve.Invalid) as caught:
        resolve.settings({"version": 1} | change)
    assert str(caught.value).startswith(where + ":")
    for secret in ("sk-1", "u:p", "ftp", "key=1"):
        assert secret not in str(caught.value)


def test_a_stage_needs_a_model_that_exists_only_if_it_uses_one():
    base = read(SMALL)
    with pytest.raises(resolve.Invalid, match="stages.reasoner.model"):
        resolve.settings(base | {"stages": {"reasoner": {"model": "other"}}})
    del base["models"]
    with pytest.raises(resolve.Invalid, match="model"):
        resolve.settings(base)
    rules = {name: {"mode": "deterministic"} for name in ("intent", "tools", "reasoner")}
    assert resolve.settings(base | {"stages": rules}).model("default") is None
    assert resolve.settings(base | {"stages": rules | {"twin": {"mode": "llm"}}})    # off, so it needs none


# The file itself, and earlier settings

def test_a_file_is_read_safely(tmp_path):
    path = tmp_path / "experiment.yaml"
    path.write_text(SMALL)
    path.chmod(0o644)
    assert resolve.load(str(path)) == resolve.settings(read(SMALL))
    path.chmod(0o666)
    for wrong in (str(path), str(tmp_path / "none"), "experiment.yaml", str(tmp_path)):
        with pytest.raises((OSError, ValueError)):
            resolve.load(wrong)


def test_the_example_is_the_minimal_profile(tmp_path):
    path = tmp_path / "experiment.yaml"
    path.write_text((CONFIGS / "minimal.yaml").read_text())
    path.chmod(0o644)    # a checkout can be open to a group
    found = resolve.load(str(path))
    assert found.enabled and found.stages.enabled == ("intent", "tools", "reasoner") and found.model("default")


def test_a_secret_is_read_from_its_place_and_never_repeated(tmp_path):
    path = tmp_path / "key"
    path.write_text("hidden-1\n")
    path.chmod(0o600)
    assert secret("models.default", file=str(path)) == "hidden-1" == secret("x", variable="K", env={"K": " hidden-1 "})
    link = tmp_path / "link"
    link.symlink_to(path)
    wrong = [dict(file=str(tmp_path / "none")), dict(file=str(link)), dict(file=str(tmp_path)), dict(variable="K", env={}),
             dict(variable="K", env={"K": ""}), dict(variable="K", env={"K": "hidden 2"}), dict(variable="K", env={"K": "é"})]
    path.chmod(0o622)
    for place in (*wrong, dict(file=str(path))):
        with pytest.raises(resolve.Invalid) as caught:
            secret("models.default", **place)
        assert str(caught.value).startswith("models.default: the secret") and "hidden" not in str(caught.value)


def test_the_shown_settings_hold_no_secret_and_no_place_of_one():
    doc = read(SMALL) | {"operators": [{"name": "alice", "token_sha256": "ab" * 32}, {"name": "bob", "token_env": "BOB"}]}
    shown = resolve.describe(resolve.settings(doc))
    text = json.dumps(shown)
    assert shown["operators"][0]["token_sha256"] == "(set)" and shown["models"]["default"]["api_key_file"] == "(set)"
    assert not any(word in text for word in ("ab" * 32, "BOB", "/config/key"))
    assert shown["stages"]["twin"]["enabled"] is False and shown["enabled"] is True


@pytest.mark.parametrize("env, result", [
    ({}, None), ({"AGENTIC_INSPECTION": "true"}, None), ({CONFIG: "/a"}, "/a"),
    ({CONFIG: "/a", "AGENTIC_ORCHESTRATOR_ENABLED": "true"}, "/a"), ({CONFIG: "/a", "PATH": "x"}, "/a")])
def test_the_earlier_settings_work_unless_a_file_is_named(env, result):
    assert chosen(env) == result


@pytest.mark.parametrize("name", ["AGENTIC_INSPECTION", "AGENTIC_SYNTHETIC_MCP", "AGENTIC_GOAL_INTAKE", "AGENTIC_GOAL_BACKEND",
                                  "AGENTIC_ORCHESTRATOR_STORE", "AGENTIC_MEMORY", "AGENTIC_COORDINATOR",
                                  "AGENTIC_MODEL_PROVIDERS", "AGENTIC_NETWORK_CONTEXT", "AGENTIC_CONTEXT_REVIEWS"])
def test_a_file_and_an_earlier_setting_are_never_mixed(name):
    with pytest.raises(Conflict, match=name):
        chosen({CONFIG: "/a", name: "hidden-value"})
    try:
        chosen({CONFIG: "/a", name: "hidden-value"})
    except Conflict as exc:
        assert "hidden-value" not in str(exc)


def test_it_needs_no_package_and_loads_no_other_part():
    done = subprocess.run([sys.executable, "-I", "-S", "-c", f"""if True:
        import sys
        sys.path.insert(0, {str(ROOT)!r})
        from agentic_orchestrator.config import resolve
        from agentic_orchestrator.config.reader import read
        resolve.settings(read(open({str(CONFIGS / 'defaults.yaml')!r}).read()))
        print(*sorted({{n.split('.')[1] for n in sys.modules if n.startswith('agentic_orchestrator.')}}))
        assert not {{'yaml', 'asyncio', 'pydantic', 'ai_nn_controller'}} & set(sys.modules)"""],
        capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["config"]


def test_the_image_has_the_package():
    text = (ROOT / "agentic_orchestrator/Dockerfile").read_text()
    copied = re.search(r"(?m)^COPY --chmod=0444 (config/.*) /agentic_orchestrator/config/$", text)[1].split()
    assert set(copied) == {f"config/{p.name}" for p in CONFIGS.iterdir() if p.is_file()}
