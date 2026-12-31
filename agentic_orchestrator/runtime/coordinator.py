"""Optional loop that watches sources and has due goals reviewed, one at a time.

It wakes for a new sample or after a pause, never in between. A result is advice that is
logged and shown. The loop holds no route for commands. It cannot activate a goal, undo
a revocation or read a source that the configuration does not name.
"""

import asyncio
from collections import Counter, deque
from contextlib import nullcontext
from dataclasses import asdict, dataclass, replace
import json
import time

from ..goal_lifecycle.goals import _identifier
from ..observation.collector import Collector, Need
from ..observation.evidence import LIMIT, _number
from ..observation.metrics import _require
from ..observation.sources import SourceRegistry
from ..reasoning.consult import Note, Panel
from ..reasoning.planner import ReviewPlanner, Step
from ..reasoning.policies import Registry
from ..reasoning.reasoner import Advice, ProviderRegistry, Reasoner, describe

VERSION = 1
CLOSING = 5


async def _mock(review):
    return "review"


async def _deterministic(review):
    return "observe" if review.missing else "review"


ADVISERS = {"mock": _mock, "deterministic": _deterministic}


@dataclass(frozen=True, slots=True)
class Limits:
    """Seconds, except for the counts retries, results and reviews."""

    pause: float = 1        # longest wait before goals and times are checked again
    gap: float = 0.1        # shortest time between two checks
    poll: float = 1         # between two reads of a source that is not followed
    timeout: float = 1      # for one reply
    consult: float = 0.5    # for all notes beside one review
    assure: float = 0.5     # for the verdict on one decision record
    retry: float = 2        # before a failed review or a lost source is tried again
    retries: int = 3        # in a row, for one goal or one followed source
    results: int = 64       # kept for display
    reviews: int = 1024     # in one session

    def __post_init__(self):
        for name, least, most in (("pause", 0.05, 60), ("gap", 0.01, 60), ("poll", 0.1, 60),
                                  ("timeout", 0.01, 60), ("consult", 0.01, 60),
                                  ("assure", 0.01, 60), ("retry", 0.05, 3600)):
            value = getattr(self, name)
            _require(_number(value) and least <= value <= most, f"invalid {name}")
        for name, least in (("retries", 0), ("results", 1), ("reviews", 1)):
            value = getattr(self, name)
            _require(type(value) is int and least <= value <= 1024, f"invalid {name}")


class Coordinator:
    """One session. needs maps a resource of this environment to what its goals need."""

    def __init__(self, book, collector, adviser, needs, *, policies=None, follow=(),
                 limits=Limits(), clock=time.time, log=None, consultants=None,
                 assurance=None, journal=None, actions=None, observer=None, cycle=None):
        self._book, self._collector, self._adviser = book, collector, adviser
        self._needs, self._limits, self._clock = dict(needs), limits, clock
        self._planner = ReviewPlanner(book, collector, clock, policies, reviews=limits.reviews)
        self._follow = frozenset(follow)
        _require(self._follow <= set(collector.followed), "a source that cannot be followed")
        if type(adviser) is Reasoner:
            _require(adviser.longest < limits.timeout, "the reply timeout is too short")
        self._panel = Panel(consultants or {}, clock=clock, timeout=limits.consult)
        self._desk = None
        if assurance is not None:
            from .decisions import DecisionDesk
            self._desk = DecisionDesk(book, collector, assurance, clock=clock,
                                      timeout=limits.assure)
        self._journal = journal
        self._actions = None
        if actions is not None:
            from .actions import ActionDesk
            _require(self._desk is not None, "actions need assurance")
            self._actions = ActionDesk(book, collector, self._desk, self._needs, clock=clock,
                                       **actions)
        self._observer = observer
        if observer is not None:
            observer.join(journal and journal.journal, self._actions and self._actions.confirm)
        self._cycle, self._resting = cycle, {}    # {goal: (revision, why it needs no review)}
        self._log = log or (lambda line: None)
        self._results = deque(maxlen=limits.results)
        self._counts, self._tries, self._ended = Counter(), Counter(), set()
        self._said = {}
        self._late = None  # an adviser that has not stopped yet
        self.state = "ready"

    async def run(self):
        """Work until cancelled. Then stop every task and close the sources."""
        _require(self.state == "ready", "a session runs once")
        self.state = "running"
        try:
            async with self._actions.listen() if self._actions else nullcontext():
                async with asyncio.TaskGroup() as group:
                    for source_id in self._collector.sources:
                        group.create_task(self._watch(source_id))
                    await self._loop()
        finally:
            self.state = "stopped"
            if self._late:
                self._late.cancel()
            if type(self._adviser) is Reasoner:
                self._adviser.close()
            try:
                await asyncio.wait_for(self._collector.close(), CLOSING)
            except TimeoutError:
                pass

    def status(self):
        """Describe the loop itself. This says nothing about whether a goal is met."""
        sources = {}
        for source_id in self._collector.sources:
            health = self._collector.health(source_id)
            sources[source_id] = {"state": health.state, "reason": health.reason,
                                  "given_up": source_id in self._ended}
        found = {"state": self.state, "degraded": self._collector.intake.degraded,
                "adviser_busy": self._late is not None, "sources": sources,
                "reviews_left": self._planner.remaining,
                "counts": dict(sorted(self._counts.items())), "results": list(self._results)}
        if type(self._adviser) is Reasoner:
            found["reasoning"] = self._adviser.status()
        if self._panel:
            found["consultants"] = self._panel.status()
        if self._desk:
            found["assurance"] = self._desk.status()
        if self._journal:
            found["journal"] = self._journal.status()
        if self._actions:
            found["actions"] = self._actions.status()
        if self._observer:
            found["context"] = self._observer.status()
        if self._cycle:
            found["resting"] = {goal: why for goal, (_, why) in self._resting.items()}
        return found

    def wake(self, view):
        """Review a goal soon, also one that has ended here. Say whether the session follows it."""
        if self._resting.pop(view.goal.record_id, None) and self._cycle:
            self._cycle.again(view.goal.record_id)
        self._track()
        return self._planner.wake(view.goal.record_id, self._clock())

    def again(self):
        """Review the goals soon that rest because nothing changed."""
        for goal in [goal for goal, (_, why) in self._resting.items() if why == "no-progress"]:
            try:
                self.wake(self._book.inspect(goal))
            except (KeyError, OSError, ValueError):
                pass    # it is over, or the next look finds it

    # Sources

    async def _watch(self, source_id):
        lost = 0
        while True:
            if source_id not in self._follow:
                await self._collector.refresh(only=(source_id,))
                await asyncio.sleep(self._limits.poll)
                continue
            before = self._collector.accepted(source_id)
            await self._collector.follow(only=(source_id,))
            # It ended, so its evidence is gone. Only newer samples count after this.
            lost = 1 if self._collector.accepted(source_id) > before else lost + 1
            if lost > self._limits.retries:
                self._ended.add(source_id)
                return
            await asyncio.sleep(self._limits.retry)

    # Goals

    async def _loop(self):
        intake = self._collector.intake
        while True:
            try:
                # A separate receive task can swallow shutdown on Python 3.11.
                async with asyncio.timeout(self._limits.pause):
                    await intake.receive()
            except TimeoutError:
                pass
            while intake.take():  # one check covers everything that has arrived
                pass
            self._track()
            await self._review()
            await asyncio.sleep(self._limits.gap)

    def _track(self):
        """Take up active goals that an operator set, and drop withdrawn ones."""
        try:
            for view in self._book.snapshots():
                goal = view.goal
                if self._resting.get(goal.record_id, (view.revision,))[0] != view.revision:
                    del self._resting[goal.record_id]
                if view.terminal_reason:
                    self._planner.release(goal.record_id)
                    self._tries.pop(goal.record_id, None)
                elif (goal.state == "active" and goal.environment == self._collector.environment
                      and goal.resource_id in self._needs):
                    if self._planner.track(goal.record_id, self._needs[goal.resource_id]) == "full":
                        self._note(Step("full", goal.record_id))
        except (OSError, ValueError):
            self._note(Step("unavailable"))

    async def _review(self):
        if self._late:
            if not self._late.done():
                return
            self._late.cancelled() or self._late.exception()
            self._late = None
        for _ in range(LIMIT):
            step = self._planner.next()
            if step.review:
                step, review, advice = await self._ask(step.review)
                notes, decision, cycle = (), None, None
                if step.reason == "proposed":
                    notes, decision = await asyncio.gather(
                        self._consult(review), self._assure(step, review, advice))
                    if self._cycle:
                        cycle = await self._cycle.run(review, step.intent)
                        decision = cycle.record or decision
                        if cycle.ending:
                            self._planner.rest(review.goal, review.revision)
                            self._resting[review.goal] = review.revision, cycle.ending
                self._record(step, review, advice, notes, decision, cycle)
                if self._late:
                    return
            else:
                self._note(step)
                if step.reason != "budget":  # then another goal may still be due
                    return

    async def _ask(self, review):
        async def reply():
            return await self._adviser(review)

        advice = None
        task = asyncio.create_task(reply())
        try:
            done, _ = await asyncio.wait({task}, timeout=self._limits.timeout)
        finally:
            task.cancel()
        if not done:
            self._late = task  # no other review starts before it has stopped
            step = self._planner.fail(review, "timeout")
        elif task.cancelled() or task.exception():
            step = self._planner.fail(review, "failed")
        elif type(task.result()) is Advice:
            advice = task.result()
            if advice.response:
                step = self._planner.settle(review, advice.response.decision)
            else:
                step = self._planner.fail(
                    review, "timeout" if advice.reason == "timeout" else "failed")
        else:
            step = self._planner.settle(review, task.result())
        self._again(review.goal, step)
        return step, review, advice

    async def _consult(self, review):
        """Collect notes for a finished review. They count only while it still stands."""
        if not self._panel:
            return ()
        notes = await self._panel.ask(review)
        if self._stands(review):
            return notes
        return tuple(Note(n.name, n.kind, "stale") for n in notes)

    async def _assure(self, step, review, advice):
        """Have independent assurance judge the result. It sees no notes and no advice."""
        if not self._desk:
            return None
        response = advice.response if advice else None
        return await self._desk.record(review, step.intent, response.draft if response else None)

    def _stands(self, review):
        """Say whether the goal and every reading of this review are still current.

        A withdrawn or expired goal has a new revision too.
        """
        try:
            return (self._book.inspect(review.goal).revision == review.revision
                    and all(self._collector.current(r.observation_id) == r
                            for r in review.readings))
        except Exception:  # noqa: BLE001 - fail closed when a store fails
            return False

    def _again(self, key, step):
        """Ask for another look after a failed review, a bounded number of times."""
        if step.reason in ("proposed", "abstained"):
            self._tries.pop(key, None)
        elif step.reason in ("timeout", "failed", "malformed", "superseded") or step.missing:
            self._tries[key] += 1
            if self._tries[key] > self._limits.retries:
                self._tries.pop(key)
                self._counts["given-up"] += 1
            else:
                self._planner.track(key, None, observe_at=self._clock() + self._limits.retry)

    # Results

    def _note(self, step):
        """Record why there is no review, once for as long as nothing changes."""
        if step.reason not in ("idle", "debounce") and self._said.get(step.goal) != step:
            self._said[step.goal] = step
            self._record(step)

    def _record(self, step, review=None, advice=None, notes=(), decision=None, cycle=None):
        if review:
            self._said.clear()
        self._counts[step.reason] += 1
        entry = {"at": self._clock(), "goal": step.goal, "reason": step.reason,
                 "trigger": step.trigger, "intent": step.intent,
                 "missing": [list(item) for item in step.missing],
                 "revision": review.revision if review else None,
                 "evidence": [r.observation_id for r in review.readings] if review else []}
        line = dict(entry, audit="review")
        if advice:  # the provider's own words stay out of the log
            entry["advice"], line["advice"] = describe(advice, private=True), describe(advice)
        if notes:  # their contents too
            entry["notes"] = [asdict(n) for n in notes]
            line["notes"] = [{"name": n.name, "kind": n.kind, "reason": n.reason} for n in notes]
        if decision:  # digests and references only
            entry["decision"] = line["decision"] = decision
        if cycle:
            entry["cycle"], line["cycle"] = cycle.document, cycle.line
        if self._journal and step.reason == "proposed":
            entry["run"] = line["run"] = self._journal.review(review, step.intent, notes, decision)
        if self._actions and step.reason == "proposed":
            request = self._actions.offer(review, step.intent, decision)
            if request:  # an operator needs all of it, the log only its ID
                entry["action"], line["action"] = request, request["id"]
        if self._observer and review:
            entry["context"], line["context"] = self._observed(review, entry)
        self._results.append(entry)
        self._log(json.dumps(line, sort_keys=True))


    def _observed(self, review, entry):
        try:
            return self._observer.observe(review, entry.get("run"), entry.get("action"))
        except Exception:  # noqa: BLE001 - a finished review stands without it
            return ({"reason": "failed"},) * 2


def _needs(items):
    _require(type(items) is list and 0 < len(items) <= LIMIT, "invalid needs")
    found = {}
    for item in items:
        _require(type(item) is dict and set(item) == {"resource", "metrics"}
                 and type(item["metrics"]) is list and 0 < len(item["metrics"]) <= LIMIT,
                 "invalid need")
        _identifier(item["resource"])
        _require(item["resource"] not in found, "repeated resource")
        found[item["resource"]] = tuple(
            Need(**metric) if type(metric) is dict else Need(metric) for metric in item["metrics"])
    return found


def configure(document, book, *, clock=time.time, log=None, sources=None, advisers=ADVISERS,
              policies=None, providers=None, memory=None, consultants=None,
              assurance=None, observer=None):
    """Build a session from a decoded trusted configuration.

    Reviewed code may pass its own registries. By default the sources are the REST and MCP
    adapters, limited to the origins that this configuration names, and the fixture.
    consultants maps names to more of them, beside the twins that the configuration names.
    assurance maps type names to more ways to reach an independent reviewer.
    observer adds to finished reviews, for example ContextReviews. It cannot change them.
    """
    required = {"version", "environment", "sources", "needs"}
    _require(required <= set(document) <= required | {
                 "follow", "policies", "adviser", "reasoning", "limits", "twins", "assurance", "journal",
                 "actions"}
             and not {"adviser", "reasoning"} <= set(document)
             and type(document["version"]) is int and document["version"] == VERSION,
             "invalid coordinator configuration")
    try:
        entries = document["sources"]
        if sources is None:
            from ..observation.mcp_source import mcp_sources
            from ..observation.rest import rest_sources
            origins = {e["options"]["origin"] for e in entries if e["type"] != "fixture"}
            sources = SourceRegistry({"rest": rest_sources(origins), "mcp": mcp_sources(origins)})
        built = sources.configure(json.dumps({"version": 1, "sources": entries}), clock)
        environment = document["environment"]
        _require(set(environment) == {"type", "id"}, "invalid environment")
        collector = Collector(environment["type"], environment["id"], built, clock)
        if "reasoning" in document:
            adviser = (providers or ProviderRegistry()).build(document["reasoning"], book,
                                                              clock=clock, memory=memory)
        else:
            name = document.get("adviser", "deterministic")
            _require(name in advisers, "unknown adviser")
            adviser = advisers[name]
        extra = dict(consultants or {})
        if "twins" in document:
            from ..twin_adapter.simulation import simulations
            twins = simulations(document["twins"])
            _require(not extra.keys() & twins.keys(), "repeated consultant")
            extra |= twins
        reviewer = None
        if "assurance" in document:
            from .decisions import assurance as connect
            reviewer = connect(document["assurance"], assurance)
        kept = None
        if "journal" in document:
            from .feedback import feedback
            kept = feedback(document["journal"], clock)
        chosen = (policies or Registry()).build({"version": 1, **document.get("policies", {})})
        return Coordinator(book, collector, adviser, _needs(document["needs"]),
                           policies=chosen, follow=document.get("follow", ()),
                           limits=replace(Limits(), **document.get("limits", {})),
                           clock=clock, log=log, consultants=extra, assurance=reviewer,
                           journal=kept, actions=document.get("actions"), observer=observer)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("invalid coordinator configuration") from exc
