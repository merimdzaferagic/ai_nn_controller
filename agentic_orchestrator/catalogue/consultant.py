"""Lets a review loop consult one listed skill package. For trusted embedding code only."""

import asyncio
from math import ceil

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
