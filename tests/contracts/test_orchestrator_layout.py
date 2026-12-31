"""Package layout, earlier import paths and image contents of the orchestrator."""

import ast
from datetime import datetime, timedelta, timezone
from graphlib import TopologicalSorter
import importlib
import json
from pathlib import Path
import pickle
import re
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVICE = ROOT / "agentic_orchestrator"
PACKAGE = "agentic_orchestrator"
STORED = Path(__file__).parent / "fixtures" / "goals-v1.json"

# Earlier path: (canonical path, public names defined there before the move).
SHIPPED = {
    f"{PACKAGE}.goals": ("goal_lifecycle.goals", "GoalBook Proposal Scope Snapshot"),
    f"{PACKAGE}.storage": ("goal_lifecycle.storage",
                           "FileStore NAMESPACE PersistentGoalBook Store VERSION"),
    f"{PACKAGE}.evidence": ("observation.evidence",
                            "Evidence LIMIT Ledger MAX_AGE ObservedOutcome Record"),
    f"{PACKAGE}.inspection": ("observation.inspection", "Event Evidence Intake MAX_AGE serve snapshot"),
    f"{PACKAGE}.mcp": ("observation.mcp", "FIXTURE SOURCE read"),
    f"{PACKAGE}.memory": ("retrieval.memory",
                          "Exact MAX_BYTES NAMESPACE Namespace Query Reference Retrieval VERSION"),
    f"{PACKAGE}.scheduler": ("reasoning.scheduler",
                             "Adapter Decision Request Scheduler configure mock"),
    f"{PACKAGE}.skills": ("workflows.skills", "Approval Description Lesson Report SKILL "
                          "SPECIALIST configure evaluator review"),
    f"{PACKAGE}.dummy_skill": ("workflows.dummy_skill", "SAMPLE assess stock"),
    f"{PACKAGE}.twin": ("twin_adapter.twin", "CASES QUALIFICATION Qualification abstain "
                        "compare main request unique_fields"),
}
CALLER_ONLY = {
    f"{PACKAGE}.commitments": ("coordination.commitments", "Advice Capacity Claim Commitment "
                               "CommitmentBook LIMIT Settlement"),
    f"{PACKAGE}.cooperation": ("coordination.cooperation", "Exchange Message Peer Planner"),
    f"{PACKAGE}.skill_catalogue": (
        "catalogue.skill_catalogue",
        "Allowed Approval Catalogue Evaluator Field Handler Identity MAX_APPROVAL_SECONDS "
        "MAX_BYTES MAX_CASES MAX_FIELDS MAX_HEADER MAX_PACKAGES MAX_READ_SECONDS MAX_SAMPLES "
        "MAX_VALUE Metadata Package Report SCHEMA configure parse"),
    f"{PACKAGE}.dummy_packages": ("catalogue.dummy_packages",
                                  "ALLOWED EVALUATORS HANDLERS catalogue"),
    "shadow_admission": ("assurance.shadow_admission",
                         "Assessment Decision Grant Intent ShadowAdmission"),
    "guarded_dummy": ("dummy_exercise.guarded_dummy",
                      "DummyApplication DummyFixture Result SyntheticApproval"),
    "dummy_reconciliation": ("dummy_exercise.dummy_reconciliation",
                             "Episode Observation Outcome Reader Receipt Request"),
    "dummy_lifecycle": ("dummy_exercise.dummy_lifecycle",
                        "Attempt CAPACITY Entry Fallback KnownGood Lifecycle MODES Withdrawal"),
}
MOVED = {old: (f"{PACKAGE}.{new}", names.split())
         for old, (new, names) in (SHIPPED | CALLER_ONLY).items()}
PACKAGES = {new.split(".")[0]: old in SHIPPED for old, (new, _) in (SHIPPED | CALLER_ONLY).items()}
PACKAGES["runtime"] = PACKAGES["context"] = PACKAGES["config"] = True
IMAGE = {name for name, shipped in PACKAGES.items() if shipped}


def python(code, *flags, cwd=ROOT, **options):
    return subprocess.run([sys.executable, *flags, "-c", code], cwd=cwd, text=True,
                          capture_output=True, timeout=30, **options)


# Earlier import paths

@pytest.mark.parametrize("old", MOVED)
def test_both_paths_give_the_same_objects(old):
    new, names = MOVED[old]
    before, after = importlib.import_module(old), importlib.import_module(new)
    for name in names:
        value = getattr(after, name)
        assert getattr(before, name) is value
        if isinstance(value, type) and name != "Scope":
            assert value.__module__.startswith(f"{PACKAGE}.{new.split('.')[1]}.")
            assert pickle.loads(f"c{old}\n{name}\n.".encode()) is value
    # One module object keeps a replaced attribute visible on both paths.
    # Memory setup moved to runtime.composition, so that path re-exports two modules.
    assert (before is after) is (old != f"{PACKAGE}.memory")


def test_memory_path_still_offers_the_combined_setup():
    from agentic_orchestrator import memory
    from agentic_orchestrator.retrieval import memory as retrieval
    from agentic_orchestrator.runtime import composition

    assert memory.configure is composition.configure
    assert memory._GOALS is composition._GOALS and memory._SOURCES is composition._SOURCES
    assert not hasattr(retrieval, "configure")


@pytest.mark.parametrize("old", MOVED)
@pytest.mark.parametrize("first", [0, 1])
def test_import_order_does_not_matter(old, first):
    paths = [old, MOVED[old][0]]
    name = MOVED[old][1][0]
    result = python("import importlib, sys\n"
                    f"a, b = (importlib.import_module(n) for n in {paths[first], paths[1 - first]})\n"
                    f"assert a.{name} is b.{name}\n"
                    "assert not {'ai_nn_controller', 'pydantic', 'zmq'} & set(sys.modules)", "-S")
    assert result.returncode == 0, result.stderr


def test_mixed_paths_pass_exact_type_checks():
    from agentic_orchestrator.skills import Approval, Lesson, review
    from agentic_orchestrator.workflows import skills

    scope = "synthetic-fixture/node:3"
    values = "gain-review", "1.0.0", scope, "fixture-v1", 100, 5
    old, new = Lesson(*values), skills.Lesson(*values)
    assert old == new and hash(old) == hash(new)
    for call, approve in ((review, skills.Approval), (skills.review, Approval)):
        for lesson, approved in ((old, new), (new, old)):
            report = call(mode="synthetic", name="gain-review", version="1.0.0", scope=scope,
                          now=101, lesson=lesson, approval=approve(approved, "reviewer", 101))
            assert report.approval == "approved" and report.guidance is lesson


def test_evaluator_labels_are_unchanged():
    from agentic_orchestrator.workflows.skills import evaluator

    assert evaluator("gain-review", "1.0.0", "synthetic-fixture/node:3") == (
        "658936e97a1ca0924f08f478057b90fd4be1cbefa170e9dffa1b01b91477d00f")
    assert evaluator("signal-review", "2.0.0", "synthetic-fixture/node:4") == (
        "8d8312ab3fc23cc333d65f31f84ca4d2c0cb672e15d79305f1266790cc67795b")


def test_catalogue_accepts_records_from_either_path():
    from agentic_orchestrator import dummy_packages
    from agentic_orchestrator.catalogue import skill_catalogue
    from agentic_orchestrator.skill_catalogue import Approval

    key = "dummy-gain-review", "1.0.0", "synthetic-fixture/node:3"
    for record in (Approval, skill_catalogue.Approval):
        book = dummy_packages.catalogue("synthetic")
        identity = book.select(*key, now=100).identity
        book.approve(record(identity, "reviewer", 100, 160), now=100)
        assert book.guidance(*key, now=101).identity == identity


@pytest.mark.parametrize("module,args", [
    ("dummy_skill", ()), ("dummy_skill", ("--fixture",)), ("dummy_skill", ("--other",)),
    ("twin", ()), ("twin", ("request", "twin-" + "0" * 32, "1")), ("twin", ("other",)),
    ("dummy_packages", ()), ("dummy_packages", ("--fixture",)), ("dummy_packages", ("--other",)),
])
def test_commands_match_on_both_paths(module, args):
    old = f"{PACKAGE}.{module}"
    runs = [subprocess.run([sys.executable, "-S", "-m", name, *args], cwd=ROOT, timeout=30,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True)
            for name in (old, MOVED[old][0])]
    assert len({(r.returncode, r.stdout, r.stderr) for r in runs}) == 1
    assert runs[0].returncode == int(args == ("--other",))
    assert bool(runs[0].stderr) is (args == ("--other",))


@pytest.mark.parametrize("name", [old for old in MOVED if "." not in old])
def test_root_files_run_quietly_as_scripts(name):
    result = subprocess.run([sys.executable, "-S", f"{name}.py"], cwd=ROOT, timeout=30,
                            capture_output=True, text=True)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


# Stored goals

@pytest.mark.parametrize("path", ["", "goal_lifecycle."])
def test_checkpoint_written_before_the_move_is_kept_byte_for_byte(tmp_path, path):
    goals = importlib.import_module(f"{PACKAGE}.{path}goals")
    storage = importlib.import_module(f"{PACKAGE}.{path}storage")
    raw = STORED.read_bytes()
    assert json.loads(raw)["namespace"] == "agentic_orchestrator.goals"
    (tmp_path / "goals.json").write_bytes(raw)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=4)
    book = storage.PersistentGoalBook(
        lambda: now, {"alice": ("operator", {("lab", f"node:{n}") for n in (3, 4, 5)})},
        storage.FileStore(tmp_path))
    views = [book.inspect(key) for key in ("live", "gone", "brief")]
    assert all(type(view.goal) is goals.Proposal for view in views)
    assert [(v.revision, v.goal.state, v.terminal_reason) for v in views] == [
        (2, "active", None), (3, "withdrawn", "revoked"), (3, "withdrawn", "expired")]
    assert (tmp_path / "goals.json").read_bytes() == raw


def test_goal_book_accepts_another_store():
    from contextlib import nullcontext
    from agentic_orchestrator.goal_lifecycle.storage import NAMESPACE, PersistentGoalBook

    class Local:
        def __init__(self):
            self.rows = {}

        def transaction(self):
            return nullcontext()

        def read(self, query):
            return [self.rows[query]] if query in self.rows else []

        def write(self, key, value, tags=None):
            self.rows[key] = value

    store = Local()
    PersistentGoalBook(lambda: datetime(2026, 1, 1, tzinfo=timezone.utc), {}, store)
    assert store.rows == {NAMESPACE: {"requests": [], "expired": []}}


# Dependencies

def modules():
    for name in PACKAGES:
        for path in sorted((SERVICE / name).rglob("*.py")):
            yield ".".join(path.relative_to(SERVICE).with_suffix("").parts), path


def imports(path):
    """Yield package-relative targets, and top-level names for everything else."""
    package = path.relative_to(SERVICE).parent.parts
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            yield from ((False, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                yield False, node.module
            else:
                assert node.level <= len(package) + 1
                yield True, ".".join((*package[:len(package) + 1 - node.level], node.module))


def test_canonical_modules_have_no_cycles_or_earlier_paths():
    known = dict(modules())
    assert {name.split(".")[0] for name in known} == set(PACKAGES)
    graph = {}
    for name, path in known.items():
        graph[name] = {target for local, target in imports(path) if local}
        assert graph[name] <= known.keys(), name
        external = {target.split(".")[0] for local, target in imports(path) if not local}
        assert external <= sys.stdlib_module_names, name
    tuple(TopologicalSorter(graph).static_order())


def test_service_packages_do_not_import_caller_only_packages():
    for name, path in modules():
        if name.split(".")[0] in IMAGE:
            assert {t.split(".")[0] for local, t in imports(path) if local} <= IMAGE, name


def test_assurance_is_independent_of_planning():
    allowed = {"assurance": set(), "dummy_exercise": {"assurance", "dummy_exercise"}}
    for name, path in modules():
        targets = {t.split(".")[0] for local, t in imports(path) if local}
        package = name.split(".")[0]
        if package in allowed:
            assert targets <= allowed[package], name
        else:
            assert not targets & allowed.keys(), name


# Image contents. The Dockerfile lists every file.

def image_files():
    for line in (SERVICE / "Dockerfile").read_text().splitlines():
        if line.startswith("COPY"):
            match = re.fullmatch(r"COPY --chmod=0444 (.+) (/\S+)", line)
            *sources, target = match[1].split() + [match[2]]
            for source in sources:
                yield source, target + Path(source).name if target.endswith("/") else target


def test_image_lists_exactly_the_service_files():
    expected = {"main.py": "/main.py"}
    expected |= {f"{old.split('.')[1]}.py": None for old in SHIPPED}
    expected |= {str(path.relative_to(SERVICE)): None for name in IMAGE
                 for path in (SERVICE / name).rglob("*.py")}
    expected |= {"config/defaults.yaml": None, "config/minimal.yaml": None}
    expected = {k: v or f"/{PACKAGE}/{k}" for k, v in expected.items()}
    listed = list(image_files())
    assert len(listed) == len(dict(listed)) and dict(listed) == expected


@pytest.fixture
def image(tmp_path):
    for source, target in image_files():
        path = tmp_path / target.lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SERVICE / source, path)
    # The image root is its own parent. Keep one level here so the lookup matches.
    (tmp_path / "root").mkdir()
    (tmp_path / "main.py").rename(tmp_path / "root" / "main.py")
    return tmp_path


def test_image_files_serve_both_paths_without_caller_only_code(image):
    code = f"""
import importlib, sys
sys.path.insert(0, {str(image)!r})
for old, (new, names) in {dict((k, MOVED[k]) for k in SHIPPED)!r}.items():
    for name in names:
        assert getattr(importlib.import_module(old), name) is getattr(importlib.import_module(new), name)
for old, (new, names) in {dict((k, MOVED[k]) for k in CALLER_ONLY)!r}.items():
    for path in (old, new):
        try:
            importlib.import_module(path)
        except ModuleNotFoundError:
            continue
        raise SystemExit('unexpected ' + path)
"""
    result = python(code, "-I", "-S", cwd=image)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("env,code,error", [
    ({}, 0, ""), ({"AGENTIC_ORCHESTRATOR_ENABLED": "yes"}, 2, "must be true or false"),
    ({"AGENTIC_ORCHESTRATOR_ENABLED": "true", "AGENTIC_INSPECTION": "yes"}, 2, "inspection"),
    ({"AGENTIC_ORCHESTRATOR_ENABLED": "true", "AGENTIC_SYNTHETIC_MCP": "true"}, 2, "inspection"),
    ({"AGENTIC_ORCHESTRATOR_ENABLED": "true", "AGENTIC_ORCHESTRATOR_STORE": "/missing"}, 1,
     "store unavailable"),
])
def test_image_entry_point_exit_codes(image, env, code, error):
    result = subprocess.run([sys.executable, "-I", "-S", "-X", "importtime", "root/main.py"],
                            env=env, cwd=image, capture_output=True, text=True, timeout=30)
    assert result.returncode == code and error in result.stderr
    if env.get("AGENTIC_ORCHESTRATOR_ENABLED") != "true":
        assert PACKAGE not in result.stderr  # off loads nothing from the package


def test_enabled_service_loads_only_goal_and_retrieval_code():
    result = python("import sys\nimport agentic_orchestrator.runtime.service\n"
                    "from agentic_orchestrator.runtime.composition import configure\n"
                    "print(*sorted(m for m in sys.modules if m.startswith('agentic_orchestrator.')))\n"
                    "assert not {'socket', 'asyncio', 'subprocess'} & set(sys.modules)", "-S")
    assert result.returncode == 0, result.stderr
    assert {name.split(".")[1] for name in result.stdout.split()} == {
        "goal_lifecycle", "observation", "retrieval", "runtime"}


def test_service_configuration_is_exact():
    from agentic_orchestrator.runtime.service import ServiceConfig

    assert ServiceConfig.from_env({}) == ServiceConfig(False, False)
    assert ServiceConfig.from_env({"AGENTIC_INSPECTION": "true"}) == ServiceConfig(True, False)
    for env in ({"AGENTIC_INSPECTION": "TRUE"}, {"AGENTIC_SYNTHETIC_MCP": "1"},
                {"AGENTIC_SYNTHETIC_MCP": "true"}):
        with pytest.raises(ValueError):
            ServiceConfig.from_env(env)
