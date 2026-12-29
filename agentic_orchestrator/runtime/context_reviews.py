"""Lets the optional review loop ask with the network context, and adds what came of it to a result.

The loop stays as it is. It keeps its own sources, reviewer, journal and actions, and asks this
part like any other adviser. This part reads the same controllers again for the context, asks one
provider, and compares a plan with reviewed actions. Whatever fails here ends in no advice.
Nothing here can approve or send anything.
"""

import asyncio
from dataclasses import fields, replace
from datetime import datetime, timezone
import json
import time

from ..context.action_handoff import ActionHandoff
from ..context.action_planning import ActionPlanner, read_actions
from ..context.bindings import ObservationBinder, read_rules
from ..context.builder import ContextBuilder
from ..context.consultation import ContextConsultation, Limits, Mediator, decision
from ..context.correlation import Correlator, evidence
from ..context.feedback import ContextFeedback
from ..context.skill_selection import SkillSelector
from ..context.storage import open_feedback
from ..observation.collector import Collector
from ..observation.evidence import _number
from ..observation.metrics import _require
from ..observation.rest import rest_sources
from ..reasoning.context import TurnContext
from ..reasoning.context_reasoner import ContextRegistry
from ..reasoning.policies import Registry
from ..reasoning.reasoner import NoAdvice
from ..retrieval.memory import Exact, Namespace

VERSION = 1
NAME = "context"    # of the adviser in the configuration of the loop
SHOWN = 32
RULE = {"provider": {"name": "deterministic"}}
_LIMITS = {f.name for f in fields(Limits)}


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
        self._parts, self._book, self._context, self._binder = parts, book, context, binder
        self._reader, self._every, self._limits, self._clock = reader, every, limits, clock
        self._options = options
        self._state, self._last, self._open = "ready", None, {}
        self.journal = self.feedback = self._consultation = None

    def join(self, journal=None, confirm=None):
        """Take the journal and the desk of the loop, if it has them, and build the session."""
        parts, clock = self._parts, self._clock
        _require(self._consultation is None, "a session is built once")
        self.journal, memory = journal, None
        if "feedback" in parts:
            options = dict(parts["feedback"])
            path, history = options.pop("path", None), options.pop("history", False)
            _require(options.keys() <= {"episodes", "keep"} and type(history) is bool, "invalid feedback")
            _require(journal is not None, "feedback needs the journal of the loop")
            self.feedback = ContextFeedback(self._context.environment, journal, path and open_feedback(path),
                                            clock=clock, **options)
            if history:
                space = Namespace(NAME, *self._context.environment)
                memory = Exact(space, self.feedback.references(self._book, space, self._found),
                               lambda: datetime.fromtimestamp(clock(), timezone.utc))
        turns = TurnContext(self._book, self._context, self._reader, parts["views"], clock=clock,
                            correlator=parts["correlator"], policies=parts["policies"],
                            selector=parts["selector"], memory=memory, partial=parts["partial"],
                            wait=self._options["wait"], changed=parts["changed"])
        registry = ContextRegistry(turns)
        if self._options["providers"]:
            self._options["providers"](registry)
        self._session = registry.build(parts["reasoning"], self._book, clock=clock)
        skills = {name: make(SkillSelector((declared,)), self._found)
                  for name, (declared, make) in parts["skills"].items()}
        mediator = Mediator(turns, lambda: self._binder.bindings, sources=parts["request"],
                            skills=skills, clock=clock, wait=self._options["wait"])
        self._consultation = ContextConsultation(self._session, mediator, limits=self._limits)
        self._planner = self._handoff = None
        if parts["actions"]:
            self._planner = ActionPlanner(turns, parts["actions"], clock=clock)
            self._handoff = ActionHandoff(self._planner, confirm or (lambda key: None))

    def _found(self):
        return self._context.snapshot(self._parts["partial"])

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
        self._last = review, None, "unanswered"
        if self._found() is None:
            return self._end(review, "no-context")
        own = self._own(review)
        if own is None:    # the loop can be the first to see something new
            await self._reader.refresh()
            own = self._own(review)
        if own is None:
            return self._end(review, "no-evidence")
        found = await self._consultation(own)
        self._last = review, found, found.reason
        return decision(found)

    def _end(self, review, reason):
        self._last = review, None, reason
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

    def observe(self, review, run=None, request=None):
        """Return what belongs to a finished review, for display and for the log.

        run is its ID in the journal and request what the desk offered. Only the first result has
        words of the provider.
        """
        last, self._last = self._last, None
        if last is None or last[0] is not review:
            return ({"reason": "unanswered"},) * 2
        _, found, reason = last
        shown, line = {"reason": reason}, {"reason": reason}
        if found is None:
            return shown, line
        shown["rounds"] = [{"provider": r.provider, "decision": r.decision,
                            "requests": [list(item) for item in r.requests]} for r in found.rounds]
        advice = found.advice
        if advice is None:
            return shown, line
        response = advice.response
        refs = dict(advice.prepared.view.refs)
        shown["answer"] = {"decision": response.decision, "uncertainty": response.uncertainty,
                           "generation": response.generation, "rationale": response.rationale,
                           "cited": [refs[key] for key in response.cites if key in refs],
                           "tried": [list(item) for item in advice.tried]}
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
        limits = dict(document.get("limits", {}).items())
        every, wait = limits.pop("every", 1), limits.pop("wait", 2)
        _require(_number(every) and 0.05 <= every <= 60 and limits.keys() <= _LIMITS, "invalid limits")
        limits = Limits(**limits)
        _require(limits.seconds < loop.get("limits", {}).get("timeout", 1), "the loop would not wait for an answer")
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
        # The same policy decides whether a newer sample ends a turn and starts a review.
        trigger = Registry().build({"version": 1, **loop.get("policies", {})}).trigger
        parts = {"views": ContextBuilder.read(json.dumps(document["views"])), "correlator": correlator,
                 "policies": policies, "selector": selector, "skills": chosen, "partial": partial,
                 "changed": trigger.watch().changed, "request": tuple(request),
                 "reasoning": document.get("reasoning", RULE),
                 "actions": read_actions(json.dumps(document["actions"])) if "actions" in document else ()}
        if "feedback" in document:
            parts["feedback"] = dict(document["feedback"].items())
        if make is None:
            make = rest_sources({e["options"]["origin"] for e in loop["sources"] if e["type"] == "rest"})
        binder = ObservationBinder(context, rules, make, clock=clock)
        reader = _Current(binder, tuple(r.source_id for r in rules), Collector(*context.environment, (), clock))
        return ContextReviews(parts, book, context, binder, reader, every=every, limits=limits, clock=clock,
                              options={"wait": wait, "providers": providers})
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("invalid configuration of the context reviews") from exc


def _covered(rules, needs):
    """Check that a rule covers every need. A goal must name the reference of its node."""
    for need in needs:
        rule = next((r for r in rules if need["resource"].startswith(r.prefix)), None)
        _require(rule and rule.prefix == f"node:{rule.controller}:", "a goal must name a node of the context")
        wanted = {m["metric"] if type(m) is dict else m for m in need["metrics"]}
        _require(wanted <= {m.key for m in rule.metrics}, "no rule for this metric")
