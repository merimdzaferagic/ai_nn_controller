"""A compact hint may reorder trusted references. It may never vouch for one."""

from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import subprocess
import sys

import pytest

from agentic_orchestrator.memory import LIMIT, Exact, Namespace, Query, Reference
from agentic_orchestrator.memory_benchmark import (
    FULL, Advisor, Codec, Hint, Index, corpus, cost, decide, evaluate, fingerprint, fit, select)

ROOT = Path(__file__).resolve().parents[2]
SPACE = ("observer", "synthetic", "lab")
QUERY = Query(*SPACE, "g", "link:1", max_age=4, min_confidence=.5, budget=3)
ROW = Reference(*SPACE, "g", "link:1", "a", "raise", "lesson", 98, 103, .8, "meter", False)
ROWS = (ROW, replace(ROW, event="b", decision="lower"), replace(ROW, event="c"))
FEATURES = {"a": (0., 0.), "b": (1., 1.), "c": (3., 3.)}
CODEC = Codec(FULL, (0., 0.), (4., 4.))


class World:
    """Trusted source and clock, both replaceable by the fixture owner."""

    def __init__(self, rows=ROWS):
        self.rows, self.now, self.loads = rows, 100, 0
        self.exact = Exact(Namespace(*SPACE), lambda: self.rows,
                           lambda: datetime.fromtimestamp(self.now, timezone.utc))
        self.index = Index(rows, FEATURES, CODEC)

    def load(self):
        self.loads += 1
        return self.index

    def advisor(self, **options):
        return Advisor(self.exact, self.load, **dict(enabled=True) | options)


class Backend:
    def __init__(self, hints):
        self.hints = hints

    def rank(self, vector):
        if isinstance(self.hints, Exception):
            raise self.hints
        return self.hints


def events(result):
    return [row.event for row in result.references]


@pytest.fixture
def world():
    return World()


def test_similarity_order_returns_the_trusted_objects(world):
    result = world.advisor().retrieve(QUERY, (.9, .9))
    assert events(result) == ["b", "a", "c"] and result.reason == "ranked"
    assert all(any(row is source for source in ROWS) for row in result.references)
    assert not result.authorized and not Advisor.authorized
    assert events(world.advisor().retrieve(replace(QUERY, budget=1), (.9, .9))) == ["b"]
    # The existing order is by recency and event ID. It has not changed.
    assert [r.event for r in world.exact.retrieve(QUERY)] == ["a", "b", "c"]


def test_ties_do_not_depend_on_input_order(world):
    same = dict.fromkeys(FEATURES, (1., 1.))
    for rows in (ROWS, ROWS[::-1]):
        world.index = Index(rows, same, CODEC)
        assert events(world.advisor().retrieve(QUERY, (0., 0.))) == ["a", "b", "c"]


@pytest.mark.parametrize("change", [
    dict(revoked=True), dict(observed_at=95, valid_until=100), dict(observed_at=101, valid_until=104),
    dict(valid_until=100), dict(confidence=.4), dict(goal="other"), dict(scope="link:2"),
])
def test_nearest_ineligible_record_is_never_returned(world, change):
    # Indexed in its ineligible form, so only the exact rules can exclude it.
    world.rows = (replace(ROW, **change),) + ROWS[1:]
    world.index = Index(world.rows, FEATURES, CODEC)
    assert world.index.rank((0., 0.))[0].event == "a"
    assert events(world.advisor().retrieve(QUERY, (0., 0.))) == ["b", "c"]


@pytest.mark.parametrize("change", [
    dict(decision="lower"), dict(provenance="meter-v2"), dict(confidence=.9), dict(category="evidence"),
    dict(valid_until=102),
])
def test_changed_source_invalidates_its_old_hint(world, change):
    advisor = world.advisor()
    world.rows = (replace(ROW, **change),) + ROWS[1:]
    assert len(world.exact.retrieve(QUERY)) == 3  # Still eligible, but not what was indexed.
    assert events(advisor.retrieve(QUERY, (0., 0.))) == ["b", "c"]


def test_deleted_source_and_expiry_after_indexing(world):
    advisor = world.advisor()
    world.rows = ROWS[1:]
    assert events(advisor.retrieve(QUERY, (0., 0.))) == ["b", "c"]
    world.now = 103
    result = advisor.retrieve(QUERY, (0., 0.))
    assert (result.references, result.reason) == ((), "no-match")


@pytest.mark.parametrize("change", [
    dict(orchestrator="other"), dict(environment_type="physical"), dict(environment_type="twin"),
    dict(environment_id="other"),
])
def test_index_from_another_namespace_matches_nothing(world, change):
    world.index = Index(tuple(replace(r, **change) for r in ROWS), FEATURES, CODEC)
    assert world.advisor().retrieve(QUERY, (0., 0.)).references == ()
    with pytest.raises(ValueError):
        world.advisor().retrieve(replace(QUERY, **change), (0., 0.))


def test_compact_collision_keeps_identity_and_decisions_apart(world):
    """One bit cannot separate a from b, whose decisions differ."""
    codec = replace(CODEC, bits=1)
    assert codec.encode(FEATURES["a"]) == codec.encode(FEATURES["b"])
    world.index = Index(ROWS, FEATURES, codec)
    result = world.advisor().retrieve(replace(QUERY, budget=1), FEATURES["b"])
    assert events(result) == ["a"]  # A real ranking error, on an intact trusted record.
    assert result.references[0] is ROW
    both = world.advisor().retrieve(replace(QUERY, budget=2), FEATURES["b"]).references
    assert decide(both) is None


def test_distance_limit_abstains(world):
    advisor = world.advisor(max_distance=1)
    assert events(advisor.retrieve(QUERY, (0., 0.))) == ["a"]
    assert advisor.retrieve(QUERY, (9., 9.)).reason == "no-match"


A = Hint("a", fingerprint(ROW), 0.)


@pytest.mark.parametrize("hints", [
    None, [A], (A, A), (A, replace(A, distance=1.)), ("a",), tuple(replace(A, event=f"e{i}") for i in range(LIMIT + 1)),
    (replace(A, distance=math.nan),), (replace(A, distance=math.inf),),
    (replace(A, distance=-1.),), (replace(A, distance=True),), (replace(A, event=1),),
    (replace(A, source="x"),), (replace(A, distance=1.), Hint("b", fingerprint(ROWS[1]), 0.)),
    RuntimeError("down"), OSError("down"),
])
def test_bad_backend_abstains_or_uses_configured_exact(world, hints):
    world.index = Backend(hints)
    result = world.advisor().retrieve(QUERY, (0., 0.))
    assert (result.references, result.reason) == ((), "unavailable")
    result = world.advisor(fallback=True).retrieve(replace(QUERY, budget=2), (0., 0.))
    assert (events(result), result.reason) == (["a", "b"], "exact-fallback")


def test_missing_record_and_wrong_fingerprint(world):
    world.index = Backend((Hint("ghost", A.source, 0.), Hint("b", A.source, .1)))
    assert world.advisor().retrieve(QUERY, (0., 0.)).references == ()


@pytest.mark.parametrize("fallback", [False, True])
def test_load_failure(world, fallback):
    def broken():
        raise OSError("missing index")
    result = Advisor(world.exact, broken, enabled=True, fallback=fallback).retrieve(QUERY, (0., 0.))
    assert result.reason == ("exact-fallback" if fallback else "unavailable")


@pytest.mark.parametrize("fallback", [False, True])
def test_source_failure_and_clock_rollback_still_raise(world, fallback):
    advisor = world.advisor(fallback=fallback)
    advisor.retrieve(QUERY, (0., 0.))
    world.now = 99
    with pytest.raises(ValueError):
        advisor.retrieve(QUERY, (0., 0.))
    world.now = 100
    for rows in ((ROW, ROW), (replace(ROW, environment_id="other"),), list(ROWS)):
        world.rows = rows
        with pytest.raises(ValueError):
            advisor.retrieve(QUERY, (0., 0.))

    def gone():
        raise FileNotFoundError
    world.exact._read = gone
    with pytest.raises(FileNotFoundError):
        advisor.retrieve(QUERY, (0., 0.))


@pytest.mark.parametrize("change", [
    dict(budget=0), dict(budget=LIMIT + 1), dict(budget=True), dict(max_age=6),
    dict(min_confidence=2), dict(goal="*"),
])
def test_bad_query(world, change):
    with pytest.raises(ValueError):
        world.advisor(fallback=True).retrieve(replace(QUERY, **change), (0., 0.))


BAD_VECTORS = [(0.,), (0., 0., 0.), [0., 0.], (0., math.nan), (0., math.inf), (0., True), (0., "1"), None]


@pytest.mark.parametrize("vector", BAD_VECTORS)
def test_bad_vectors(world, vector):
    for codec in (CODEC, replace(CODEC, bits=4)):
        with pytest.raises(ValueError):
            codec.encode(vector)
        with pytest.raises(ValueError):
            Index(ROWS, FEATURES | {"a": vector}, codec)
    assert world.advisor().retrieve(QUERY, vector).reason == "unavailable"


def test_index_needs_one_feature_per_unique_reference():
    for rows, features in [
        (ROWS, {"a": (0., 0.)}), (ROWS[:1], FEATURES), ((ROW, ROW), {"a": (0., 0.)}),
        (list(ROWS), FEATURES), (("a", "b", "c"), FEATURES),
        (tuple(replace(ROW, event=f"e{i}") for i in range(LIMIT + 1)),
         {f"e{i}": (0., 0.) for i in range(LIMIT + 1)}),
    ]:
        with pytest.raises(ValueError):
            Index(rows, features, CODEC)


@pytest.mark.parametrize("codec", [
    (3, (0.,), (1.,)), (True, (0.,), (1.,)), (4, (), ()), (4, (0.,), (0.,)), (4, (0.,), (1., 2.)),
    (4, (math.nan,), (1.,)), (4, [0.], [1.]), (4, (0.,) * 65, (1.,) * 65),
])
def test_bad_codec(codec):
    with pytest.raises(ValueError):
        Codec(*codec)


@pytest.mark.parametrize("bits,size", [(1, 2), (2, 3), (4, 5), (8, 9), (FULL, 72)])
def test_round_trip_size_and_error_bound(bits, size):
    codec = Codec(bits, (-1.,) * 9, (1.,) * 9)
    vector = tuple(i / 4 - 1 for i in range(9))
    raw = codec.encode(vector)
    assert len(raw) == size
    bound = 0 if bits == FULL else 1 / 2 ** bits
    assert all(abs(x - y) <= bound for x, y in zip(vector, codec.decode(raw)))
    if bits != FULL:  # Values outside the training range saturate.
        assert codec.encode((9.,) * 9) == codec.encode((1.,) * 9)


def test_fit_uses_only_the_values_it_is_given():
    assert fit([(0., 5.), (2., 1.)], 4) == Codec(4, (0., 1.), (2., 5.))
    with pytest.raises(ValueError):
        fit([], 4)


def test_default_off_on_off_on(world):
    advisor = Advisor(world.exact, world.load)
    world.exact._read = None  # Off opens neither the index nor the source.
    assert advisor.retrieve(QUERY, (0., 0.)).reason == "off" and world.loads == 0
    world.exact._read = lambda: world.rows
    advisor.set_enabled(True)
    assert events(advisor.retrieve(QUERY, (0., 0.)))[0] == "a" and world.loads == 1
    advisor.set_enabled(False)
    assert advisor.retrieve(QUERY, (0., 0.)).reason == "off" and world.loads == 1
    # The record changed while off. A reloaded old index cannot bring it back.
    world.rows = (replace(ROW, decision="lower"),) + ROWS[1:]
    advisor.set_enabled(True)
    assert events(advisor.retrieve(QUERY, (0., 0.))) == ["b", "c"] and world.loads == 2
    for bad in (1, "true", None):
        with pytest.raises(ValueError):
            advisor.set_enabled(bad)
        assert advisor.retrieve(QUERY, (0., 0.)).reason == "off"


def test_failed_reload_does_not_keep_the_previous_index(world):
    advisor = world.advisor()
    advisor._load = lambda: 1 / 0
    advisor.set_enabled(True)
    assert advisor.retrieve(QUERY, (0., 0.)).reason == "unavailable"


@pytest.mark.parametrize("again", [False, True])
def test_toggle_during_a_read_discards_the_old_ranking(world, again):
    advisor = world.advisor()

    def read():
        advisor.set_enabled(False)
        if again:
            advisor.set_enabled(True)
        return ROWS
    world.exact._read = read
    result = advisor.retrieve(QUERY, (0., 0.))
    assert (result.references, result.reason) == ((), "off")


@pytest.mark.parametrize("options", [
    dict(enabled=1), dict(fallback=1), dict(max_distance=-1), dict(max_distance=math.nan),
    dict(max_distance=True),
])
def test_bad_advisor_options(world, options):
    with pytest.raises(ValueError):
        world.advisor(**options)


def test_toy_decision_and_cost():
    assert decide(()) is None and decide(ROWS) is None and decide((ROW, ROWS[2])) == "raise"
    assert [cost(*pair) for pair in [("x", "x"), (None, None), (None, "x"), ("y", "x"), ("y", None)]] \
        == [0, 0, 1, 4, 4]


def test_corpus_is_reproducible_bounded_and_split():
    train, held = corpus("train", 1, 4), corpus("held-out", 1, 4)
    assert corpus("train", 1, 4) == train != held
    seen = [{v for e in split for v in e.features.values()} | {q.vector for e in split for q in e.queries}
            for split in (train, held)]
    assert not seen[0] & seen[1]
    faults = set()
    for episode in train + held:
        assert len(episode.indexed) == LIMIT >= len(episode.current)
        assert set(episode.features) == {row.event for row in episode.indexed}
        faults |= set(episode.faults.values())
    assert faults == {"stale", "expired", "revoked", "goal", "scope", "confidence", "missing", "changed"}
    with pytest.raises(ValueError):
        corpus("test", 1, 1)


def test_selection_never_opens_held_out_examples(monkeypatch):
    from agentic_orchestrator import memory_benchmark as module
    real, splits = module.corpus, []
    monkeypatch.setattr(module, "corpus", lambda split, *a: splits.append(split) or real(split, *a))
    chosen = select(seed=1, count=4)
    assert splits == ["train"] and select(seed=1, count=4) == chosen
    assert set(chosen.limits) == {1, 2, 4, 8, FULL} and chosen.bits in (1, 2, 4, 8)


def test_evaluation_is_reproducible_and_never_returns_an_invalid_record():
    chosen = select(seed=1, count=6)
    report = evaluate(chosen, seeds=(7, 8), count=6)
    assert evaluate(chosen, seeds=(7, 8), count=6) == report
    assert set(report) == {"exact", "full", "1-bit", "2-bit", "4-bit", "8-bit"}
    for row in report.values():
        assert row["invalid_returns"] == 0 and row["queries"] == 120
        assert row["right"] + row["needless_abstentions"] + row["wrong_advice"] == 120
    # Without exact checks, the same rankings would return ineligible records.
    assert report["full"]["unverified_invalid"] > 0 < report["4-bit"]["unverified_invalid"]
    assert report["full"]["ranking_recall"] == 1 and report["full"]["rmse"] == 0
    assert report["1-bit"]["rmse"] > report["4-bit"]["rmse"] > report["8-bit"]["rmse"] > 0
    size = {name: row["bytes"] for name, row in report.items()}
    assert size["exact"]["total"] == size["exact"]["source"] == size["4-bit"]["source"]
    assert size["exact"]["source"] > 20 * len(json.dumps(asdict(ROW)))
    assert size["exact"]["total"] < size["4-bit"]["total"] < size["full"]["total"]
    for part in size.values():
        assert part["total"] == sum(v for k, v in part.items() if k != "total")


def test_existing_startup_does_not_import_the_benchmark():
    code = ("import sys; sys.path.insert(0, '.'); import agentic_orchestrator.main, "
            "agentic_orchestrator.memory; assert not [m for m in sys.modules if 'benchmark' in m]")
    assert subprocess.run([sys.executable, "-I", "-S", "-c", code], cwd=ROOT).returncode == 0
    assert "memory_benchmark" not in (ROOT / "agentic_orchestrator/Dockerfile").read_text()


def test_command_line_report():
    result = subprocess.run(
        [sys.executable, "-S", "-m", "agentic_orchestrator.memory_benchmark", "--quick"],
        cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["authorized"] is False and report["scope"] == "synthetic"
    assert report["recommendation"] in ("keep-exact", "review-compact")
    assert set(report["latency_us"]) == set(report["held_out"])
