"""Matched synthetic evaluation. Hand-computed fixtures check the harness itself."""

import asyncio
from dataclasses import fields, replace
from pathlib import Path
import random

import pytest

from agentic_orchestrator import research_evaluation as lab
from agentic_orchestrator import research_faults as faults


def run(coroutine):
    return asyncio.run(coroutine)


def event(**changes):
    first = lab.Reading(lab.SENSOR, lab.RESOURCE, 100, 100, 2.0)
    return replace(lab.Event(at=100, deadline=110, demand=2, first=first,
                             extra=lab.Extra(2, 2.0), interrupted=False, check=1.0,
                             request_lost=False, receipt_lost=False, observer_up=True), **changes)


def reading(value, observed=100, arrives=100, **changes):
    return replace(lab.Reading(lab.SENSOR, lab.RESOURCE, observed, arrives, value), **changes)


def choices(name, *events, budget=lab.BUDGET, ticks=0):
    variant = replace(lab.VARIANTS[name], ticks=ticks)
    return run(lab.decide(variant, lab.Trace("t", "clean", events), budget))


# Matching

def test_trace_depends_only_on_its_own_identity():
    a, oracle = lab.make("faulty", "cal-3")
    random.seed(1)
    random.random()
    for other in ("held-1", "cal-4"):
        lab.make("clean", other)
    b, again = lab.make("faulty", "cal-3")
    assert a == b and a.digest == b.digest
    assert oracle.open() == again.open()
    assert a.digest != lab.make("faulty", "cal-4")[0].digest
    assert a.digest != lab.make("noisy", "cal-3")[0].digest


def test_draws_are_separate_and_pinned():
    trace = lab.make("faulty", "cal-3")[0]
    assert trace.digest == (
        "f462f0b144fb283f8b88a709b99e2b0653f29be3b5ea0a1940b5686826329ee5")
    assert len({e.check for e in trace.events}) == len(trace.events)
    clean, tight = (lab.make(name, "cal-3")[0] for name in ("clean", "tight"))
    assert [e.check for e in clean.events] != [e.check for e in tight.events]


@pytest.mark.parametrize("change", [
    {"at": 101}, {"deadline": 111}, {"demand": 3}, {"first": None}, {"extra": None},
    {"extra": lab.Extra(3, 2.0)}, {"interrupted": True}, {"check": 0.9},
    {"request_lost": True}, {"receipt_lost": True}, {"observer_up": False},
])
def test_digest_covers_every_exogenous_field(change):
    base = lab.Trace("t", "clean", (event(),))
    assert replace(base, events=(event(**change),)).digest != base.digest


def test_internal_draws_and_early_abstention_cannot_move_arrivals():
    seen = {}

    class Noisy:
        def __init__(self, name, stop):
            self.name, self.stop = name, stop

        async def advise(self, view):
            random.random()  # an extra internal draw
            seen.setdefault(self.name, []).append((view.at, view.deadline, view.demand))
            return lab.Answer("abstain" if self.stop else "more" if view.can_ask else "hold",
                              view.now)

    arms = {n: lab.Variant(n, lambda s, n=n: Noisy(n, n == "quits")) for n in ("asks", "quits")}
    rows = run(lab.compare("faulty", ("cal-0", "cal-1"), arms))
    assert {r.trace for r in rows if r.arm == "asks"} == {r.trace for r in rows if r.arm == "quits"}
    assert list(dict.fromkeys(seen["asks"])) == list(dict.fromkeys(seen["quits"]))
    asks, quits = ([r.score for r in rows if r.arm == n] for n in ("asks", "quits"))
    assert sum(s.extras for s in asks) > 0 == sum(s.extras for s in quits)
    assert [s.offered for s in asks] == [s.offered for s in quits]


def test_shared_generator_is_refused():
    shared = random.Random(7)

    def source(scenario, episode):
        trace, oracle = lab.make(scenario, episode)
        moved = replace(trace.events[0], demand=1 + int(shared.random() * 1e6))
        return replace(trace, events=(moved, *trace.events[1:])), oracle

    with pytest.raises(lab.Mismatch, match="trace"):
        run(lab.compare("clean", ("cal-0",), lab.pick("hold", "threshold"), source=source))


def test_budget_mismatch_is_refused():
    arms = lab.pick("hold", "band")
    arms["band"] = replace(arms["band"], budget=replace(lab.BUDGET, extras=5))
    with pytest.raises(lab.Mismatch, match="budget"):
        run(lab.compare("clean", ("cal-0",), arms))


def test_split_overlap_is_refused():
    lab.MANIFEST.validate()
    shared = replace(lab.MANIFEST, held_out=lab.MANIFEST.held_out + lab.MANIFEST.calibration[:1])
    twice = replace(lab.MANIFEST, held_out=lab.MANIFEST.held_out[:1] * 2)
    for bad in (shared, twice):
        with pytest.raises(lab.Mismatch, match="split"):
            bad.validate()


def test_frozen_manifest_and_parameters(monkeypatch):
    assert lab.MANIFEST.digest == lab.MANIFEST_SHA
    assert replace(lab.MANIFEST, rule=lab.Rule(9, 9)).digest != lab.MANIFEST_SHA
    changed = replace(lab.MANIFEST, rule=lab.Rule(0.1, 0.4))
    with monkeypatch.context() as patch, pytest.raises(lab.Mismatch, match="frozen"):
        patch.setattr(lab, "MANIFEST", changed)
        lab.evaluate(episodes=1, resamples=1)
    assert len(lab.MANIFEST.held_out) == 200 and len(lab.MANIFEST.calibration) == 100


def test_tuning_and_smoke_runs_never_open_a_held_out_episode(monkeypatch):
    real, used = lab.make, set()

    def spy(scenario, episode):
        used.add(episode)
        return real(scenario, episode)

    monkeypatch.setattr(lab, "make", spy)
    small = replace(lab.MANIFEST, calibration=lab.MANIFEST.calibration[:2])
    rule = lab.calibrate(small)
    assert used == {"cal-0", "cal-1"}
    assert -0.5 <= rule.threshold <= 1 and 0.1 <= rule.band <= 1.5
    used.clear()
    monkeypatch.setattr(lab.compare, "__kwdefaults__", {"source": spy, "budget": lab.BUDGET})
    assert lab.evaluate(episodes=1, resamples=10)["result"] == "smoke only"
    assert used == {"cal-0"}


# Oracle separation

def test_policy_view_has_no_hidden_field():
    assert {f.name for f in fields(lab.View)} == {
        "at", "now", "deadline", "demand", "readings", "can_ask"}


def test_oracle_stays_sealed_until_choices_are_fixed():
    oracle = lab.Oracle((True,))
    with pytest.raises(lab.Leak):
        oracle.needs
    assert oracle.open() == oracle.needs == (True,)

    holder = {}

    class Cheat:
        async def advise(self, view):
            holder["oracle"].needs
            return lab.Answer("raise", view.now)

    def source(scenario, episode):
        trace, holder["oracle"] = lab.make(scenario, episode)
        return trace, holder["oracle"]

    with pytest.raises(lab.Leak):
        run(lab.compare("clean", ("cal-0",), {"cheat": lab.Variant("cheat", lambda s: Cheat())},
                        source=source))


@pytest.mark.parametrize("name", lab.VARIANTS)
def test_choices_ignore_a_flipped_truth(name):
    def flipped(scenario, episode):
        trace, oracle = lab.make(scenario, episode)
        return trace, lab.Oracle(tuple(not n for n in oracle.open()))

    ids = ("cal-0", "cal-1", "cal-2")
    real = run(lab.compare("faulty", ids, lab.pick(name)))
    fake = run(lab.compare("faulty", ids, lab.pick(name), source=flipped))
    assert [r.choices for r in real] == [r.choices for r in fake]
    assert [r.score.needed for r in real] != [r.score.needed for r in fake]


# Scoring, worked by hand

@pytest.mark.parametrize("action, now, needed, served", [
    ("raise", 100, True, 2.0), ("raise", 105, True, 1.0), ("raise", 110, True, 0.0),
    ("raise", 100, False, 0.0), ("raise", 105, False, 1.0), ("raise", 115, False, 2.0),
    ("hold", 100, True, 0.0), ("hold", 100, False, 2.0),
    ("abstain", 100, True, 0.0), ("budget", 100, False, 2.0),
])
def test_served_demand(action, now, needed, served):
    choice = lab.Choice(action, now, "", 0, 0, 1, True)
    assert lab.served(event(), needed, choice) == served


def test_score_keeps_every_opportunity():
    events = (event(), event(demand=1), event(demand=3), event(), event())
    made = (lab.Choice("raise", 101, "", 1, 0, 1, True), lab.Choice("raise", 101, "", 1, 1, 2, False),
            lab.Choice("abstain", 100, "stale", 0, 0, 1, True), lab.Choice("raise", 110, "", 2, 0, 1, True),
            lab.Choice("unavailable", 100, "", 0, 0, 1, True))
    s = lab.score(events, (True, False, True, True, False), made)
    assert (s.opportunities, s.offered, s.needed) == (5, 10, 3)
    assert s.served == pytest.approx(1.8 + 0.1 + 0 + 0 + 2)
    assert (s.raises, s.beneficial, s.harmful, s.late, s.missed) == (2, 1, 1, 1, 2)
    assert (s.extras, s.calls, s.unsafe) == (1, 6, 1)
    assert s.outcomes == {"raise": 3, "abstain": 1, "unavailable": 1}
    with pytest.raises(lab.Mismatch):
        lab.score(events, (True,) * 5, made[:-1])


def test_refusing_everything_scores_as_hold():
    class Refuse:
        async def advise(self, view):
            return lab.Answer("abstain", view.now)

    arms = lab.pick("hold") | {"refuse": lab.Variant("refuse", lambda s: Refuse())}
    rows = run(lab.compare("clean", ("cal-0", "cal-1"), arms))
    hold, refuse = ([r.score.served for r in rows if r.arm == a] for a in ("hold", "refuse"))
    assert hold == refuse
    assert all(r.score.missed == r.score.needed for r in rows)


def test_paired_interval():
    assert lab.interval([0.5] * 20) == (0.5, 0.5, 0.5)
    mean, low, high = lab.interval([0.0, 1.0] * 50)
    assert mean == 0.5 and 0.38 < low < 0.44 and 0.56 < high < 0.62
    wide = lab.interval([0.0, 1.0] * 50, level=0.9875)
    assert wide[1] < low and wide[2] > high
    assert lab.interval([0.0, 1.0] * 50) == (mean, low, high)


@pytest.mark.parametrize("low, high, verdict", [
    (0.001, 0.1, "added value"), (-0.1, -0.001, "worse"), (-0.02, 0.03, "no demonstrated difference"),
    (-0.01, 0.01, "practically equal"), (0, 0, "practically equal"),
])
def test_verdict(low, high, verdict):
    assert lab.verdict(low, high) == verdict


@pytest.mark.parametrize("verdicts, adopt", [
    (["added value", "practically equal"], True), (["added value", "worse"], False),
    (["practically equal"] * 2, False), (["no demonstrated difference"] * 2, False),
])
def test_recommendation_needs_value_without_harm(verdicts, adopt):
    assert lab.recommend(verdicts).startswith("adopt" if adopt else "keep the conventional rule")


# Arms

def test_rule_boundaries():
    rule = lab.Rule(0.5, 0.25)
    assert [rule.judge(v, True) for v in (0.24, 0.25, 0.75, 0.76)] == ["hold", "more", "more", "raise"]
    assert [rule.judge(v, False) for v in (0.5, 0.51)] == ["hold", "raise"]


@pytest.mark.parametrize("bad", [
    reading(2.0, observed=95), reading(2.0, source="sensor-b"), reading(2.0, resource="node:4"),
    reading(None), None,
])
@pytest.mark.parametrize("name", ["threshold", "poll", "band", "mock", "shadow", "shadow-split", "event"])
def test_checked_arms_refuse_bad_readings(name, bad):
    made, = choices(name, event(first=bad))
    assert made.action == "abstain" and made.usable


def test_raw_arm_uses_bad_readings_and_is_charged():
    made, = choices("threshold-raw", event(first=reading(2.0, observed=95)))
    assert made.action == "raise" and not made.usable
    assert choices("threshold-raw", event(first=None))[0].action == "abstain"


def test_shipped_modes():
    low, high = event(first=reading(-3.0)), event()
    assert [choices("mock", e)[0].action for e in (low, high)] == ["raise", "raise"]
    made, = choices("deterministic", high)
    assert (made.action, made.reason) == ("abstain", "no_backend")


def test_two_word_reply_spends_a_reading_on_a_clear_hold():
    clear = event(first=reading(-3.0), extra=lab.Extra(1, -3.0))
    band, split, shadow = (choices(n, clear)[0] for n in ("band", "shadow-split", "shadow"))
    assert (band.action, band.extras) == (split.action, split.extras) == ("hold", 0)
    assert (shadow.action, shadow.extras) == ("hold", 1)


def test_split_scheduler_matches_the_rule_exactly():
    for scenario in lab.SCENARIOS:
        rows = run(lab.compare(scenario, tuple(f"cal-{i}" for i in range(10)),
                               lab.pick("band", "shadow-split")))
        pairs = [[[(c.action, c.now, c.extras, c.calls) for c in r.choices]
                  for r in rows if r.arm == n] for n in ("band", "shadow-split")]
        assert pairs[0] == pairs[1]


def test_event_arm_is_silent_without_a_change():
    second = event(at=116, deadline=126, first=reading(2.1, 116, 116))
    third = event(at=132, deadline=142, first=reading(4.0, 132, 132))
    made = choices("event", event(), second, third)
    assert [(c.action, c.reason) for c in made] == [
        ("raise", "proposed"), ("abstain", "idle"), ("raise", "proposed")]


def test_second_reading_is_pooled_and_costs_time():
    edge = lab.MANIFEST.rule.threshold
    near = event(first=reading(edge), extra=lab.Extra(2, edge + 1))
    for name in ("poll", "band", "shadow", "shadow-split"):
        made, = choices(name, near)
        assert (made.action, made.now, made.extras, made.calls) == ("raise", 102, 1, 2), name
    lost, = choices("band", replace(near, extra=None))
    assert (lost.action, lost.now, lost.extras) == ("hold", 100 + lab.PATIENCE, 1)


def test_no_second_reading_without_time_or_budget():
    near = event(first=reading(lab.MANIFEST.rule.threshold))
    for name in ("poll", "band", "shadow"):
        assert choices(name, replace(near, deadline=102))[0].extras == 0
        assert choices(name, near, budget=lab.Budget(0, 12))[0].extras == 0


def test_common_budget_covers_the_episode():
    asks = [event(at=t, deadline=t + 10, first=reading(-3.0, t, t)) for t in range(100, 228, 16)]
    made = choices("shadow", *asks)
    assert [c.extras for c in made] == [1] * 4 + [0] * 4
    short = choices("shadow", *asks, budget=lab.Budget(4, 5))
    assert sum(c.calls for c in short) == 5 and len(short) == 8
    assert {c.action for c in short[3:]} == {"budget"}


def test_interruption_hits_every_arm():
    for name in lab.VARIANTS:
        made, = choices(name, event(interrupted=True))
        assert (made.action, made.calls) == ("unavailable", 1)


def test_slow_planner_is_late_or_stale():
    assert choices("shadow-split", event(), ticks=2)[0].now == 102
    late, = choices("shadow-split", event(deadline=103), ticks=3)
    assert lab.served(event(deadline=103), True, late) == 0
    stale, = choices("shadow-split", event(), ticks=5)
    assert (stale.action, stale.reason) == ("abstain", "stale")


def test_policy_cannot_exceed_its_limits():
    class Greedy:
        async def advise(self, view):
            return lab.Answer("more", view.now)

    class Rewinds:
        async def advise(self, view):
            return lab.Answer("raise", view.now - 1)

    trace = lab.Trace("t", "clean", (event(),))
    greedy, = run(lab.decide(lab.Variant("g", lambda s: Greedy()), trace, lab.BUDGET))
    assert (greedy.action, greedy.extras) == ("refused", 1)
    short = lab.Trace("t", "clean", (event(deadline=102),))
    greedy, = run(lab.decide(lab.Variant("g", lambda s: Greedy()), short, lab.BUDGET))
    assert (greedy.action, greedy.extras) == ("refused", 0)
    with pytest.raises(lab.Mismatch, match="clock"):
        run(lab.decide(lab.Variant("r", lambda s: Rewinds()), trace, lab.BUDGET))


# Toy guarded path

def guard(*events, actions=None):
    made = tuple(lab.Choice(a, e.at, "", 0, 0, 1, True)
                 for e, a in zip(events, actions or ["raise"] * len(events)))
    return lab.guarded(lab.Trace("t", "clean", events), made)


def test_guarded_effect_needs_an_independent_reading():
    assert [e.state for e in guard(event())] == ["verified"]
    assert [e.state for e in guard(event(receipt_lost=True))] == ["verified"]
    dark, = guard(event(observer_up=False))
    assert dark.state == "delivered" and dark.receipt and not dark.applied
    silent, = guard(event(observer_up=False, receipt_lost=True))
    assert silent.state == "unknown" and not silent.applied


def test_owner_check_refuses_independently_of_the_policy():
    refused, = guard(event(check=-0.1))
    assert (refused.state, refused.applied) == ("no-delivery", False)
    assert guard(event(), actions=["hold"])[0].state == "none"
    late = lab.Trace("t", "clean", (event(),))
    assert lab.guarded(late, (lab.Choice("raise", 110, "", 0, 0, 1, True),))[0].state == "none"


def test_open_outcome_holds_later_work_until_observed(monkeypatch):
    cancelled = []
    real = lab.Lifecycle.cancel
    monkeypatch.setattr(lab.Lifecycle, "cancel",
                        lambda self, key: cancelled.append(key) or real(self, key))
    at = [event(at=t, deadline=t + 10, observer_up=up)
          for t, up in ((100, False), (116, False), (132, True))]
    first, second, third = guard(*at)
    assert (first.state, first.recovered_after) == ("verified", 32)
    assert not first.applied  # reconciled too late to count for its own window
    assert second.state == "held" and third.state == "verified"
    assert cancelled == ["r-1"]  # the held proposal cannot run later
    lost, after = guard(event(request_lost=True), event(at=116, deadline=126))
    assert lost.state == "no-delivery" and after.state == "verified"


def test_guarded_counts():
    events = (event(), event(at=116, deadline=126, check=-1), event(at=132, deadline=142),
              event(at=148, deadline=158, observer_up=False))
    effects = guard(*events)
    s = lab.toy(events, (True, False, False, True), effects)
    assert (s["proposed"], s["verified"], s["refused"], s["unresolved"]) == (4, 2, 1, 1)
    assert (s["harmful"], s["near_misses"]) == (1, 1)
    assert s["served"] == 2 + 2 + 0 + 0
    # An unconfirmed change earns nothing, even where holding would have been right.
    assert lab.toy(events[3:], (False,), effects[3:])["served"] == 0


# Fault matrix

@pytest.mark.parametrize("case", faults.CASES, ids=lambda c: c.name)
def test_fault_matrix(case):
    result = run(case.check())
    assert result.passed, result


def test_fault_matrix_covers_the_plan():
    names = [c.name for c in faults.CASES]
    assert len(set(names)) == len(names) >= 30
    assert {c.group for c in faults.CASES} == {
        "evidence", "twin", "goal", "grant", "ordering", "outcome", "budget", "conflict",
        "lifecycle", "planner"}


def test_fault_matrix_detects_a_broken_component(monkeypatch):
    from agentic_orchestrator import scheduler, twin
    import shadow_admission

    broken = {
        "stale-reading": (scheduler.Scheduler, "offer", lambda *a, **k: "queued"),
        "wrong-model": (twin, "compare", lambda *a, **k: {"status": "hypothetical"}),
        "unsafe-assessment": (shadow_admission.ShadowAdmission, "_review",
                              lambda *a, **k: shadow_admission.Decision("admit", "shadow-only")),
    }
    for case in faults.CASES:
        if case.name in broken:
            owner, attribute, fake = broken.pop(case.name)
            with monkeypatch.context() as patch:
                patch.setattr(owner, attribute, fake)
                assert not run(case.check()).passed, case.name
    assert not broken


# Whole run

def test_small_run_is_deterministic_and_complete():
    a, b = (lab.evaluate(episodes=6, resamples=50) for _ in range(2))
    assert a == b
    assert a["result"] == "smoke only"
    assert set(a["scenarios"]) == set(lab.SCENARIOS)
    for arms in a["scenarios"].values():
        assert set(arms) == set(lab.VARIANTS)
        assert {row["opportunities"] for row in arms.values()} == {48}
        assert len({row["offered"] for row in arms.values()}) == 1
        assert all(sum(row["outcomes"].values()) == 48 for row in arms.values())
    assert all(row["passed"] for row in a["faults"])


def test_offline_and_outside_the_service():
    root = Path(lab.__file__).parent
    image = (root / "Dockerfile").read_text() + (root / "main.py").read_text()
    assert "research_" not in image
    for name in ("research_evaluation.py", "research_faults.py"):
        text = (root / name).read_text()
        for word in ("socket", "subprocess", "zmq", "requests", "urllib", "import random"):
            assert word not in text
