"""What came of a turn, next to the context it had. Readings decide, not receipts, and a person reviews every lesson. DUMMY data only."""

from dataclasses import fields, replace
import json

import pytest

from agentic_orchestrator.context.builder import Guidance
from agentic_orchestrator.context.feedback import ContextFeedback, Suggestion
from agentic_orchestrator.context.storage import MemoryStore, open_feedback
from agentic_orchestrator.observation.metrics import MetricObservation
from agentic_orchestrator.retrieval.journal import MAX_RUNS, Expect, Journal, Receipt
from agentic_orchestrator.retrieval.memory import Exact, Namespace
from agentic_orchestrator.runtime.feedback import Feedback
from test_context_action_handoff import Stand
from test_context_action_planning import OPERATION, SCHEMA, demo
from test_context_reasoner import respond
from test_context_refresh import app, run, seen
from test_context_turns import NODE

SPACE = "synthetic", "bench"
METRIC = "measurement:lab:Demo:3:level"


class Loop(Stand):
    """A turn, the existing journal of the review loop, and what is remembered about both."""

    def __init__(self, folder=None, journal=None, **options):
        super().__init__(**options)
        self.journal = journal or Journal(clock=self.clock)
        self.loop = Feedback(self.journal, expect={NODE: (Expect("gain", "dB", 4.5, 5.5),)}, clock=self.clock)
        self.store = open_feedback(str(folder)) if folder else MemoryStore()
        self.open()

    def open(self):
        self.feedback = ContextFeedback(SPACE, self.journal, self.store, clock=self.clock)

    @property
    def found(self):
        return self.service.snapshot()

    async def turn(self, *entries, linked=True):
        """Ask, recommend, have it reviewed, and note all of it. Return the ID of the run."""
        self.one, = found, = await self.recommend(*entries)
        self.wanted = await self.request()
        self.key = self.loop.review(self.review, "review", (), self.record)
        self.said = self.feedback.note(self.key, self.advice, self.found, found if linked else None)
        return self.key

    def receipt(self, accepted=True, **changes):
        return self.journal.receive(self.key, Receipt(**{**dict(ref="c1", source="guard", producer="receipts", correlation=self.key,
                                                                at=self.clock.now, accepted=accepted), **changes}))

    def read(self, value=5, ref="r1", source="meter", after=1):
        self.clock.now += after
        now = self.clock.now
        return self.journal.observe(self.key, MetricObservation(ref, source, f"p-{source}", *SPACE, "3", NODE, "gain", "dB", value, now, now, now + 5), self.key)

    async def done(self, value=5, choice="approved"):
        await self.turn()
        assert self.said == "accepted" and self.feedback.decide(self.key, "bob", choice) == "accepted"
        assert self.receipt() == "accepted" and self.read(value) == "accepted"

    def outcome(self):
        found, = self.feedback.history(self.found)
        return found.outcome

    def suggest(self, value="up", term="direction", subject=METRIC, origin="person", runs=None, **options):
        return self.feedback.suggest(self.found, subject, term, value, origin=origin, by="p", runs=(self.key,) if runs is None else runs, **options)

    def memory(self):
        space = Namespace("o", *SPACE)
        return Exact(space, self.feedback.references(self.book, space, lambda: self.found), self.book._clock)


def scenario(work, **options):
    async def go():
        async with Loop(**options) as w:
            await work(w)
    run(go())


# What is noted

def test_a_turn_is_linked_to_its_run_without_words_or_values():
    async def work(w):
        await w.turn()
        assert w.said == "accepted" and w.feedback.note(w.key, w.advice, w.found, w.one) == "duplicate"
        found, = w.feedback.history(w.found)
        episode = found.episode
        assert (episode.run, episode.goal, episode.revision, episode.node, episode.resource) == (w.key, "a", 1, NODE, NODE)
        assert (episode.context, episode.generation) == (w.found.digest, 1)
        assert (episode.operation, episode.sha256, episode.action) == (OPERATION, w.found.find(OPERATION).digest, "set")
        assert (found.verdict, found.receipt, found.outcome, found.stands, episode.choice) == ("admit", None, "unknown", True, None)
        text = w.feedback.export()
        assert "drifts" not in text and "Hold the" not in text and '"level"' not in text
    scenario(work)


def test_the_context_can_be_asked_what_happened():
    async def work(w):
        await w.done()
        for key in (NODE, OPERATION):
            assert [o.episode.run for o in w.feedback.history(w.found, about=key)] == [w.key]
        assert w.feedback.history(w.found, about="node:lab:4") == ()
    scenario(work, apps=(demo(),))


def test_only_the_run_of_this_turn_is_accepted():
    async def work(w):
        await w.turn()
        note, one = w.feedback.note, w.one
        assert note("other", w.advice, w.found) == "unknown-run"
        assert note(w.key, w.advice, w.found, replace(one, revision=2)) == "another-turn"
        assert note(w.key, w.advice, w.found, replace(one, generation=2)) == "another-turn"
        assert note(w.key, w.advice, w.found) == "conflict"
        w.feedback.delete(w.key)
        w.clock.now += 301
        w.sample()
        key = w.loop.review(replace(w.review, readings=tuple(w.collector.current(f"s{w.count}") for _ in range(1))), "review", (), None)
        assert note(key, w.advice, w.found) == "another-turn"
        with pytest.raises(ValueError):
            note(w.key, w.advice.response, w.found)
        w.model.reply = lambda r: "nonsense"
        assert note(w.key, replace(w.advice, response=None), w.found) == "no-answer"
    scenario(work)


def test_a_turn_with_an_older_context_is_not_linked():
    async def work(w):
        found, = await w.recommend()
        w.record = await w.records.record(w.review, "review", None)
        key = w.loop.review(w.review, "review", (), w.record)
        await w.see(seen(demo(SCHEMA.replace('"maximum":10', '"maximum":9'))))
        assert w.feedback.note(key, w.advice, w.found, found) == "context-changed"
    scenario(work)


# What counts as an outcome

def test_a_receipt_is_not_an_outcome():
    async def work(w):
        await w.turn()
        w.feedback.decide(w.key, "bob", "approved")
        assert w.receipt() == "accepted"
        found, = w.feedback.history(w.found)
        assert (found.receipt, found.outcome) == ("accepted", "unknown") and w.feedback.lessons(w.found) == ()
        assert w.read(5, source="guard") == "not-independent" and w.outcome() == "unknown"
        assert w.read(5) == "accepted" and w.outcome() == "satisfied"
    scenario(work)


@pytest.mark.parametrize("value,outcome", [(5, "satisfied"), (9, "failed")])
def test_an_independent_reading_teaches_something_about_the_exact_version(value, outcome):
    async def work(w):
        await w.done(value)
        lesson, = w.feedback.lessons(w.found)
        assert (lesson.kind, lesson.name, lesson.version, lesson.node, lesson.counts) == (
            "operation", OPERATION, w.found.find(OPERATION).digest, NODE, ((outcome, 1),))
        assert lesson.current is True and lesson.status == "candidate"
    scenario(work)


@pytest.mark.parametrize("change", ["rejected", "undecided", "refused", "no-receipt", "unlinked", "advisory"])
def test_an_action_that_was_not_taken_teaches_nothing_about_it(change):
    async def work(w):
        await w.turn(*([w.entry(sha256="0" * 64)] if change == "advisory" else []), linked=change != "unlinked")
        if change != "undecided":
            w.feedback.decide(w.key, "bob", "rejected" if change == "rejected" else "approved")
        if change != "no-receipt":
            w.receipt(accepted=change != "refused")
        assert w.read() == "accepted" and w.outcome() == "satisfied" and w.feedback.lessons(w.found) == ()
    scenario(work)


def test_sources_that_disagree_are_a_contradiction():
    async def work(w):
        await w.done(5)
        assert w.read(9, "r2", "other") == "accepted" and w.outcome() == "contradictory"
        assert w.feedback.lessons(w.found)[0].counts == (("contradictory", 1),)
        assert w.feedback.quality() == (("meter", "gain", 0, 1), ("other", "gain", 0, 1))
        assert w.memory()._records() == ()
        assert w.read(5, "r3", "other") == "accepted" and w.outcome() == "satisfied"
        assert w.feedback.quality() == (("meter", "gain", 1, 0), ("other", "gain", 1, 0))
    scenario(work)


def test_one_source_that_changes_is_no_contradiction():
    async def work(w):
        await w.done(9)
        assert w.read(5, "r2") == "accepted" and w.outcome() == "satisfied" and w.feedback.quality() == ()
    scenario(work)


def test_a_skill_counts_only_if_the_answer_used_it():
    row = Guidance("DUMMY-skill", "1.0.0", "b" * 64, NODE, ((("score", 1),),), (), ("s1",), 1004.0)

    async def go(cite):
        async with Loop() as w:
            prepared = await w.turns.prepare(w.review, guidance=(row,))
            key = next(i.id for i in prepared.view.items if i.kind == "guidance")
            await w.recommend()
            response = replace(w.advice.response, plan=(), decision="review", generation=prepared.view.generation,
                               cites=("e1", key) if cite else ("e1",))
            w.record = await w.records.record(w.review, "review", None)
            w.key = w.loop.review(w.review, "review", (), w.record)
            assert w.feedback.note(w.key, replace(w.advice, prepared=prepared, response=response), w.found) == "accepted"
            w.read()
            return [(x.kind, x.name, x.version, x.current, x.counts) for x in w.feedback.lessons(w.found)]

    async def work():
        assert await go(True) == [("skill", "DUMMY-skill", "1.0.0:" + "b" * 64, None, (("satisfied", 1),))] and await go(False) == []
    run(work())


def test_a_revoked_run_and_a_deleted_run_are_not_used():
    async def work(w):
        await w.done()
        w.journal.revoke(w.key)
        assert w.outcome() == "revoked" and w.feedback.lessons(w.found) == () and w.memory()._records() == ()
        w.journal.delete(w.key)
        assert w.feedback.history(w.found) == () and w.feedback.status()["episodes"] == 0
    scenario(work)


def test_an_operators_choice_is_noted_once():
    async def work(w):
        await w.turn()
        assert w.feedback.decide("other", "bob", "approved") == "unknown-run"
        assert w.feedback.decide(w.key, "bob", "approved") == "accepted" and w.feedback.decide(w.key, "bob", "approved") == "duplicate"
        assert w.feedback.decide(w.key, "eve", "rejected") == "conflict"
        for bad in ("yes", None):
            with pytest.raises(ValueError):
                w.feedback.decide(w.key, "bob", bad)
    scenario(work)


# The next turn

def test_the_next_turn_has_fresh_context_and_the_verified_outcome_as_history():
    async def work(w):
        await w.done()
        w.turns._memory = w.memory()
        w.sample(6)
        w.review = w.turns.latest(w.review)
        prepared = await w.turns.prepare(w.review)
        past, = prepared.history
        assert (past.ref, past.decision, past.provenance) == ("r1", w.key, "meter")
        items = json.loads(prepared.view.encode())["items"]
        history, = [i for i in items if i["kind"] == "history"]
        assert history["past"] is True and [i["value"] for i in items if i["kind"] == "evidence"] == [6]
        w.clock.now += 5
        w.sample(6)
        w.review = w.turns.latest(w.review)
        assert (await w.turns.prepare(w.review)).history == ()    # an old outcome says nothing about now
    scenario(work)


@pytest.mark.parametrize("change", ["schema", "effect", "gone", "restart", "goal"])
def test_history_ends_when_what_it_was_about_has_changed(change):
    async def work(w):
        await w.done()
        assert [r.decision for r in w.memory()._records()] == [w.key]
        if change == "goal":
            w.book.cancel("alice", "a", 1, "gone")
        else:
            w.service._catalogue.effect = ("resets",) if change == "effect" else ("sets-level",)
            await w.see(seen(demo(SCHEMA.replace('"maximum":10', '"maximum":9'))) if change == "schema" else seen(app()) if change == "gone"
                        else seen(demo(), run="run-2") if change == "restart" else seen(demo()))
            assert w.feedback.history(w.found)[0].stands is False
        assert w.memory()._records() == ()
        lesson, = w.feedback.lessons(w.found)
        assert lesson.current is (change in ("effect", "restart", "goal")) and w.feedback.lessons()[0].current is None
    scenario(work)


def test_without_a_context_there_is_no_history():
    async def work(w):
        await w.done()
        space = Namespace("o", *SPACE)
        assert Exact(space, w.feedback.references(w.book, space, lambda: None), w.book._clock)._records() == ()
    scenario(work)


# Suggestions

def test_a_suggestion_changes_nothing_before_and_after_a_person_accepts_it():
    async def work(w):
        await w.done()
        before = w.found
        key = w.suggest()
        assert w.suggest() == key and w.feedback.corrections(w.found) == ()
        candidate, = w.feedback.suggestions()
        assert (candidate.ruling, candidate.origin, candidate.value, candidate.id) == (None, "person", "up", key)
        assert w.feedback.review(key, "carol", "accept", w.found) == "accepted"
        found, = w.feedback.corrections(w.found)
        assert (found.subject, found.term, found.value, found.reviewer) == (METRIC, "direction", "up", "carol")
        assert w.found == before and w.found.meaning(METRIC, "direction") == (None, "unknown")
        assert w.feedback.review(key, "carol", "reject", w.found) == "already-reviewed"
        assert w.feedback.review("0" * 64, "carol", "accept", w.found) == "unknown-suggestion"
    scenario(work)


def test_what_a_model_infers_needs_a_verified_outcome_and_a_review():
    async def work(w):
        await w.turn()
        key = w.suggest(origin="model")
        assert w.feedback.corrections(w.found) == () and w.feedback.review(key, "carol", "accept", w.found) == "unverified"
        w.receipt()
        assert w.feedback.review(key, "carol", "accept", w.found) == "unverified"
        w.read()
        assert w.feedback.corrections(w.found) == () and w.feedback.review(key, "carol", "accept", w.found) == "accepted"
        with pytest.raises(ValueError):
            w.suggest("Any words of a model", "purpose", origin="model")
        assert w.suggest("Reviewed words", "purpose")
    scenario(work)


def test_a_suggestion_about_another_version_is_not_accepted():
    async def work(w):
        await w.done()
        kept, later = w.suggest("sets-level", "effect", OPERATION), w.suggest("moves-level", "effect", OPERATION)
        assert w.feedback.review(kept, "carol", "accept", w.found) == "accepted" and len(w.feedback.corrections(w.found)) == 1
        await w.see(seen(demo(SCHEMA.replace('"maximum":10', '"maximum":9'))))
        assert w.feedback.corrections(w.found) == () and w.feedback.review(later, "carol", "accept", w.found) == "context-changed"
        assert w.feedback.review(later, "carol", "accept", None) == "context-changed"
        assert w.feedback.review(later, "carol", "reject", None) == "accepted"
    scenario(work)


@pytest.mark.parametrize("bad", [
    {"subject": "node:lab:9"}, {"term": "permission"}, {"value": "unknown"}, {"value": ""}, {"origin": "system"}, {"runs": ("other",)}, {"runs": "x"}])
def test_a_wrong_suggestion_is_refused(bad):
    async def work(w):
        await w.turn()
        with pytest.raises(ValueError):
            w.suggest(**bad)
        assert w.feedback.suggestions() == ()
    scenario(work)


# Storage

def test_a_restart_keeps_the_history_and_nothing_current(tmp_path):
    async def work(w):
        await w.done()
        key = w.suggest()
        w.feedback.review(key, "carol", "accept", w.found)
        before = w.feedback.export(), w.feedback.history(w.found), w.feedback.lessons(w.found)
        w.open()
        assert (w.feedback.export(), w.feedback.history(w.found), w.feedback.lessons(w.found)) == before
        assert w.feedback.history()[0].stands is None
        assert w.feedback.delete() == 1 and w.feedback.history(w.found) == () and w.feedback.suggestions() == ()
        w.open()
        assert w.feedback.history(w.found) == ()
    scenario(work, folder=tmp_path)


def test_the_history_is_bounded():
    async def work(w):
        await w.turn()
        first, key = w.feedback, w.key
        with pytest.raises(ValueError):
            ContextFeedback(SPACE, w.journal, clock=w.clock, episodes=MAX_RUNS + 1)
        w.feedback = ContextFeedback(SPACE, w.journal, w.store, clock=w.clock, episodes=1)
        w.sample()
        w.review = w.turns.latest(w.review)
        await w.turn()
        assert [o.episode.run for o in w.feedback.history(w.found)] == [w.key] != [key] and w.feedback.status()["dropped"] == 1
        w.suggest()
        w.clock.now += 6 * 86400
        ContextFeedback(SPACE, w.journal, w.store, clock=w.clock, keep=5 * 86400)
        w.open()
        assert w.feedback.history() == () and w.feedback.suggestions() == ()
        assert first is not w.feedback
    scenario(work)


@pytest.mark.parametrize("change", [
    lambda d: d.update(schema=2), lambda d: d.update(environment=["synthetic", "other"]), lambda d: d.update(extra=1), lambda d: d.update(dropped=-1),
    lambda d: d["episodes"][0].update(node=5), lambda d: d["episodes"][0].update(choice="yes"), lambda d: d["episodes"].append(d["episodes"][0]),
    lambda d: d["suggestions"][0].update(ruling="accept"), lambda d: d["suggestions"][0].update(subject="a b"), lambda d: d["suggestions"][0].update(authorized=True)])
def test_a_damaged_history_is_refused_and_kept(change):
    async def work(w):
        await w.turn()
        w.suggest()
        doc = json.loads(w.feedback.export())
        change(doc)
        w.store.write("x", doc)
        with pytest.raises(ValueError):
            w.open()
        assert w.store.read("x") == [doc]
    scenario(work)


def test_a_failed_write_changes_nothing():
    async def work(w):
        await w.turn()

        def broken(*args):
            raise OSError
        w.store.write = broken
        with pytest.raises(OSError):
            w.feedback.decide(w.key, "bob", "approved")
        del w.store.write
        assert w.feedback.history(w.found)[0].episode.choice is None
    scenario(work)


def test_the_folder_is_its_own(tmp_path):
    (tmp_path / "journal.json").write_text("{}")
    with pytest.raises(ValueError):
        ContextFeedback(SPACE, Journal(), open_feedback(str(tmp_path)))
    with pytest.raises(ValueError):
        open_feedback("relative")


def test_it_cannot_change_a_policy_profile_or_action():
    public = {n for n in dir(ContextFeedback) if not n.startswith("_")}
    assert public == {"note", "decide", "history", "lessons", "quality", "references", "suggest", "review", "suggestions", "corrections",
                      "status", "export", "delete"}
    assert not {f.name for f in fields(Suggestion)} & {"authorized", "permission", "policy"}
