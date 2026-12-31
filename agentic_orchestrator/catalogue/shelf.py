"""Offers the approved packages of a Markdown catalogue to an experiment. For trusted embedding code only.

    Extensions(skills={"packages": lambda settings: CatalogueShelf(book, allowed)})
"""

from dataclasses import replace
from math import ceil
from threading import Lock
import time

from ..observation.evidence import MAX_AGE
from ..observation.metrics import _require, to_evidence
from ..reasoning.guidance import Refused, Shelf, Skill
from .skill_catalogue import Allowed, Catalogue


class CatalogueShelf(Shelf):
    """Opens the packages in allowed while the catalogue holds an approval for them.

    The caller approves them as before, for at most an hour each time. The catalogue checks the
    file, its digest, scope, handler and reference cases again at every use, so a changed one is
    refused. Nobody else may use this catalogue at the same time.
    """

    def __init__(self, catalogue, allowed, *, clock=time.time):
        _require(type(catalogue) is Catalogue and all(type(item) is Allowed for item in allowed), "expected a catalogue and its packages")
        self._catalogue, self._clock, self._lock = catalogue, clock, Lock()
        self._keys = {item.id: (item.id, item.version, item.scope) for item in allowed}

    def _call(self, method, name, *more):
        with self._lock:
            try:
                return method(*self._keys[name], *more, now=ceil(self._clock()))
            except ValueError:
                raise Refused("refused") from None

    def open(self, name, environment, resource, now):
        if name not in self._keys:
            raise Refused("not-approved")
        if self._keys[name][2] != f"{environment}/{resource}":
            raise Refused("another-scope")
        package = self._call(self._catalogue.guidance, name)
        if package is None:
            raise Refused("not-approved")
        return Skill(name, package.metadata.version, package.identity.content, package.text)

    def compute(self, skill, readings, now):
        package = self._call(self._catalogue.select, skill.name)
        if package.metadata.handler is None:
            return ()
        try:    # the package format knows only a gain, and only for a short time
            evidence = tuple(to_evidence(replace(r, valid_until=min(r.valid_until, r.measured_at + MAX_AGE)), provenance=package.metadata.provenance)
                             for r in readings if r.metric in {f.name for f in package.metadata.input})
        except ValueError:
            raise Refused("unsuitable-evidence") from None
        report = self._call(self._catalogue.run, skill.name, evidence)
        if report.guidance is None or report.identity.content != skill.digest:
            raise Refused("not-approved" if report.status == "verified" else "failed-reference")
        return tuple(dict(row) for row in report.guidance)
