"""Read-only observations from the controller's REST API. Sends GET to two fixed routes only."""

import time
from urllib.parse import quote

from .evidence import _number
from .metrics import _require
from .transport import PolledSource, Refused, factory

EXPORT = "controller-observations/1"

_ANSWER = {"schema", "instance", "now", "next", "nodes", "observations"}
_NODE_KEYS = {"status", "gap", "refused", "apps"}
_ROW = {"seq", "node", "values", "sent_at", "received_at", "source", "message_id",
        "correlation_id", "stale"}


def _optional(value, check):
    _require(value is None or check(value), "invalid answer")
    return value


class RESTObservationSource(PolledSource):
    """Reads the latest declared measurements from one configured controller.

    The controller's `sent_at` becomes `measured_at` only if the declaration sets
    trusted_time, which accepts the node's send time as the time of the sample.
    Values that lack a time or an identity, and all values of the older route, are
    reported as absent.
    """

    OPTIONS = frozenset({"legacy"})

    def __init__(self, source, options, clock=time.time, *, token=None):
        super().__init__(source, options, clock, token=token)
        self._legacy = options.get("legacy", False)
        _require(type(self._legacy) is bool, "invalid legacy option")

    async def _ask(self, app, nodes, max_age):
        name = None if app is None else quote(app, safe="")
        path = "/observations?" + (f"app={name}&" if name else "") + f"max_age={max_age:g}"
        try:
            return "read", self._export(app, await self._transport.request(path))
        except Refused as exc:
            if str(exc) != "not-offered" or not self._legacy or app is None:
                raise
        return "legacy", self._old(app, await self._transport.request(f"/apps/{name}/measurements"))

    def _export(self, app, doc):
        _require(set(doc) == _ANSWER and doc["schema"] == EXPORT
                 and type(doc["observations"]) is list, "invalid answer")
        found = {}
        for node, item in doc["nodes"].items():
            _require(set(item) == _NODE_KEYS and (app is None or set(item["apps"]) == {app}),
                     "invalid node")
            reads = [scope["measurements"] for scope in item["apps"].values()]
            _require(all(r == "all" or type(r) is list for r in reads), "invalid node")
            found[node] = None, None if "all" in reads else {f for r in reads for f in r}
        for row in doc["observations"]:
            _require(set(row) == _ROW and type(row["node"]) is int and type(row["seq"]) is int
                     and row["seq"] > 0 and type(row["values"]) is dict
                     and type(row["stale"]) is bool, "invalid observation")
            node = str(row["node"])
            _require(found[node][0] is None, "repeated node")
            source = _optional(row["source"], lambda value: value == node)
            sent = _optional(row["sent_at"], _number)
            message = _optional(row["message_id"], lambda value: type(value) is str and value)
            found[node] = {"values": row["values"], "time": sent, "stale": row["stale"],
                           "identity": None if source is None else message}, found[node][1]
        return found

    def _old(self, app, doc):
        _require(set(doc) == {"app", "measurements"} and doc["app"] == app, "invalid answer")
        found = {}
        for node, values in doc["measurements"].items():
            _optional(values, lambda value: type(value) is dict)
            found[node] = None if values is None else {"values": values}, set(values or ())
        return found


def rest_sources(origins, tokens=()):
    """Return a registry factory limited to these origins and named token providers."""
    return factory(RESTObservationSource, origins, tokens)
