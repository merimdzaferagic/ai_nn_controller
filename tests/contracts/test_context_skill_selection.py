"""Which declared skills fit a node now: exact matches of verified facts, or a reason."""

from dataclasses import replace
import json

import pytest

from agentic_orchestrator.context import contracts as c
from agentic_orchestrator.context import skill_selection as k
from test_context_correlation import sample
from test_context_graph import NOW, OTHER, SAID, SEEN, domains, node, records

LEVEL = "measurement:lab:One:3:level"
DECLARED = {"skill": "dummy-review", "version": "1.0.0", "scope": "bench/node:lab:3", "sha256": "a" * 64,
            "handler": "dummy-threshold@1.0.0", "domains": ["dummy"], "outputs": ["review"],
            "capabilities": [{"kind": "measurement", "name": "level", "app": "One", "means": {"unit": "dB"}}],
            "evidence": [{"metric": "gain", "unit": "dB"}]}


def read(*skills, **changes):
    return k.SkillSelector.read(json.dumps({"version": 1, "skills": list(skills or (DECLARED,))} | changes))


def said(unit="dB", claim=SAID, **words):
    return *domains(**(words or {"n3": "dummy"})), c.Meaning(LEVEL, "unit", unit, claim)


def snap(generation=1, until=NOW + 60, **changes):
    return c.snapshot(generation, NOW, until, **records(**{"meanings": said()} | changes))


def gain(name="s1", **changes):
    return sample(name, **{"metric": "gain", "unit": "dB"} | changes)


def select(*skills, readings=None, found=None, now=NOW, **changes):
    readings = (gain(),) if readings is None else readings
    return read(*skills).select(readings, found or snap(**changes), now)


def reason(*skills, **options):
    match, = select(*skills, **options)
    assert (match.reason is None) is bool(match.evidence) is bool(match.capabilities) is (match.valid_until is not None)
    return match.reason


def capability(**changes):
    return DECLARED | {"capabilities": [DECLARED["capabilities"][0] | changes]}


def test_a_match_names_everything_it_rests_on():
    match, = select()
    assert (match.reason, match.skill, match.version, match.scope) == (None, "dummy-review", "1.0.0", "bench/node:lab:3")
    assert (match.digest, match.handler, match.outputs) == ("a" * 64, "dummy-threshold@1.0.0", ("review",))
    assert (match.node, match.domain, match.capabilities, match.evidence) == (node(3), "dummy", (LEVEL,), ("s1",))
    assert match.valid_until == NOW + 59 and match.authorized is False    # the sample expires first


def test_the_answer_does_not_depend_on_any_order():
    other = DECLARED | {"skill": "another", "scope": "bench/node:lab:4"}
    readings = gain(), gain("s2", source="two"), gain("s3", n=4)
    one, two = (select(*skills, readings=rows) for skills, rows in (((DECLARED, other), readings), ((other, DECLARED), readings[::-1])))
    assert one == two and [m.skill for m in one] == ["another", "dummy-review"]
    assert one[1].evidence == ("s1", "s2") and one[0].reason == "unknown-domain"


@pytest.mark.parametrize("changes,expected", [
    ({"meanings": said(n3="plant")}, "another-domain"), ({"meanings": said(n4="dummy")}, "unknown-domain"),
    ({"meanings": (*said(), *domains(OTHER, n3="plant"))}, "unknown-domain"),
    ({"meanings": said("percent")}, "another-meaning"), ({"meanings": said()[:1]}, "unknown-meaning"),
    ({"meanings": (*said(), c.Meaning(LEVEL, "unit", "percent", OTHER))}, "disputed-meaning"),
    ({"meanings": said(claim=c.Claim("site", "declared", 0, NOW + 1)), "now": NOW + 2}, "unknown-meaning"),
    ({"measurements": ()}, "missing-capability"), ({"readings": ()}, "missing-evidence"),
    ({"readings": (gain(metric="level"),)}, "missing-evidence"), ({"readings": (gain(n=4),)}, "missing-evidence"),
    ({"readings": (gain(unit="percent"),)}, "another-unit"),
    ({"readings": (gain(environment_id="field"),)}, "another-environment"),
    ({"readings": (gain(environment_type="physical"),)}, "another-environment"),
    ({"readings": (gain(valid_until=NOW),)}, "stale-evidence"),
    ({"readings": (gain(measured_at=NOW + 1, received_at=NOW + 1),)}, "stale-evidence")])
def test_anything_else_gives_a_reason_and_no_match(changes, expected):
    if "measurements" in changes:
        changes["meanings"] = domains(n3="dummy")
    assert reason(**changes) == expected


@pytest.mark.parametrize("claim", [c.Claim("lab", "observed", NOW, NOW + 60, availability="unavailable"),
                                   c.Claim("lab", "observed", NOW, NOW + 1)])
def test_a_capability_that_is_no_longer_there_is_not_used(claim):
    row = c.Measurement("lab", "One", "3", "level", claim)
    assert reason(measurements=(row,), now=NOW + 2) == "stale-capability"
    app = c.Application("lab", "One", claim)    # its app is gone, even if its own record is not
    assert reason(applications=(app, c.Application("lab", "Two", SEEN)), now=NOW + 2) == "stale-capability"


def test_two_equal_capabilities_are_not_chosen_from():
    assert reason(capability(app=None)) == "ambiguous-capability"
    assert reason(capability(app="Two")) == "unknown-meaning"
    assert reason(capability(app="None")) == "missing-capability"


def test_an_operation_can_be_required_but_only_where_it_names_the_node():
    hold, tune = ({"kind": "operation", "name": n} for n in ("One_hold", "One_tune"))
    match, = select(DECLARED | {"capabilities": [hold, DECLARED["capabilities"][0]]})
    assert match.capabilities == (LEVEL, "operation:lab:One:One_hold")
    assert reason(DECLARED | {"capabilities": [tune]}) == "missing-capability"


@pytest.mark.parametrize("scope,expected", [("bench/node:lab:9", "unknown-node"), ("hall/node:lab:3", "another-environment"),
                                            ("bench/node:other:3", "unknown-node"), ("bench/application:lab:one", "unknown-node")])
def test_the_scope_is_exact(scope, expected):
    assert reason(DECLARED | {"scope": scope}) == expected


def test_without_a_current_context_nothing_matches():
    assert reason(now=NOW + 60) == "no-context" == reason(now=NOW - 1)
    match, = read().select((gain(),), None, NOW)
    assert match.reason == "no-context"


@pytest.mark.parametrize("changes", [
    {"skill": "Dummy"}, {"version": "1"}, {"scope": "bench"}, {"sha256": "a"}, {"handler": "os.system"}, {"handler": None},
    {"handler": "dummy-threshold"}, {"domains": []}, {"domains": "dummy"}, {"domains": ["dummy", "dummy"]}, {"outputs": []},
    {"outputs": ["a b"]}, {"capabilities": []}, {"evidence": []}, {"evidence": [{"metric": "gain"}]}, {"command": "x"},
    {"evidence": DECLARED["evidence"] * 2}, {"capabilities": DECLARED["capabilities"] * 2},
    {"capabilities": [{"kind": "url", "name": "level"}]}, {"capabilities": [{"kind": "measurement", "name": ""}]},
    {"capabilities": [{"kind": "measurement", "name": "level", "means": {"domain": "dummy"}}]},
    {"capabilities": [{"kind": "measurement", "name": "level", "means": {"purpose": "x"}}]},
    {"capabilities": [{"kind": "measurement", "name": "level", "means": []}]}])
def test_a_declaration_is_exact(changes):
    with pytest.raises(ValueError):
        read(DECLARED | changes)


def test_the_document_is_exact_and_bounded():
    for changes in ({"version": 2}, {"version": True}, {"skills": []}, {"skills": {}}, {"extra": 1}, {"skills": [DECLARED] * 2},
                    {"skills": [DECLARED | {"skill": f"s{n}"} for n in range(17)]}, {"skills": [{}]}, {"skills": [1]}):
        with pytest.raises(ValueError):
            read(**changes)
    with pytest.raises(ValueError):
        select(readings=[gain()])
    with pytest.raises(ValueError):
        k.SkillSelector([replace(read().skills[0]), "x"])
