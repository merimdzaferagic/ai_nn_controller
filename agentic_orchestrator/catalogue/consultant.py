"""Lets a review loop consult listed skill packages. For trusted embedding code only."""

import asyncio
from math import ceil
from threading import Event, Lock
import time

from ..context.skill_selection import SkillSelector
from ..observation.metrics import _require, to_evidence
from ..reasoning.consult import Abstain, Consultant
from .skill_catalogue import Catalogue


class SkillConsultant(Consultant):
    """Runs the registered handler of one exact package on one metric of a review.

    The catalogue checks the file, its digest, scope, handler and reference cases again on
    every call. Its text is not repeated in the note.
    """

    kind = "skill"

    def __init__(self, catalogue, id, version, scope, *, metric, provenance):
        _require(type(catalogue) is Catalogue, "expected a catalogue")
        self._catalogue, self._key = catalogue, (id, version, scope)
        self._metric, self._provenance = metric, provenance

    def describe(self):
        id, version, scope = self._key
        return {"kind": self.kind, "skill": id, "version": version, "scope": scope}

    async def consult(self, review, now, deadline):
        found = [r for r in review.readings if r.metric == self._metric]
        if not found:
            raise Abstain("missing-input")
        try:
            evidence = tuple(to_evidence(r, provenance=self._provenance) for r in found)
        except ValueError:
            raise Abstain("unsuitable-evidence") from None
        # Reading a file can block, and the catalogue counts whole seconds.
        try:
            report = await asyncio.to_thread(
                self._catalogue.run, *self._key, evidence, now=ceil(now))
        except ValueError:
            raise Abstain("refused") from None
        if report.status != "verified":
            raise Abstain("failed-reference")
        identity = report.identity
        return {**self.describe(), "digest": identity.content, "handler": identity.handler,
                "evidence": list(report.sources), "outputs": [dict(o) for o in report.outputs],
                "reference_cases": report.checks[1], "approval": report.approval}


class ContextSkillConsultant(Consultant):
    """Runs the approved skills whose declared needs the current context and evidence meet.

    context returns the current snapshot or None, for example NetworkContextService.snapshot.
    A match only narrows the choice. The catalogue still checks the file, digest, scope, handler,
    reference cases and approval. Use a catalogue of its own for each consultant.
    """

    kind = "context-skills"

    def __init__(self, catalogue, selector, context, *, provenance, clock=time.time):
        _require(type(catalogue) is Catalogue and type(selector) is SkillSelector and callable(context),
                 "expected a catalogue, a selector and a context")
        self._catalogue, self._selector, self._context = catalogue, selector, context
        self._provenance, self._clock, self._lock = provenance, clock, Lock()

    def describe(self):
        return {"kind": self.kind, "skills": [f"{s.skill}@{s.version}" for s in self._selector.skills]}

    async def consult(self, review, now, deadline):
        context = self._context()
        matches = self._selector.select(review.readings, context, self._clock())
        reasons = {m.skill: m.reason for m in matches if m.reason}
        outcomes, stop = {}, Event()
        chosen = [m for m in matches if not m.reason]
        if chosen:
            try:
                found = await asyncio.to_thread(self._run, chosen, review.readings, stop)
            finally:
                stop.set()    # a thread cannot be cancelled, so it starts no further skill
            again = {_basis(m) for m in self._selector.select(
                review.readings, self._context(), self._clock())}
            for match in chosen:
                result = found[match.skill]
                if type(result) is dict and _basis(match) not in again:
                    result = "context-changed"
                (outcomes if type(result) is dict else reasons)[match.skill] = result
        if not outcomes:
            raise Abstain(min(reasons.values()) if len(set(reasons.values())) == 1 else "no-suitable-skill")
        return {"kind": self.kind, "context": {"generation": context.generation, "digest": context.digest},
                "outcomes": [outcomes[name] for name in sorted(outcomes)],
                "abstained": dict(sorted(reasons.items()))}

    def _run(self, matches, readings, stop):
        """Return an outcome or a reason for each skill. An earlier call may still be running."""
        if not self._lock.acquire(blocking=False):
            return {m.skill: "busy" for m in matches}
        try:
            return {m.skill: "stopped" if stop.is_set() else self._one(m, readings) for m in matches}
        finally:
            self._lock.release()

    def _one(self, match, readings):
        key = match.skill, match.version, match.scope
        try:
            package = self._catalogue.select(*key, now=ceil(self._clock()))
            meta = package.metadata
            if (package.identity.content, meta.handler, {f.name for f in meta.output}) != (
                    match.digest, match.handler, set(match.outputs)):
                return "another-package"
            if self._catalogue.guidance(*key, now=ceil(self._clock())) is None:
                return "not-approved"
        except ValueError:
            return "refused"
        try:
            evidence = tuple(to_evidence(r, provenance=self._provenance) for r in readings
                             if r.observation_id in match.evidence)
        except ValueError:
            return "unsuitable-evidence"
        try:
            report = self._catalogue.run(*key, evidence, now=ceil(self._clock()))
        except ValueError:
            return "refused"
        if report.status != "verified":
            return "failed-reference"
        if report.guidance is None or report.identity != package.identity:
            return "not-approved"
        return {"skill": match.skill, "version": match.version, "scope": match.scope,
                "digest": match.digest, "handler": match.handler, "node": match.node,
                "domain": match.domain, "capabilities": list(match.capabilities),
                "evidence": list(report.sources), "outputs": [dict(o) for o in report.guidance],
                "reference_cases": report.checks[1], "approval": report.approval,
                "valid_until": match.valid_until}


def _basis(match):
    """Return what a match rests on, but not until when."""
    return match.skill, match.reason, match.domain, match.capabilities, match.evidence
