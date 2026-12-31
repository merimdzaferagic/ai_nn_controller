"""Says what the configuration states about the nodes and values in scope, wherever they are found.

A person names a field once. Which apps offer it at which nodes comes from the controller, so a
new app needs no new description, and a description of something that is not there has no effect.
"""

import hashlib
import json

from .contracts import MAX_VALIDITY, Meaning
from .semantics import SCHEMA, SemanticCatalogue

REVISION = "1.0.0"


class ScopeCatalogue(SemanticCatalogue):
    """One reviewed profile per controller for its nodes and relations, and one meaning per field.

    controllers have a name, nodes, relations and metrics, as in the configuration file.
    """

    def __init__(self, controllers, environment, domain, start):
        kinds = sorted({r.kind for one in controllers for r in one.relations})
        documents = []
        for one in controllers:
            raw = json.dumps({
                "schema": SCHEMA, "profile": f"scope-{one.name}", "revision": REVISION, "controller": one.name,
                "environment_type": environment[0], "environment_id": environment[1],
                "valid_from": start, "valid_until": start + MAX_VALIDITY,
                "nodes": [{"node": node, "domain": domain} for node in one.nodes],
                "relations": [{"domain": domain, "kind": r.kind, "source": r.source, "target": r.target,
                               "directed": r.directed} for r in one.relations]})
            documents.append((raw, hashlib.sha256(raw.encode()).hexdigest()))
        super().__init__(SemanticCatalogue.build([{"name": domain, "relations": kinds}], documents).profiles)
        self._words = {}
        for one, profile in zip(controllers, self.profiles):
            for metric in one.metrics:
                said = {"domain": domain, "quantity": metric.label, "unit": metric.unit, "purpose": metric.purpose,
                        "time": None if metric.time == "unknown" else "acquired"}
                self._words[one.name, metric.field] = profile.claim, {k: v for k, v in said.items() if v is not None}

    def apply(self, records, now, revoked=()):
        found = super().apply(records, now, revoked)
        more = []
        for row in records["measurements"]:
            claim, said = self._words.get((row.controller, row.name), (None, {}))
            more += [Meaning(row.ref, word, value, claim) for word, value in said.items()]
        return found | {"meanings": (*found["meanings"], *more)}

