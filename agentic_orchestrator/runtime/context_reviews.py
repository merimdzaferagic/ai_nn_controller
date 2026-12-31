"""Lets the optional review loop ask with the network context, and adds what came of it to a result.

The loop stays as it is. It keeps its own sources, reviewer, journal and actions, and asks this
part like any other adviser. This part reads the same controllers again for the context, asks one
provider, and compares a plan with reviewed actions. Whatever fails here ends in no advice.
Nothing here can approve or send anything.
"""

import asyncio
from dataclasses import dataclass, fields, replace
from datetime import datetime, timezone
import json
import time
from typing import Callable

from ..context.bindings import ObservationBinder, read_rules
from ..context.builder import ContextBuilder
from ..context.consultation import Consultation, ContextConsultation, Limits, Mediator, decision
from ..context.contracts import Snapshot
from ..context.correlation import Correlator, evidence
from ..context.skill_selection import Skill, SkillSelector
from ..observation.collector import Collector
from ..observation.evidence import _number
from ..observation.metrics import MetricObservation, _require
from ..reasoning.consult import Consultant
from ..reasoning.context import TurnContext
from ..reasoning.context_reasoner import ContextRegistry
from ..reasoning.planner import Review
from ..reasoning.policies import Registry
from ..reasoning.reasoner import NoAdvice
from ..retrieval.memory import Exact, Namespace

VERSION = 1
NAME = "context"    # of the adviser in the configuration of the loop
SHOWN = 32
RULE = {"provider": {"name": "deterministic"}}
_LIMITS = {f.name for f in fields(Limits)}


_SkillFactory = Callable[[SkillSelector, Callable[[], Snapshot | None]], Consultant]
_Readings = tuple[MetricObservation, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class _ReviewConfig:
    """Decoded once. The session builds the advisers only when the loop joins it."""

    views: ContextBuilder
    correlator: Correlator | None
    policies: tuple[str, ...]
    selector: SkillSelector | None
    skills: dict[str, tuple[Skill, _SkillFactory]]
    partial: bool
    changed: Callable[[_Readings, _Readings], bool]
    request: tuple[str, ...]
    reasoning: dict
    actions: tuple    # of Action
    feedback: dict | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class _SessionOptions:
    wait: float
    providers: Callable[[ContextRegistry], None] | None
    records: Callable[[], list] = list    # of the tool calls since the last time
    prepare: Callable | None = None    # awaited with the review before the question


@dataclass(frozen=True, slots=True)
class _PendingReview:
    """The loop passes the original review back to observe, even when advice failed."""

    review: Review
    reason: str
    consultation: Consultation | None = None


class _Current:
    """The collector that a binder has now. It is another one whenever the network has changed.

    So one session, with its budget, lasts as long as the service.
    """

    def __init__(self, binder, sources, empty):
        self._binder, self._empty, self.sources = binder, empty, sources

    @property
    def _now(self):
        return self._binder.collector or self._empty

    @property
    def shown(self):
        return self._now.shown

    def current(self, observation_id):
        return self._now.current(observation_id)

    async def refresh(self, *args, **options):
        await self._now.refresh(*args, **options)


class ContextReviews:
    """One session. The loop calls it as its adviser, then observe() with the finished review.

    parts is the decoded configuration, and join() completes it with what belongs to the loop.
    """

    def __init__(self, parts, book, context, binder, reader, *, every, limits, options, clock):
        # Direct callers can still supply the original decoded mappings.
        self._config = parts if isinstance(parts, _ReviewConfig) else _ReviewConfig(**parts)
        self._options = options if isinstance(options, _SessionOptions) else _SessionOptions(**options)
        self._book, self._context, self._binder = book, context, binder
        self._reader, self._every, self._limits, self._clock = reader, every, limits, clock
        self._state, self._open = "ready", {}
        self._pending: _PendingReview | None = None
        self.journal = self.feedback = self._consultation = None

    def join(self, journal=None, confirm=None):
        """Build one session once the loop supplies its journal and action desk."""
        _require(self._consultation is None, "a session is built once")
        self.journal = journal
        memory = self._history(journal)
        config = self._config
        turns = TurnContext(self._book, self._context, self._reader, config.views, clock=self._clock,
                            correlator=config.correlator, policies=config.policies, selector=config.selector,
                            memory=memory, partial=config.partial, wait=self._options.wait, changed=config.changed)
        self._session = self._build_session(turns)
        mediator = self._mediator(turns)
        self._consultation = ContextConsultation(self._session, mediator, limits=self._limits)
        self._planner = self._handoff = None
        if config.actions:
            from ..context.action_handoff import ActionHandoff
            from ..context.action_planning import ActionPlanner
            self._planner = ActionPlanner(turns, config.actions, clock=self._clock)
            self._handoff = ActionHandoff(self._planner, confirm or (lambda key: None))

    def _history(self, journal):
        """Open feedback if configured. Only history makes it available to later turns."""
        if self._config.feedback is None:
            return None
        from ..context.feedback import ContextFeedback
        from ..context.storage import open_feedback
        options = dict(self._config.feedback)
        path, history = options.pop("path", None), options.pop("history", False)
        _require(options.keys() <= {"episodes", "keep"} and type(history) is bool, "invalid feedback")
        _require(journal is not None, "feedback needs the journal of the loop")
        clock = self._clock
        self.feedback = ContextFeedback(self._context.environment, journal, path and open_feedback(path),
                                        clock=clock, **options)
        if not history:
            return None
        space = Namespace(NAME, *self._context.environment)
        return Exact(space, self.feedback.references(self._book, space, self._found),
                     lambda: datetime.fromtimestamp(clock(), timezone.utc))

    def _build_session(self, turns):
        registry = ContextRegistry(turns)
        if self._options.providers:
            self._options.providers(registry)
        return registry.build(self._config.reasoning, self._book, clock=self._clock)

    def _mediator(self, turns):
        skills = {name: make(SkillSelector((declared,)), self._found)
                  for name, (declared, make) in self._config.skills.items()}
        return Mediator(turns, lambda: self._binder.bindings, sources=self._config.request,
                        skills=skills, clock=self._clock, wait=self._options.wait)

    def _found(self):
        return self._context.snapshot(self._config.partial)

    # Reading

    async def run(self):
        """Keep the readings in step with the context until cancelled."""
        try:
            while True:
                try:
                    await self._binder.update()
                    self._state = "ready" if self._binder.collector else "waiting"
                except (OSError, ValueError):    # for example an origin that the loop does not read
                    self._state = "failed"
                await self._reader.refresh()
                await asyncio.sleep(self._every)
        finally:
            self._state = "stopped"
            self._session.close()
            await self._binder.close()

    # As the adviser of the loop

    async def __call__(self, review):
        self._pending = _PendingReview(review, "unanswered")
        self._options.records()    # those of a review that was cut off
        if self._found() is None:
            return self._end(review, "no-context")
        own = self._own(review)
        if own is None:    # the loop can be the first to see something new
            await self._reader.refresh()
            own = self._own(review)
        if own is None:
            return self._end(review, "no-evidence")
        if self._options.prepare:
            await self._options.prepare(own)
        found = await self._consultation(own)
        self._pending = _PendingReview(review, found.reason, found)
        return decision(found)

    def _end(self, review, reason):
        self._pending = _PendingReview(review, reason)
        raise NoAdvice(reason)

    def _own(self, review):
        """Return the review with the readings of this part, or None if one of them is missing here."""
        resource, = {r.resource for r in review.readings}
        mine = {(r.metric, r.unit): r for r in evidence(self._reader) if r.raw and r.resource == resource}
        wanted = [(r.metric, r.unit) for r in review.readings]
        if not mine.keys() >= set(wanted):
            return None
        return replace(review, readings=tuple(mine[key] for key in dict.fromkeys(wanted)))

    # Afterwards

    def answer(self, review):
        """Return the checked response to a review that observe() has not taken yet, or None."""
        pending = self._pending
        found = pending.consultation if pending and pending.review is review else None
        return found.advice.response if found and found.advice else None

    def observe(self, review, run=None, request=None):
        """Return what belongs to a finished review, for display and for the log.

        run is its ID in the journal and request what the desk offered. Only the first result has
        words of the provider.
        """
        # Consume the single result before any reporting callback, even on a mismatch.
        pending, self._pending = self._pending, None
        if pending is None or pending.review is not review:
            return ({"reason": "unanswered"},) * 2
        found, reason = pending.consultation, pending.reason
        shown, line = {"reason": reason}, {"reason": reason}
        used = self._options.records()
        if used:
            shown["tools"] = used
            line["tools"] = [{name: row[name] for name in ("tool", "status", "reason")} for row in used]
        if found is None:
            return shown, line
        shown["rounds"] = [{"provider": r.provider, "decision": r.decision,
                            "requests": [list(item) for item in r.requests]} for r in found.rounds]
        advice = found.advice
        if advice is None:
            return shown, line
        response = advice.response
        shown["answer"] = self._answer(response, advice.prepared.view.refs, advice.tried)
        line["decision"] = response.decision
        rows = self._handoff.report(advice, request, self._others()) if self._handoff else ()
        if rows:
            shown["recommendations"] = [json.loads(row.encode()) for row in rows]
            line["recommendations"] = [{"id": r.recommendation.id, "status": r.recommendation.status,
                                        "reason": r.reason} for r in rows]
            self._keep(rows)
        if self.feedback and run:
            shown["noted"] = line["noted"] = self._note(run, advice, [r.recommendation for r in rows])
        return shown, line

    @staticmethod
    def _answer(response, references, tried):
        """Only the inspection response may contain the provider's words."""
        refs = dict(references)
        return {"decision": response.decision, "uncertainty": response.uncertainty,
                "generation": response.generation, "rationale": response.rationale,
                "cited": [refs[key] for key in response.cites if key in refs],
                "tried": [list(item) for item in tried]}

    def _others(self):
        return tuple(self._open.values())

    def _keep(self, rows):
        now = self._clock()
        self._open = {key: row for key, row in self._open.items() if now < row.valid_until}
        for row in (r.recommendation for r in rows):
            if row.status == "linked":
                while len(self._open) >= SHOWN:
                    del self._open[next(iter(self._open))]
                self._open[row.id] = row

    def _note(self, run, advice, rows):
        chosen = next((r for r in rows if r.status == "linked"), rows[0] if rows else None)
        try:
            return self.feedback.note(run, advice, self._found(), chosen)
        except (OSError, ValueError):
            return "failed"

    def status(self):
        """Describe this part. open lists linked recommendations and why one no longer stands."""
        now = self._clock()
        doc = {"state": self._state, "bound": len(self._binder.bindings),
               "unbound": [{"source": u.source_id, "metric": u.metric, "node": u.node, "reason": u.reason}
                           for u in self._binder.plan.unbound[:SHOWN]],
               "consultation": self._consultation.status(),
               "open": [{"id": row.id, "goal": row.goal, "reason": self._planner.objection(row)}
                        for row in self._open.values() if now < row.valid_until]}
        if self.feedback:
            try:
                doc["feedback"] = {"available": True, **self.feedback.status()}
            except (OSError, ValueError):
                doc["feedback"] = {"available": False}
        return doc


def configure(document, loop, book, context, *, clock=time.time, providers=None, skills=None, make=None):
    """Build a session from decoded trusted configuration. loop is the one of the review loop.

    Reviewed code may pass more. providers adds providers to a ContextRegistry. skills maps the
    name of a skill to a factory that takes a selector and a function for the current context, and
    returns a consultant. make builds an observation source. By default it reads only the
    controllers that the loop reads too.
    """
    needed = {"version", "rules", "views"}
    _require(type(document) is dict and needed <= document.keys() <= needed | {
                 "partial", "correlations", "skills", "request", "reasoning", "limits", "actions", "feedback"}
             and type(document["version"]) is int and document["version"] == VERSION,
             "invalid configuration of the context reviews")
    try:
        _require(loop.get("adviser") == NAME, "the loop does not ask this adviser")
        _require(tuple(loop["environment"][k] for k in ("type", "id")) == context.environment, "another environment")
        rules = read_rules(json.dumps(document["rules"]))
        _covered(rules, loop["needs"])
        every, wait, limits = _read_limits(document, loop)
        config = _read_config(document, loop, skills)
        if make is None:
            from ..observation.rest import rest_sources
            make = rest_sources({e["options"]["origin"] for e in loop["sources"] if e["type"] == "rest"})
        binder = ObservationBinder(context, rules, make, clock=clock)
        reader = _Current(binder, tuple(r.source_id for r in rules), Collector(*context.environment, (), clock))
        return ContextReviews(config, book, context, binder, reader, every=every, limits=limits, clock=clock,
                              options=_SessionOptions(wait=wait, providers=providers))
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("invalid configuration of the context reviews") from exc


def _read_limits(document, loop):
    limits = dict(document.get("limits", {}).items())
    every, wait = limits.pop("every", 1), limits.pop("wait", 2)
    _require(_number(every) and 0.05 <= every <= 60 and limits.keys() <= _LIMITS, "invalid limits")
    limits = Limits(**limits)
    _require(limits.seconds < loop.get("limits", {}).get("timeout", 1), "the loop would not wait for an answer")
    return every, wait, limits


def _read_config(document, loop, skills):
    partial, request = document.get("partial", False), document.get("request", [])
    _require(type(partial) is bool and type(request) is list, "invalid option")
    correlator, policies = None, ()
    if "correlations" in document:
        correlator = Correlator.read(json.dumps(document["correlations"]))
        policies = tuple(p["name"] for p in document["correlations"]["policies"])
    selector, chosen = None, {}
    if "skills" in document:
        selector = SkillSelector.read(json.dumps(document["skills"]))
        known = skills or {}
        _require(all(s.skill in known for s in selector.skills), "no code for this skill")
        chosen = {s.skill: (s, known[s.skill]) for s in selector.skills}
    actions = ()
    if "actions" in document:
        from ..context.action_planning import read_actions
        actions = read_actions(json.dumps(document["actions"]))
    # The same policy decides whether a newer sample ends a turn and starts a review.
    trigger = Registry().build({"version": 1, **loop.get("policies", {})}).trigger
    return _ReviewConfig(
        views=ContextBuilder.read(json.dumps(document["views"])),
        correlator=correlator, policies=policies, selector=selector, skills=chosen,
        partial=partial, changed=trigger.watch().changed, request=tuple(request),
        reasoning=document.get("reasoning", RULE),
        actions=actions,
        feedback=dict(document["feedback"].items()) if "feedback" in document else None,
    )


def _covered(rules, needs):
    """Check that a rule covers every need. A goal must name the reference of its node."""
    for need in needs:
        rule = next((r for r in rules if need["resource"].startswith(r.prefix)), None)
        _require(rule and rule.prefix == f"node:{rule.controller}:", "a goal must name a node of the context")
        wanted = {m["metric"] if type(m) is dict else m for m in need["metrics"]}
        _require(wanted <= {m.key for m in rule.metrics}, "no rule for this metric")
