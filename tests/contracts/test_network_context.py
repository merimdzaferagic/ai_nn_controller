"""Records of a network: identity, scope, claims, unknowns, bounds and stable encoding."""

from dataclasses import FrozenInstanceError, fields, replace
import json
import subprocess
import sys
from pathlib import Path

import pytest

from agentic_orchestrator.context import contracts as c

ROOT = Path(__file__).resolve().parents[2]
SEEN = c.Claim("discovery", "observed", 100, 160)
SAID = c.Claim("profile", "declared", 50, 5000, 0.9)
SCHEMA = '{"properties":{"level":{"maximum":5,"type":"number"}},"type":"object"}'


def parts(**changes):
    found = {
        "generation": 1, "created_at": 100, "valid_until": 160,
        "controllers": (c.Controller("lab", "http://controller:8000", "synthetic", "bench", SEEN),),
        "nodes": (c.Node("lab", "3", SEEN), c.Node("lab", "4", SEEN)),
        "applications": (c.Application("lab", "Demo", SEEN, "running"),),
        "memberships": (c.Membership("lab", "Demo", "3", True, True, SEEN),
                        c.Membership("lab", "Demo", "4", True, False, SEEN)),
        "measurements": (c.Measurement("lab", "Demo", "3", "level", SEEN),
                         c.Measurement("lab", "Demo", "4", "level", SEEN)),
        "operations": (c.Operation("lab", "Demo", "Demo_hold", "operation", ("3",), SCHEMA, SEEN),),
    }
    return found | changes


def snapshot(**changes):
    return c.snapshot(**parts(**changes))


LEVEL = c.ref("measurement", "lab", "Demo", "3", "level")


# Identity

def test_references_are_stable_scoped_and_reversible_to_one_record():
    first, later = snapshot(), snapshot(generation=2, created_at=120, valid_until=180)
    assert [n.ref for n in first.nodes] == ["node:lab:3", "node:lab:4"] == [n.ref for n in later.nodes]
    assert LEVEL == "measurement:lab:Demo:3:level" == first.measurements[0].ref
    assert first.find(LEVEL) is first.measurements[0] and first.find("node:other:3") is None
    assert len({r.ref for r in first.records()}) == len(first.records())


@pytest.mark.parametrize("one,other", [
    (("a", "b:c"), ("a:b", "c")), (("a b",), ("a_b",)), (("x" * 200,), ("x" * 201,))])
def test_awkward_names_get_distinct_valid_references(one, other):
    refs = {c.ref("node", *one), c.ref("node", *other)}
    assert len(refs) == 2 and all(len(r) <= 128 and r.startswith("node:") for r in refs)


def test_same_names_on_two_controllers_are_different_things():
    other = c.Controller("lab2", "http://controller2:8000", "synthetic", "bench", SEEN)
    found = snapshot(controllers=(*parts()["controllers"], other),
                     nodes=(*parts()["nodes"], c.Node("lab2", "3", SEEN)))
    assert found.find("node:lab:3") != found.find("node:lab2:3")


@pytest.mark.parametrize("changes", [
    {"nodes": (c.Node("lab", "3", SEEN), c.Node("lab", "4", SEEN), c.Node("other", "3", SEEN))},
    {"applications": (c.Application("other", "Demo", SEEN),)},
    {"memberships": (c.Membership("lab", "Demo", "9", True, False, SEEN),)},
    {"memberships": (c.Membership("lab", "Other", "3", True, False, SEEN),)},
    {"measurements": (c.Measurement("lab", "Demo", "9", "level", SEEN),)},
    {"operations": (c.Operation("lab", "Other", "x", "unknown", (), "{}", SEEN),)},
    {"operations": (c.Operation("lab", "Demo", "x", "unknown", ("9",), "{}", SEEN),)},
    {"relations": (c.Relation("link", "node:lab:3", "node:lab:9", SAID),)},
    {"meanings": (c.Meaning("node:lab:9", "role", "relay", SAID),)},
    {"gaps": (c.Gap("application:other:Demo", "timeout"),)},
])
def test_records_outside_the_snapshot_are_refused(changes):
    with pytest.raises(ValueError, match="unknown"):
        snapshot(**changes)


@pytest.mark.parametrize("name", ["nodes", "applications", "memberships", "measurements", "operations"])
def test_a_repeated_identity_is_refused_even_if_the_content_differs(name):
    first = parts()[name][0]
    again = replace(first, claim=c.Claim("other", "observed", 90, 160))
    with pytest.raises(ValueError, match="repeated"):
        snapshot(**{name: (*parts()[name], again)})


# Claims, unknown and contested values

def test_names_alone_say_nothing_about_domain_unit_or_topology():
    found = snapshot()
    assert found.meaning(LEVEL, "unit") == (None, "unknown")
    assert found.meaning("node:lab:3", "domain") == (None, "unknown")
    assert found.relations == () and "unknown" not in c.encode(found)


def test_a_meaning_keeps_its_own_source_apart_from_the_discovered_record():
    found = snapshot(meanings=(c.Meaning(LEVEL, "unit", "dB", SAID),))
    assert found.meaning(LEVEL, "unit") == ("dB", "declared")
    assert found.find(LEVEL).claim.basis == "observed" and found.meanings[0].claim.source == "profile"


def test_conflicting_meanings_are_both_kept_and_give_no_value():
    other = replace(SAID, source="profile2")
    found = snapshot(meanings=(c.Meaning(LEVEL, "unit", "dB", SAID), c.Meaning(LEVEL, "unit", "W", other)))
    assert len(found.meanings) == 2 and found.meaning(LEVEL, "unit") == (None, "conflict")
    agreed = snapshot(meanings=(c.Meaning(LEVEL, "unit", "dB", SAID), c.Meaning(LEVEL, "unit", "dB", other)))
    assert agreed.meaning(LEVEL, "unit") == ("dB", "declared")


@pytest.mark.parametrize("claim", [replace(SAID, until=99), replace(SAID, availability="withdrawn")])
def test_an_expired_or_withdrawn_meaning_gives_no_value(claim):
    assert snapshot(meanings=(c.Meaning(LEVEL, "unit", "dB", claim),)).meaning(LEVEL, "unit") == (
        None, "unknown")


@pytest.mark.parametrize("name,value", [("unit", "unknown"), ("domain", "unknown"), ("domain", ""),
                                        ("colour", "red"), ("unit", None), ("unit", "d B")])
def test_an_unknown_value_has_only_one_form(name, value):
    with pytest.raises(ValueError):
        c.Meaning(LEVEL, name, value, SAID)


def test_text_meanings_are_bounded_and_printable():
    assert c.Meaning(LEVEL, "purpose", "Keeps the level steady.", SAID).value
    for value in ("", " ", "x" * 513, "a\x1b[31mb", "a\u202eb"):
        with pytest.raises(ValueError):
            c.Meaning(LEVEL, "purpose", value, SAID)


def test_claims_expire_and_can_be_withdrawn():
    assert SEEN.current(100) and SEEN.current(159.9) and not SEEN.current(160) and not SEEN.current(99)
    assert not replace(SEEN, availability="unavailable").current(120)
    found = snapshot()
    assert found.current(120) and not found.current(160) and not found.current(99)


@pytest.mark.parametrize("change", [
    {"basis": "guessed"}, {"until": 100}, {"at": float("nan")}, {"until": float("inf")},
    {"confidence": 1.1}, {"confidence": True}, {"availability": "allowed"}, {"source": "a b"},
    {"until": 100 + c.MAX_VALIDITY + 1}])
def test_malformed_claims_are_refused(change):
    with pytest.raises(ValueError):
        replace(SEEN, **change)


def test_a_claim_from_the_future_is_refused():
    with pytest.raises(ValueError, match="later"):
        snapshot(nodes=(c.Node("lab", "3", replace(SEEN, at=101)), c.Node("lab", "4", SEEN)))


# Capability is not authority

def test_no_record_can_state_a_permission_or_carry_arguments():
    names = {f.name for kind in (*c.RECORDS.values(), c.Claim, c.Snapshot) for f in fields(kind)}
    assert not names & {"permission", "authority", "approved", "allowed", "arguments", "token",
                        "credential", "command", "call", "url", "path", "handler"}


def test_an_operation_has_a_kind_and_an_exact_schema_digest():
    first = parts()["operations"][0]
    assert first.digest != replace(first, schema='{"type":"object"}').digest
    assert first.digest == replace(first, claim=SAID).digest
    for change in ({"kind": "allowed"}, {"schema": "{"}, {"schema": "[]"}, {"schema": '{"b":1, "a":2}'},
                   {"schema": '{"a":1,"a":2}'}, {"schema": '{"a":NaN}'}, {"nodes": ("3", "3")}):
        with pytest.raises(ValueError):
            replace(first, **change)


def test_a_command_exposed_as_a_tool_stays_a_command():
    command = c.Operation("lab", "Demo", "Demo_set", "command", ("3",), "{}", SEEN)
    assert snapshot(operations=(command,)).operations[0].kind == "command"


@pytest.mark.parametrize("origin", [
    "http://user:secret@controller:8000", "http://controller:8000/path", "http://controller?token=x",
    "file:///etc/passwd", "controller:8000", "http://controller:99999", None])
def test_an_origin_holds_no_credentials_or_path(origin):
    with pytest.raises(ValueError):
        c.Controller("lab", origin, "synthetic", "bench", SEEN)


# Bounds

@pytest.mark.parametrize("name", list(c.LIMITS))
def test_every_collection_is_bounded(name):
    with pytest.raises(ValueError, match="unbounded"):
        snapshot(**{name: (c.Node("lab", "3", SEEN),) * (c.LIMITS[name] + 1)})


def test_oversized_text_schema_and_document_are_refused(monkeypatch):
    with pytest.raises(ValueError):
        c.Node("lab", "x" * 257, SEEN)
    with pytest.raises(ValueError):
        c.Operation("lab", "Demo", "x", "unknown", (), json.dumps({"a": "x" * c.MAX_SCHEMA}), SEEN)
    monkeypatch.setattr(c, "MAX_BYTES", 500)
    with pytest.raises(ValueError, match="oversized"):
        c.encode(snapshot())


def test_records_are_immutable():
    with pytest.raises(FrozenInstanceError):
        snapshot().generation = 2


# Encoding

def test_encoding_is_deterministic_and_round_trips():
    full = snapshot(relations=(c.Relation("link", "node:lab:3", "node:lab:4", SAID),),
                    meanings=(c.Meaning(LEVEL, "unit", "dB", SAID),),
                    gaps=(c.Gap("application:lab:Demo", "truncated"),))
    shuffled = c.snapshot(**{k: tuple(reversed(v)) if type(v) is tuple else v for k, v in parts(
        relations=full.relations, meanings=full.meanings, gaps=full.gaps).items()})
    assert full == shuffled and c.encode(full) == c.encode(shuffled)
    again = c.decode(c.encode(full))
    assert again == full and c.encode(again) == c.encode(full) and again.digest == full.digest
    assert not full.complete and snapshot().complete


def test_digest_follows_content_and_not_time():
    first = snapshot()
    moved = c.Claim("discovery", "observed", 110, 170)
    later = c.snapshot(**{k: tuple(replace(r, claim=moved) for r in v) if type(v) is tuple else v
                          for k, v in parts(generation=9, created_at=120, valid_until=180).items()})
    assert first.digest == later.digest
    for change in ({"applications": (c.Application("lab", "Demo", SEEN, "paused"),)},
                   {"gaps": (c.Gap("node:lab:3", "timeout"),)},
                   {"nodes": (c.Node("lab", "3", replace(SEEN, availability="unavailable")),
                              c.Node("lab", "4", SEEN))}):
        assert snapshot(**change).digest != first.digest


def damaged():
    good = json.loads(c.encode(snapshot()))
    yield dict(good, schema="network-context/2")
    yield dict(good, extra=1)
    yield {k: v for k, v in good.items() if k != "gaps"}
    yield dict(good, nodes=[dict(good["nodes"][0], permission="all"), good["nodes"][1]])
    yield dict(good, nodes=good["nodes"][::-1])
    yield dict(good, nodes=[good["nodes"][0], "node"])
    yield dict(good, nodes={"0": 1})
    yield dict(good, generation=True)
    yield dict(good, generation=0)
    yield dict(good, valid_until=100)
    yield dict(good, applications=[dict(good["applications"][0], claim=None)])
    yield dict(good, operations=[dict(good["operations"][0], nodes="3")])


@pytest.mark.parametrize("doc", list(damaged()))
def test_malformed_or_other_versions_are_refused(doc):
    with pytest.raises(ValueError):
        c.decode(json.dumps(doc))


def test_repeated_keys_and_deep_nesting_are_refused():
    raw = c.encode(snapshot())
    with pytest.raises(ValueError):
        c.decode(raw.replace('"generation":1', '"generation":1,"generation":1'))
    with pytest.raises(ValueError):
        c.decode('{"a":' + "[" * 200000)


def test_contracts_load_without_a_network_client_or_installed_package():
    code = ("import sys\nimport agentic_orchestrator.context.contracts\n"
            "assert not {'socket', 'asyncio', 'subprocess', 'ssl'} & set(sys.modules)\n"
            "assert not [m for m in sys.modules if m.split('.')[0] in ('ai_nn_controller', 'zmq')]")
    result = subprocess.run([sys.executable, "-S", "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_the_documented_example_runs():
    text = (ROOT / "agentic_orchestrator" / "CONTEXT.md").read_text()
    code = text.split("## References and versions")[1].split("```python\n")[1].split("```")[0]
    result = subprocess.run([sys.executable, "-S", "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
