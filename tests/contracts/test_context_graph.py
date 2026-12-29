"""The context as a graph: stated edges only, bounded questions, and unknown instead of a guess."""

from dataclasses import FrozenInstanceError, replace

import pytest

from agentic_orchestrator.context import contracts as c
from agentic_orchestrator.context import graph as g

NOW = 1000.0
SEEN = c.Claim("lab", "observed", NOW, NOW + 60)
SAID = c.Claim("site-1.0.0", "declared", 0, 9000, 0.9)
OTHER = c.Claim("plant-1.0.0", "declared", 0, 9000)


def node(n, controller="lab"):
    return c.ref("node", controller, str(n))


def link(a, b, kind="link", claim=SAID, directed=False):
    return c.Relation(kind, *(x if isinstance(x, str) else node(x) for x in (a, b)), claim, directed)


def domains(claim=SAID, **words):
    return tuple(c.Meaning(node(n[1:]), "domain", word, claim) for n, word in words.items())


def records(nodes=range(1, 7), **changes):
    """Two DUMMY apps share node 3. Nothing says how nodes are connected."""
    return {
        "controllers": (c.Controller("lab", "http://a", "synthetic", "bench", SEEN),),
        "nodes": tuple(c.Node("lab", str(n), SEEN) for n in nodes),
        "applications": (c.Application("lab", "One", SEEN), c.Application("lab", "Two", SEEN)),
        "memberships": (c.Membership("lab", "One", "3", True, True, SEEN), c.Membership("lab", "Two", "3", True, False, SEEN),
                        c.Membership("lab", "Two", "4", True, False, SEEN)),
        "measurements": (c.Measurement("lab", "One", "3", "level", SEEN), c.Measurement("lab", "Two", "3", "level", SEEN),
                         c.Measurement("lab", "Two", "4", "rate", SEEN)),
        "operations": (c.Operation("lab", "One", "One_hold", "operation", ("3",), "{}", SEEN),
                       c.Operation("lab", "One", "One_tune", "operation", (), "{}", SEEN)),
    } | changes


def snap(generation=1, until=NOW + 60, **changes):
    return c.snapshot(generation, NOW, until, **records(**changes))


def graph(now=NOW, **changes):
    return g.graph(snap(**changes), now)


def refs(answer):
    assert answer.complete
    return [row.ref for row in answer.items]


# Apps, nodes, measurements and operations

def test_what_an_app_reads_controls_and_exposes_is_found_from_both_sides():
    found = graph()
    assert refs(found.applications(node(3))) == ["application:lab:One", "application:lab:Two"]
    assert refs(found.applications(node(3), "controls")) == ["application:lab:One"]
    assert refs(found.measurements(node(3))) == ["measurement:lab:One:3:level", "measurement:lab:Two:3:level"]
    assert refs(found.operations(node(3))) == ["operation:lab:One:One_hold"]
    assert refs(found.nodes("application:lab:Two")) == [node(3), node(4)]
    assert refs(found.nodes("operation:lab:One:One_hold")) == [node(3)] == refs(found.nodes("measurement:lab:Two:3:level"))


def test_an_operation_that_names_no_node_is_linked_to_none():
    found = graph()
    assert refs(found.nodes("operation:lab:One:One_tune")) == []
    assert [e.target for e in found.edges("application:lab:One", "exposes").items] == [
        "operation:lab:One:One_hold", "operation:lab:One:One_tune"]


def test_every_edge_says_who_states_it_and_for_how_long():
    found = graph(relations=(link(1, 2),))
    reads, = found.edges("application:lab:One", "reads").items
    assert (reads.source, reads.target, reads.directed, reads.claim) == ("application:lab:One", node(3), True, SEEN)
    stated, = found.edges(node(1), "link").items
    assert stated.claim is SAID and stated.claim.confidence == 0.9 and stated.ref == link(1, 2).ref


def test_unknown_things_and_kinds_are_an_error_not_an_empty_answer():
    found = graph()
    for ask in (lambda: found.edges("node:lab:99"), lambda: found.applications("node:lab:99"),
                lambda: found.applications("application:lab:One"), lambda: found.nodes(node(3)),
                lambda: found.path(node(1), node(99), "link"), lambda: found.edges(node(3), limit=0),
                lambda: found.applications(node(3), "link")):
        with pytest.raises(ValueError):
            ask()


# Topology

def test_sharing_an_app_a_controller_or_a_domain_connects_nothing():
    found = graph(meanings=domains(n3="water", n4="water"))
    assert found.path(node(3), node(4), "link") == g.Path("unknown")
    assert not found.links(node(3)).items


def test_a_path_follows_only_the_named_kinds_and_directions():
    found = graph(relations=(link(1, 2), link(2, 3, directed=True), link(3, 4, "feeds")))
    way = found.path(node(1), node(3), "link")
    assert way.status == "stated" and [e.ref for e in way.edges] == [link(1, 2).ref, link(2, 3).ref]
    assert found.path(node(3), node(1), "link").status == "unknown"
    assert found.path(node(1), node(4), "link").status == "unknown"
    assert found.path(node(1), node(4), "link", "feeds").status == "stated"
    assert found.path(node(2), node(2), "link") == g.Path("stated")
    with pytest.raises(ValueError):    # mixing kinds is the caller's decision
        found.path(node(1), node(4))
    with pytest.raises(ValueError):    # reading a node is no connection
        found.path(node(3), node(4), "reads")


def test_a_missing_link_leaves_the_rest_unknown():
    found = graph(relations=(link(1, 2), link(5, 6)))
    assert found.path(node(1), node(6), "link").status == "unknown"
    assert [e.target for e in found.links(node(5)).items] == [node(6)]


def test_cycles_end_and_the_shortest_path_is_always_the_same():
    ring = tuple(link(a, b) for a, b in ((1, 2), (2, 3), (3, 4), (4, 5), (5, 6), (6, 1), (2, 5)))
    found = [graph(relations=ring), graph(relations=ring[::-1])]
    ways = [f.path(node(1), node(4), "link") for f in found]
    assert ways[0] == ways[1] and len(ways[0].edges) == 3
    assert found[0].path(node(1), node(3), "link").status == "stated"


def test_limits_are_reported_and_are_not_taken_for_an_absence():
    chain = tuple(link(n, n + 1) for n in range(1, 40))
    found = graph(nodes=range(1, 41), relations=chain)
    assert found.path(node(1), node(9), "link").status == "stated"
    assert found.path(node(1), node(40), "link").status == "cut-off"
    assert len(found.path(node(1), node(17), "link", depth=16).edges) == 16
    with pytest.raises(ValueError):
        found.path(node(1), node(3), "link", depth=17)
    star = graph(nodes=range(1, 41), relations=tuple(link(1, n) for n in range(2, 41)))
    some = star.links(node(1), limit=5)
    assert len(some.items) == 5 and not some.complete and star.links(node(1)).complete


# Claims that do not hold

def test_a_stale_relation_is_left_out_with_its_reason():
    old = link(1, 2, claim=c.Claim("old-1.0.0", "declared", 0, NOW - 1))
    gone = link(2, 3, claim=replace(SAID, availability="withdrawn"))
    found = graph(relations=(old, gone))
    assert not found.links(node(1)).items and not found.links(node(3)).items
    assert found.left_out == {old.ref: "not-current", gone.ref: "not-current"}
    soon = link(1, 2, claim=c.Claim("soon-1.0.0", "declared", 0, NOW + 5))
    assert graph(relations=(soon,)).links(node(1)).items
    assert g.graph(snap(relations=(soon,)), NOW + 6).left_out == {soon.ref: "not-current"}


def test_an_edge_to_something_out_of_reach_is_left_out():
    away = replace(SEEN, availability="unavailable")
    nodes = tuple(c.Node("lab", str(n), away if n == 4 else SEEN) for n in range(1, 7))
    snapshot = c.snapshot(1, NOW, NOW + 60, **(records(relations=(link(3, 4),)) | {"nodes": nodes}))
    found = g.graph(snapshot, NOW)
    assert found.left_out[link(3, 4).ref] == "end-not-current" and refs(found.nodes("application:lab:Two")) == [node(3)]
    with pytest.raises(ValueError, match="current"):
        found.edges(node(4))


def test_an_expired_context_gives_no_graph():
    for now in (NOW - 1, NOW + 60):
        with pytest.raises(ValueError, match="current"):
            g.graph(snap(), now)


@pytest.mark.parametrize("one, two", [
    (link(1, 2, directed=True), link(2, 1, claim=OTHER, directed=True)),
    (link(1, 2, directed=True), link(1, 2, claim=OTHER)),
])
def test_sources_that_contradict_each_other_give_no_edge(one, two):
    found = graph(relations=(one, two, link(2, 3)))
    assert found.path(node(1), node(2), "link").status == "disputed"
    assert found.left_out == {one.ref: "disputed", two.ref: "disputed"}
    assert found.path(node(1), node(3), "link").status == "disputed"
    assert found.path(node(2), node(3), "link").status == "stated"


def test_agreement_and_both_directions_from_one_source_are_no_conflict():
    both = graph(relations=(link(1, 2), link(2, 1, claim=OTHER)))
    assert len(both.links(node(1)).items) == 2 and not both.left_out
    ways = graph(relations=(link(1, 2, directed=True), link(2, 1, directed=True)))
    assert not ways.left_out and ways.path(node(2), node(1), "link").status == "stated"
    kinds = graph(relations=(link(1, 2, directed=True), link(2, 1, "feeds", OTHER, True)))
    assert not kinds.left_out


# Domains and controllers

def test_an_edge_between_domains_needs_a_reviewed_statement():
    guess = c.Claim("rule-1", "inferred", NOW, NOW + 60)
    words = domains(n1="water", n2="water", n3="power")
    found = graph(meanings=words, relations=(
        link(1, 2, claim=guess), link(2, 3, claim=guess), link(3, 4, claim=guess), link(1, 3)))
    assert [e.ref for e in found.crossings()] == [link(1, 3).ref]
    assert found.links(node(2)).items[0].claim is guess
    assert found.left_out == {link(2, 3, claim=guess).ref: "not-declared", link(3, 4, claim=guess).ref: "not-declared"}
    assert found.domain(node(1)) == "water" and found.domain(node(4)) is None


def test_domains_that_sources_disagree_on_are_unknown():
    found = graph(meanings=domains(n1="water") + domains(OTHER, n1="power", n2="power"), relations=(link(1, 2),))
    assert found.domain(node(1)) is None and found.links(node(1)).items and not found.crossings()


def test_equal_ids_at_two_controllers_stay_apart():
    two = {"controllers": (*records()["controllers"], c.Controller("hall", "http://b", "synthetic", "bench", SEEN)),
           "nodes": (*records()["nodes"], c.Node("hall", "3", SEEN), c.Node("hall", "4", SEEN)),
           "applications": (*records()["applications"], c.Application("hall", "One", SEEN)),
           "memberships": (*records()["memberships"], c.Membership("hall", "One", "3", True, False, SEEN))}
    apart = c.snapshot(1, NOW, NOW + 60, **records() | two | {"relations": (link(node(3, "hall"), node(4, "hall")),)})
    found = g.graph(apart, NOW)
    assert refs(found.applications(node(3, "hall"))) == ["application:hall:One"]
    assert len(refs(found.applications(node(3)))) == 2 and not found.links(node(3)).items
    assert found.path(node(3), node(3, "hall"), "link").status == "unknown"
    guess = c.Claim("rule-1", "inferred", NOW, NOW + 60)
    for claim, count in ((guess, 0), (SAID, 1)):
        joined = c.snapshot(1, NOW, NOW + 60, **records() | two | {
            "relations": (link(node(3), node(3, "hall"), claim=claim),),
            "meanings": tuple(c.Meaning(r, "domain", "water", SAID) for r in (node(3), node(3, "hall")))})
        assert len(g.graph(joined, NOW).links(node(3)).items) == count


def test_environments_are_never_joined():
    two = {"controllers": (*records()["controllers"], c.Controller("real", "http://b", "simulated", "hall", SEEN)),
           "nodes": (*records()["nodes"], c.Node("real", "3", SEEN))}
    edge = link(node(3), node(3, "real"))
    found = g.graph(c.snapshot(1, NOW, NOW + 60, **records() | two | {"relations": (edge,)}), NOW)
    assert found.left_out == {edge.ref: "another-environment"}


def test_only_nodes_are_joined_by_a_link():
    edge = c.Relation("link", node(1), "application:lab:One", SAID)
    assert graph(relations=(edge,)).left_out == {edge.ref: "not-between-nodes"}


# Replacement

def test_a_graph_cannot_change():
    found = graph(relations=(link(1, 2),))
    with pytest.raises((FrozenInstanceError, AttributeError, TypeError)):
        found.left_out["x"] = "y"
    with pytest.raises((FrozenInstanceError, AttributeError, TypeError)):
        found.now = 5
    with pytest.raises((FrozenInstanceError, AttributeError, TypeError)):
        found.links(node(1)).items[0].kind = "feeds"


def test_the_store_replaces_a_graph_as_a_whole_and_never_goes_back():
    store = g.MemoryGraphStore()
    assert isinstance(store, g.GraphStore) and store.graph(NOW) is None
    store.replace(snap(relations=(link(1, 2),)))
    before = store.graph(NOW)
    store.replace(snap(2, relations=(link(2, 3),)))
    after = store.graph(NOW)
    assert (before.generation, after.generation) == (1, 2)
    assert before.links(node(1)).items and not after.links(node(1)).items
    assert store.graph(NOW + 60) is None    # expired
    for old in (1, 2):
        with pytest.raises(ValueError, match="newer"):
            store.replace(snap(old))
    assert store.graph(NOW).generation == 2
    store.clear()
    assert store.graph(NOW) is None
    store.replace(snap(1))
    assert store.graph(NOW).generation == 1
