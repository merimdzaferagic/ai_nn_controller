"""Correlation: matched samples of explicitly joined things, or the reason why there is no answer."""

import asyncio
from dataclasses import replace
import json

import pytest

from agentic_orchestrator.context import contracts as c
from agentic_orchestrator.context import correlation as k
from agentic_orchestrator.context.graph import graph
from agentic_orchestrator.observation.collector import Collector
from agentic_orchestrator.observation.metrics import MetricObservation
from test_context_graph import NOW, OTHER, SAID, link, node, records

UNITS = [{"name": "mW", "dimension": "power", "factor": 0.001}, {"name": "W", "dimension": "power"},
         {"name": "degC", "dimension": "temperature", "offset": 273.15}, {"name": "K", "dimension": "temperature"},
         {"name": "bar", "dimension": "pressure"}]
SAME = {"name": "same", "method": "agreement", "options": {"tolerance": 0.5}, "window": 2, "max_age": 30, "terms": [
    {"name": "a", "metric": "power.in", "unit": "W"}, {"name": "b", "metric": "power.out", "unit": "W"}]}
LINKED = {"name": "linked", "method": "agreement", "options": {"tolerance": 0.5}, "window": 2, "max_age": 30, "terms": [
    {"name": "near", "metric": "power.in", "unit": "W"},
    {"name": "far", "metric": "power.in", "unit": "W", "relation": "link"}]}


def make(*policies, units=UNITS, methods=None, **options):
    raw = json.dumps({"version": 1, "units": units, "policies": list(policies or (SAME, LINKED))})
    return k.Correlator.read(raw, methods, **options)


def sample(name, metric="power.in", value=5.0, at=NOW - 1, n=3, source="one", unit="W", **changes):
    where = n if isinstance(n, str) else node(n)
    return MetricObservation(**{
        "observation_id": name, "source_id": source, "producer": "dummy", "environment_type": "synthetic",
        "environment_id": "bench", "node": where.rsplit(":", 1)[1], "resource": where, "metric": metric, "unit": unit,
        "value": value, "measured_at": at, "received_at": at, "valid_until": at + 60} | changes)


def pair(value=5.2, at=NOW - 1, **changes):
    return sample("a"), sample("b", "power.out", value, at, **changes)


def ask(*readings, policy="same", subject=node(3), correlator=None, now=NOW, **changes):
    return (correlator or make()).correlate(policy, subject, readings, graph(c.snapshot(
        1, NOW, NOW + 60, **records(**changes)), now))


def with_terms(policy, **changes):
    """The policy with changes to its second term."""
    return policy | {"terms": [policy["terms"][0], policy["terms"][1] | changes]}


# Answers

def test_matched_samples_give_an_outcome_with_every_reference():
    found = ask(*pair())
    assert (found.status, found.outcome, found.reason) == ("matched", "agree", None)
    assert found.support == ("a", "b") and not found.conflicts and not found.ignored
    assert (found.first, found.last, found.valid_until) == (NOW - 1, NOW - 1, NOW + 29)
    assert found.means == "temporal-association"
    assert ask(*pair(9.0)).outcome == "differ"


def test_the_same_input_in_any_order_gives_the_same_answer():
    readings = (*pair(), sample("old", at=NOW - 9), sample("a2", source="two", value=5.0), sample("x", "other"))
    assert ask(*readings) == ask(*readings[::-1]) and ask(*readings).support == ("a", "a2", "b")


def test_a_method_can_be_added_without_a_change_here():
    methods = {"dummy-ratio": lambda options, terms: lambda values: "high" if values["a"] / values["b"] > options["above"] else "low"}
    policy = SAME | {"method": "dummy-ratio", "options": {"above": 2}}
    assert ask(*pair(1.0), correlator=make(policy, methods=methods)).outcome == "high"
    broken = {"dummy-ratio": lambda options, terms: lambda values: 1 / 0}
    assert ask(*pair(), correlator=make(policy, methods=broken)).reason == "method-failed"
    silent = {"dummy-ratio": lambda options, terms: lambda values: None}
    found = ask(*pair(), correlator=make(policy, methods=silent))
    assert (found.status, found.reason, found.support) == ("unknown", "undecided", ("a", "b"))


def test_together_says_only_that_samples_match_in_time():
    policy = SAME | {"method": "together", "options": {}}
    policy = with_terms(policy, metric="mode", unit="none")
    found = ask(sample("a"), sample("b", "mode", "auto", unit="none"), correlator=make(policy))
    assert (found.status, found.outcome) == ("matched", "together")


# Units

def test_units_are_converted_only_as_registered():
    assert ask(*pair(5200.0, unit="mW")).outcome == "agree"
    warm = SAME | {"terms": [{"name": "a", "metric": "t.in", "unit": "K"}, {"name": "b", "metric": "t.out", "unit": "K"}]}
    found = ask(sample("a", "t.in", 293.15, unit="K"), sample("b", "t.out", 20, unit="degC"), correlator=make(warm))
    assert found.outcome == "agree"


@pytest.mark.parametrize("unit, value, reason", [
    ("bar", 5.2, "another-dimension"), ("furlong", 5.2, "unknown-unit"), ("w", 5.2, "unknown-unit"),
    ("mW", True, "invalid-value"), ("mW", "high", "invalid-value")])
def test_other_units_give_no_answer(unit, value, reason):
    found = ask(*pair(value, unit=unit))
    assert (found.status, found.reason, found.ignored) == ("unknown", reason, (("b", reason),))


# Time

def test_samples_that_were_not_taken_together_give_no_answer():
    assert ask(*pair(at=NOW - 4)).reason == "misaligned"
    assert ask(*pair(at=NOW - 3)).status == "matched"    # exactly the window


def test_the_clock_error_can_leave_it_open_whether_they_were():
    unsure = make(with_terms(SAME, clock_error=0.5))
    assert ask(*pair(at=NOW - 2.5), correlator=unsure).status == "matched"
    assert ask(*pair(at=NOW - 2.6), correlator=unsure).reason == "time-uncertain"
    assert ask(*pair(at=NOW - 3.6), correlator=unsure).reason == "misaligned"


def test_asynchronous_samples_are_matched_at_the_newest_common_moment():
    fast = tuple(sample(f"a{n}", value=float(n), at=NOW - n) for n in range(10))
    found = ask(*fast, sample("b", "power.out", 5.0, NOW - 5))
    assert found.support == ("a3", "b") and (found.first, found.last) == (NOW - 5, NOW - 3)


def test_old_and_future_samples_do_not_count():
    assert ask(*pair(at=NOW - 31)).ignored == (("b", "too-old"),)
    assert ask(*pair(valid_until=NOW)).reason == "expired"
    late = ask(*pair(at=NOW + 1))
    assert (late.status, late.reason) == ("unknown", "future")


# Identity

def test_a_repeated_sample_counts_once():
    a, b = pair()
    assert ask(a, a, b, b) == ask(a, b)
    through_another_app = replace(a, observation_id="again", app="Two")
    assert ask(a, through_another_app, b).support == ("a", "b")


def test_one_identity_or_moment_with_two_values_is_a_conflict():
    a, b = pair()
    for other in (replace(a, value=6.0), replace(a, observation_id="z", value=6.0)):
        found = ask(a, other, b)
        assert (found.status, found.reason, found.outcome) == ("conflict", "contradicting-sample", None)
        assert set(found.conflicts) == {a.observation_id, other.observation_id} and not found.support


def test_a_sample_is_never_compared_with_itself():
    policy = SAME | {"terms": [SAME["terms"][0], SAME["terms"][0] | {"name": "b", "source": "one"}]}
    found = ask(sample("a"), correlator=make(policy))
    assert (found.status, found.reason) == ("unknown", "same-sample")


def test_a_derived_value_is_not_independent():
    a, b = pair()
    derived = replace(b, source_ids=("a",), transformation="mean")
    assert ask(a, derived).ignored == (("b", "derived"),)


# Sources that disagree

def test_contradicting_sources_are_reported_and_never_averaged():
    a, b = pair()
    other = sample("a2", source="two", value=9.0)
    found = ask(a, other, b)
    assert (found.status, found.reason, found.outcome, found.conflicts) == ("conflict", "sources-disagree", None, ("a", "a2"))
    first = SAME["terms"][0]
    tolerant = SAME | {"terms": [first | {"tolerance": 5}, SAME["terms"][1]]}
    assert ask(a, other, b, correlator=make(tolerant)).status == "matched"
    chosen = SAME | {"terms": [first | {"source": "one"}, SAME["terms"][1]]}
    assert ask(a, other, b, correlator=make(chosen)).support == ("a", "b")


def test_a_second_source_that_is_out_of_step_is_not_passed_over():
    assert ask(*pair(), sample("a2", source="two", at=NOW - 9)).reason == "misaligned"


# What is joined

def test_the_same_name_at_another_resource_is_something_else():
    a, b = pair()
    assert ask(a, replace(b, resource=node(4), node="4")).reason == "no-sample"
    assert ask(a, replace(b, resource="node:hall:3")).reason == "no-sample"
    assert ask(a, replace(b, resource="node:3")).reason == "no-sample"
    named = make(resources={"node:3": node(3)})
    assert ask(a, replace(b, resource="node:3"), correlator=named).status == "matched"


def test_linked_nodes_need_exactly_one_stated_link():
    readings = sample("a"), sample("f", value=5.1, n=4)
    found = ask(*readings, policy="linked", relations=(link(3, 4),))
    assert (found.status, found.outcome, found.support, found.links) == ("matched", "agree", ("a", "f"), (link(3, 4).ref,))
    assert ask(*readings, policy="linked").reason == "no-link"
    assert ask(*readings, policy="linked", relations=(link(3, 4, "feeds"),)).reason == "no-link"
    many = ask(*readings, policy="linked", relations=(link(3, 4), link(3, 5)))
    assert (many.reason, many.links) == ("ambiguous-link", (link(3, 4).ref, link(3, 5).ref))
    twice = ask(*readings, policy="linked", relations=(link(3, 4), link(4, 3, claim=OTHER)))
    assert twice.status == "matched" and len(twice.links) == 2
    split = ask(*readings, policy="linked", relations=(link(3, 4, directed=True), link(3, 4, claim=OTHER)))
    assert split.reason == "disputed-link"


def test_the_direction_of_a_link_can_be_required():
    readings = sample("a"), sample("f", value=5.1, n=4)
    for direction, relation, good in (("out", link(3, 4, directed=True), True), ("in", link(3, 4, directed=True), False),
                                      ("in", link(4, 3, directed=True), True), ("out", link(3, 4), False)):
        found = ask(*readings, policy="linked", relations=(relation,), correlator=make(with_terms(LINKED, direction=direction)))
        assert (found.status == "matched") == good, (direction, relation)


def test_the_answer_ends_with_the_statement_it_rests_on():
    short = replace(SAID, until=NOW + 5)
    found = ask(sample("a"), sample("f", n=4), policy="linked", relations=(link(3, 4, claim=short),))
    assert found.valid_until == NOW + 5


def test_a_subject_that_is_unknown_is_an_error():
    for subject in ("node:lab:99", "application:lab:One"):
        with pytest.raises(ValueError):
            ask(*pair(), subject=subject)
    with pytest.raises(ValueError):
        ask(*pair(), policy="other")


# Environments and quality

@pytest.mark.parametrize("changes, reason", [
    ({"environment_type": "twin"}, "another-environment"), ({"environment_type": "physical"}, "another-environment"),
    ({"environment_id": "hall"}, "another-environment"), ({"labels": (("side", "left"),)}, "other-labels")])
def test_samples_of_another_environment_are_never_mixed_in(changes, reason):
    found = ask(*pair(**changes))
    assert (found.status, found.reason, found.ignored) == ("unknown", reason, (("b", reason),))


def test_a_twin_never_stands_for_the_network():
    twin = tuple(replace(r, environment_type="twin") for r in pair())
    found = ask(*twin, controllers=(c.Controller("lab", "http://a", "twin", "bench", records()["controllers"][0].claim),))
    assert found.reason == "twin"


def test_a_required_quality_must_be_stated_and_reached():
    strict = make(with_terms(SAME, quality=0.8))
    assert ask(*pair(quality=0.8), correlator=strict).status == "matched"
    assert ask(*pair(quality=0.7), correlator=strict).reason == "low-quality"
    assert ask(*pair(), correlator=strict).reason == "unknown-quality"


# Setup and limits

@pytest.mark.parametrize("policy", [
    SAME | {"window": 0}, SAME | {"window": True}, SAME | {"max_age": 0}, SAME | {"method": "cause"}, SAME | {"name": "a b"},
    SAME | {"terms": SAME["terms"][:1]}, SAME | {"terms": SAME["terms"] * 5}, SAME | {"options": {}}, SAME | {"options": {"tolerance": -1}},
    SAME | {"terms": [SAME["terms"][0]] * 2}, SAME | {"terms": [SAME["terms"][0], SAME["terms"][0] | {"name": "b"}]},
    SAME | {"terms": [LINKED["terms"][1], SAME["terms"][0]]}, SAME | {"extra": 1}, with_terms(SAME, unit="bar"),
    with_terms(SAME, direction="out"), with_terms(LINKED, direction="up"), with_terms(SAME, clock_error=-1),
    with_terms(SAME, quality=2), with_terms(SAME, tolerance="x"), with_terms(SAME, code="x"), "same"])
def test_unclear_policies_are_refused(policy):
    with pytest.raises(ValueError):
        make(policy)


@pytest.mark.parametrize("units", [
    [UNITS[0], UNITS[0]], [{"name": "W"}], [{"name": "W", "dimension": "p", "factor": 0}],
    [{"name": "W", "dimension": "p", "offset": "1"}], [{"name": "W", "dimension": "p", "log": 1}], {}])
def test_unclear_units_are_refused(units):
    with pytest.raises(ValueError):
        make(units=units)


def test_one_question_is_bounded():
    with pytest.raises(ValueError):
        ask(*[sample(f"s{n}") for n in range(1025)])
    assert len(ask(*[sample(f"s{n}", unit="bar") for n in range(1000)]).ignored) == 32


def test_only_what_a_collector_accepts_as_evidence_is_passed_on():
    from agentic_orchestrator.observation.metrics import Metric, Resource, Source
    from agentic_orchestrator.observation.sources import FixtureSource
    now = [NOW]
    source = Source("one", "dummy", "synthetic", "bench", (Metric("power.in", "number", "W"), Metric("power.out", "number", "W")),
                    (Resource("3", node(3)),), True)
    fixture = FixtureSource(source, {"values": [{"metric": "power.in", "node": "3", "value": 5},
                                                {"metric": "power.out", "node": "3", "value": 5}]}, lambda: now[0])
    collector = Collector("synthetic", "bench", (fixture,), lambda: now[0])
    assert k.evidence(collector) == ()
    asyncio.run(collector.refresh())
    found = k.evidence(collector)
    assert len(found) == 2 and ask(*found).outcome == "agree"
    collector.revoke("one", node(3))
    assert k.evidence(collector) == ()


def test_evidence_that_is_read_again_stays_evidence():
    from agentic_orchestrator.observation.metrics import Metric, Resource, Source
    now, first = [NOW - 1], sample("a", at=NOW - 1, valid_until=NOW + 4)

    class Repeats:
        source = Source("one", "dummy", "synthetic", "bench", (Metric("power.in", "number", "W"),), (Resource("3", node(3)),), True)

        async def read(self, selection):
            return (replace(first, received_at=now[0]),)

        async def discover(self): ...
        async def health(self): ...
        async def close(self): ...

    collector = Collector("synthetic", "bench", (Repeats(),), lambda: now[0])
    for now[0] in (NOW - 1, NOW):
        asyncio.run(collector.refresh())
        assert k.evidence(collector) == (first,)    # as it was accepted, not as it was read last
    now[0] = NOW + 4
    assert k.evidence(collector) == ()
