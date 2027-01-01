"""The guide says what is true: its files, settings, actions, commands and links are checked here."""

from dataclasses import fields, is_dataclass
import json
from pathlib import Path
import re
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from agentic_orchestrator.config import model, resolve  # noqa: E402
from agentic_orchestrator.goal_lifecycle import operator_intake  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402

SERVICE = ROOT / "agentic_orchestrator"
GUIDE = SERVICE / "EXPERIMENTS.md"
EXAMPLES = {"config/minimal.yaml", *(f"experiments/{p.name}" for p in (SERVICE / "experiments").glob("*.yaml"))}
STAGES = [f.name for f in fields(model.Stages)]
ENV = {"ALICE_TOKEN": "t" * 40}


def text():
    return GUIDE.read_text()


def blocks(kind):
    return re.findall(rf"```{kind}\n(.*?)```", text(), re.S)


def laid(base, change):
    if type(base) is dict and type(change) is dict:
        return base | {k: laid(base.get(k), v) for k, v in change.items()}
    return change


def rows(heading):
    """Return the cells of the first table below a heading, without its title row."""
    part = text().split(f"## {heading}\n", 1)[1].split("\n## ")[0]
    lines = re.search(r"(?:^\|.*\n)+", part, re.M)[0].splitlines()
    return [[cell.strip() for cell in line.strip("|").split("|")] for line in lines[2:]]


def test_every_example_file_is_named_and_runs_what_its_row_says():
    table = {re.search(r"\((.*?)\)", row[0])[1]: row for row in rows("Ready-made files")}
    assert table.keys() == EXAMPLES
    for path, row in table.items():
        plan = Experiment(resolve.settings(yaml.safe_load((SERVICE / path).read_text())), env=ENV).plan()
        assert set(re.findall(r"`(\w+)`", row[1])) == (set(plan["stages"]) if "all" not in row[1] else {"execution"}), path
        assert ("all" in row[1]) is (set(plan["stages"]) == set(STAGES) - {"execution"})


def test_every_stage_has_a_row_with_the_ways_that_exist():
    found = {row[0].strip("`"): row for row in rows("The stages")}
    assert list(found) == STAGES
    from agentic_orchestrator.runtime.checks import _READY
    for name, row in found.items():
        assert set(re.findall(r"`(\w+)`", row[2])) == set(_READY[name]), name


@pytest.mark.parametrize("at", range(len(blocks("yaml")) if GUIDE.exists() else 1))
def test_every_snippet_is_a_valid_change_of_an_example(at):
    snippet = yaml.safe_load(blocks("yaml")[at])
    base = yaml.safe_load((SERVICE / ("config/minimal.yaml" if "controllers" in snippet else "experiments/full.yaml")).read_text())
    found, stored = laid(base, snippet), "persistence" in snippet
    if not stored or "execution" in snippet.get("stages", {}):
        found = laid(found, {"stages": {"memory": {"backend": "memory"}}}) | {"persistence": snippet.get("persistence", {})}
    elif "execution" in snippet["persistence"]:
        found = laid(found, {"stages": {"execution": {"enabled": True, "mode": "direct"}}})
    found = resolve.settings(found)
    experiment = Experiment(found, env=ENV | {"MODEL_KEY": "x"})
    assert experiment.plan()
    if not stored:
        experiment.verify()    # reads the keys too


def test_the_table_of_requests_is_complete(tmp_path):
    named = {re.match(r"`(\w+)`", row[0])[1] for row in rows("Requests of an operator")}
    offered = {"intent", "tools", "tool", "show", "list", *operator_intake._FIELDS}
    full, manual = (yaml.safe_load((SERVICE / f"experiments/{n}.yaml").read_text()) for n in ("full", "manual"))
    del full["persistence"]
    full["stages"]["memory"]["backend"] = "memory"
    for change in ({}, {"twin": {"mode": "manual"}, "skills": {"mode": "manual"}}):
        parts = Experiment(resolve.settings(laid(full, {"stages": change})), env=ENV).build()
        offered |= parts["operators"]._offers.keys()
    offered |= Experiment(resolve.settings(manual), env=ENV).build()["operators"]._offers.keys()
    for name in ("outcomes", "execution"):
        (tmp_path / name).mkdir()
    acting = laid(yaml.safe_load((SERVICE / "experiments/direct.yaml").read_text()), {"persistence": {n: str(tmp_path / n) for n in ("outcomes", "execution")}})
    offered |= Experiment(resolve.settings(acting), env=ENV).build()["operators"]._offers.keys()
    assert named == offered


def test_the_requests_in_the_guide_are_json_with_a_known_action():
    found = [json.loads(line) for part in blocks("json") for line in part.strip().splitlines()]
    named = {re.match(r"`(\w+)`", row[0])[1] for row in rows("Requests of an operator")}
    assert found and all(one["action"] in named for one in found)


def test_the_commands_name_files_and_options_that_exist():
    shell = "\n".join(blocks("sh"))
    for path in re.findall(r"agentic_orchestrator/[\w./-]+\.(?:yaml|py)", shell):
        assert (ROOT / path).is_file() or (SERVICE / path.removeprefix("agentic_orchestrator/")).is_file(), path
    from agentic_orchestrator.runtime import command
    assert set(re.findall(r"/main\.py (--\w+)|orchestrator (--\w+)", shell)) and all(
        option in command.__doc__ for pair in re.findall(r"/main\.py (--\w+)|orchestrator (--\w+)", shell) for option in pair if option)


def test_every_setting_is_in_the_reference_file():
    """Also those of list entries, which have no default to show and stand there as comments."""
    known = (SERVICE / "config/defaults.yaml").read_text()
    missing = [f"{c.__name__}.{f.name}" for c in vars(model).values() if isinstance(c, type) and is_dataclass(c)
               for f in fields(c) if not re.search(rf"\b{f.name}\b", known)]
    assert missing == []


def slug(title):
    return re.sub(r"[^\w\- ]", "", title.lower().replace("`", "")).replace(" ", "-")


@pytest.mark.parametrize("name", ["README.md", "AGENT.md", *(f"agentic_orchestrator/{n}.md" for n in (
    "README", "EXPERIMENTS", "CONTEXT", "CONTEXT_EXAMPLE", "GUARDED", "SHADOW"))])
def test_every_link_leads_somewhere(name):
    page = ROOT / name
    for target in re.findall(r"\]\(([^)\s]+)\)", re.sub(r"```.*?```", "", page.read_text(), flags=re.S)):
        if re.match(r"[a-z]+:", target):
            continue
        path, _, anchor = target.partition("#")
        other = (page.parent / path) if path else page
        assert other.exists(), target
        if anchor and other.suffix == ".md":
            titles = re.findall(r"^#+ (.+)$", other.read_text(), re.M)
            assert anchor in {slug(t) for t in titles}, target
