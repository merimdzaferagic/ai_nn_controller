"""Both local sources must pass the same read-only contract."""

from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

from agentic_orchestrator.goals import Proposal

SPACE = dict(orchestrator="observer", environment_type="synthetic", environment_id="lab")
KEY = dict(**SPACE, goal="g", scope="node:3")
NOW = datetime.fromtimestamp(100, timezone.utc)
ACCESS = {"alice": ("operator", {("lab", "node:3")})}
MAIN = Path(__file__).resolve().parents[2] / "agentic_orchestrator/main.py"


@pytest.fixture(params=["memory", "file"])
def source(request, tmp_path):
    from agentic_orchestrator.memory import Query, Reference, configure

    path = tmp_path / "references.json"
    config = dict(**SPACE, backend=request.param)
    record = Reference(**KEY, event="e", decision="d", category="evidence",
                       observed_at=98, valid_until=103, confidence=.8, provenance="meter", revoked=False)
    query = Query(**KEY, max_age=3, min_confidence=.8, budget=3)

    def open_source(*items):
        if request.param == "file":
            path.write_text(json.dumps(dict(namespace="agentic_orchestrator.memory",
                                            version=1, records=list(map(asdict, items)))))
            config["path"] = str(path)
            items = ()
        env = {"AGENTIC_MEMORY": json.dumps(config)}
        return configure(env, lambda: NOW, ACCESS, items)[1]

    return open_source, record, query


def test_exact_order_and_budget(source):
    build, row, query = source
    lesson = replace(row, event="a", category="lesson")
    constraint = replace(row, event="b", category="operator_constraint", observed_at=99)
    for rows in [(row, lesson, constraint), (constraint, lesson, row)]:
        memory = build(*rows)
        assert memory.retrieve(query) == (constraint, lesson, row)
        assert memory.retrieve(replace(query, budget=1)) == (constraint,)
        assert memory.retrieve(query) == (constraint, lesson, row)


@pytest.mark.parametrize("change", [
    dict(observed_at=97, valid_until=102), dict(observed_at=101), dict(valid_until=100),
    dict(revoked=True), dict(confidence=.79), dict(scope="node:4"), dict(goal="another"),
])
def test_exclusions(source, change):
    build, row, query = source
    assert build(replace(row, **change)).retrieve(query) == ()


@pytest.mark.parametrize("change", [
    dict(orchestrator="other"), dict(environment_type="physical"),
    dict(environment_type="twin"), dict(environment_id="other"),
])
def test_namespace_bound_independently_of_query(source, change):
    build, row, query = source
    with pytest.raises(ValueError):
        build(replace(row, **change))
    with pytest.raises(ValueError):
        build(row).retrieve(replace(query, **change))


@pytest.mark.parametrize("change", [
    dict(provenance=""), dict(category="policy"), dict(revoked=1),
    dict(confidence=True), dict(confidence=float("nan")), dict(decision=""),
    dict(valid_until=104),
])
def test_bad_records(source, change):
    build, row, query = source
    with pytest.raises(ValueError):
        build(replace(row, **change))


def test_replay_and_capacity(source):
    build, row, query = source
    with pytest.raises(ValueError):
        build(row, replace(row, revoked=True))
    with pytest.raises(ValueError):
        build(*(replace(row, event=str(i)) for i in range(33)))


@pytest.mark.parametrize("change", [
    dict(budget=33), dict(budget=True), dict(budget=0), dict(max_age=0),
    dict(goal="x"*129), dict(min_confidence=-1), dict(scope="*"),
])
def test_bad_query(source, change):
    build, row, query = source
    with pytest.raises(ValueError):
        build(row).retrieve(replace(query, **change))


@pytest.mark.parametrize("goal_backend", ["memory", "file"])
@pytest.mark.parametrize("adapter", [None, "off", "memory", "file"])
def test_independent_selection_and_restart(tmp_path, goal_backend, adapter):
    from agentic_orchestrator.memory import configure

    folder = tmp_path / "goals"
    folder.mkdir()
    env = {"AGENTIC_GOAL_BACKEND": goal_backend}
    if goal_backend == "file":
        env["AGENTIC_ORCHESTRATOR_STORE"] = str(folder)
    if adapter:
        config = dict(backend=adapter)
        if adapter != "off":
            config.update(SPACE)
        if adapter == "file":
            path = tmp_path / "empty"
            path.write_text('{"namespace":"agentic_orchestrator.memory","version":1,"records":[]}')
            config["path"] = str(path)
        env["AGENTIC_MEMORY"] = json.dumps(config)
    book, memory = configure(env, lambda: NOW, ACCESS)
    assert (memory is None) == (adapter in (None, "off"))
    goal = Proposal("g", "alice", "operator", "lab", "node:3", "Review", ("Hold",),
                    5, 1, 30, NOW, NOW.replace(hour=1), "v1", "request", "lineage", "active")
    created = book.create("alice", goal, "r")
    assert book.inspect("g") == created
    checkpoint = folder / "goals.json"
    if goal_backend == "file":
        before = checkpoint.read_bytes()
        configure({}, lambda: NOW, ACCESS)
        legacy = {"AGENTIC_ORCHESTRATOR_STORE": str(folder)}
        assert configure(legacy, lambda: NOW, ACCESS)[0].inspect("g") == created
        assert checkpoint.read_bytes() == before
    else:
        with pytest.raises(KeyError):
            configure(env, lambda: NOW, ACCESS)[0].inspect("g")
        assert not checkpoint.exists()


@pytest.mark.parametrize("env", [
    {"AGENTIC_GOAL_BACKEND": "unknown"}, {"AGENTIC_GOAL_BACKEND": "file"},
    {"AGENTIC_GOAL_BACKEND": "memory", "AGENTIC_ORCHESTRATOR_STORE": "/missing"},
    {"AGENTIC_MEMORY": '{"backend":"unknown"}'},
    {"AGENTIC_MEMORY": '{"backend":"off","path":"/tmp"}'},
    {"AGENTIC_MEMORY": '{"backend":"file","backend":"off"}'},
    {"AGENTIC_MEMORY": json.dumps(dict(**SPACE, backend="file", path="/missing"))},
])
def test_invalid_config_at_entrypoint(env):
    for enabled in (None, "false", "true"):
        settings = env.copy()
        if enabled:
            settings["AGENTIC_ORCHESTRATOR_ENABLED"] = enabled
        result = subprocess.run([sys.executable, "-I", "-S", MAIN], env=settings,
                                capture_output=True, timeout=2)
        assert result.returncode == (1 if enabled == "true" else 0)
        assert b"running" not in result.stdout


def test_snapshot_replacement_deletion_and_no_fallback(tmp_path):
    from agentic_orchestrator.memory import Query, configure

    path = tmp_path / "memory.json"
    env = {"AGENTIC_MEMORY": json.dumps(dict(**SPACE, backend="file", path=str(path)))}
    query = Query(**KEY, max_age=4, min_confidence=.7, budget=3)
    item = dict(**KEY, event="e", decision="d", category="lesson", observed_at=98,
                valid_until=103, confidence=.8, provenance="meter", revoked=False)
    doc = dict(namespace="agentic_orchestrator.memory", version=1, records=[item])
    path.write_text(json.dumps(doc))
    memory = configure(env, lambda: NOW, ACCESS)[1]
    assert memory.retrieve(query)[0].event == "e"
    item["revoked"] = True
    path.write_text(json.dumps(doc))
    assert memory.retrieve(query) == ()
    for bad in [dict(doc, version=True), dict(doc, version=2),
                dict(doc, namespace="agentic_orchestrator.goals"),
                dict(doc, records=[dict(item, action="allow")]),
                dict(doc, records=[{k: v for k, v in item.items() if k != "provenance"}]),
                dict(doc, records=[{k: v for k, v in item.items() if k != "revoked"}])]:
        path.write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            memory.retrieve(query)
        assert json.loads(path.read_text()) == bad
    path.write_text(json.dumps(doc) + " " * 65536)
    with pytest.raises(ValueError):
        memory.retrieve(query)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        memory.retrieve(query)
    assert not path.exists()


def test_expiry_and_clock_rollback():
    from agentic_orchestrator.memory import Query, Reference, configure

    times = iter([100, 103, 101])
    env = {"AGENTIC_MEMORY": json.dumps(SPACE)}
    item = Reference(**KEY, event="e", decision="d", category="lesson", observed_at=98,
                     valid_until=103, confidence=.8, provenance="meter", revoked=False)
    memory = configure(env, lambda: datetime.fromtimestamp(next(times), timezone.utc),
                       ACCESS, (item,))[1]
    query = Query(**KEY, max_age=5, min_confidence=0, budget=1)
    assert memory.retrieve(query) == (item,)
    assert memory.retrieve(query) == ()
    with pytest.raises(ValueError):
        memory.retrieve(query)


def test_entrypoint_restart(tmp_path):
    import selectors

    path = tmp_path / "memory.json"
    raw = b'{"namespace":"agentic_orchestrator.memory","version":1,"records":[]}'
    path.write_bytes(raw)
    config = json.dumps(dict(**SPACE, backend="file", path=str(path)))
    for enabled in ("true", "false", "true"):
        env = {"AGENTIC_ORCHESTRATOR_ENABLED": enabled, "AGENTIC_MEMORY": config}
        with subprocess.Popen([sys.executable, "-I", "-S", MAIN], env=env,
                              stdout=subprocess.PIPE) as proc, selectors.DefaultSelector() as sel:
            try:
                sel.register(proc.stdout, selectors.EVENT_READ)
                assert sel.select(timeout=5)
                line = proc.stdout.readline()
                if enabled == "true":
                    assert b"observe-only" in line
                    proc.terminate()
                else:
                    assert b"disabled" in line
                assert proc.wait(timeout=5) == 0
            finally:
                proc.kill()
        assert path.read_bytes() == raw


def test_ineligible_recent_rows_do_not_consume_the_limit(source):
    build, row, query = source
    records = (
        replace(row, event="other", observed_at=99, goal="b"),
        replace(row, event="withdrawn", observed_at=99, revoked=True),
        row,
    )
    assert build(*records).retrieve(replace(query, budget=1)) == (row,)
