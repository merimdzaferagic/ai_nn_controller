"""Read-only observations from the controller's REST API. Sends GET to two fixed routes only."""

import time
from urllib.parse import quote

from .evidence import _number
from .metrics import _require
from .transport import PolledSource, Refused, factory

EXPORT = "controller-observations/1"
PAGE = 15  # The controller can return fewer rows to fit its byte budget.
MIN_INTERVAL, MAX_INTERVAL = 0.1, 60

_ANSWER = {"schema", "instance", "now", "next", "nodes", "observations"}
_NODE_KEYS = {"status", "gap", "refused", "apps"}
_ROW = {"seq", "node", "values", "sent_at", "received_at", "source", "message_id",
        "correlation_id", "stale"}


def _optional(value, check):
    _require(value is None or check(value), "invalid answer")
    return value


class RESTObservationSource(PolledSource):
    """Reads the latest declared measurements from one configured controller.

    The controller knows when a node sent a message, not when it measured. A value is
    therefore unqualified unless the node reports its own acquisition time and identity
    (see PolledSource), or the `sampled_on_send` option states that the nodes measure
    anew for every message. Never set that for a node that repeats cached readings.

    subscribe() follows the export by sequence number. It polls over HTTP and never
    joins the message broker.
    """

    OPTIONS = frozenset({"legacy", "interval", "sampled_on_send"})

    def __init__(self, source, options, clock=time.time, *, token=None):
        super().__init__(source, options, clock, token=token)
        self._legacy = options.get("legacy", False)
        _require(type(self._legacy) is bool, "invalid legacy option")
        self._sampled = options.get("sampled_on_send", False)
        _require(type(self._sampled) is bool and not (self._sampled and self._own),
                 "use sampled_on_send or the node's own time and identity")
        self._interval = options.get("interval", 1)
        _require(_number(self._interval) and MIN_INTERVAL <= self._interval <= MAX_INTERVAL,
                 "invalid interval")

    async def _ask(self, app, nodes, max_age):
        name = None if app is None else quote(app, safe="")
        try:
            return "read", self._export(app, await self._request(app, max_age))
        except Refused as exc:
            if exc.code == 413:
                found = {}
                for node in nodes:
                    doc = await self._request(app, max_age, node=node)
                    found.update(self._export(app, doc))
                return "read", found
            if str(exc) != "not-offered" or not self._legacy or app is None:
                raise
        return "legacy", self._old(app, await self._transport.request(f"/apps/{name}/measurements"))

    async def _request(self, app, max_age, after=None, node=None):
        path = "" if app is None else f"app={quote(app, safe='')}&"
        if node is not None:
            path += f"node={node}&"
        path += f"max_age={max_age:g}"
        if after is not None:
            path += f"&after={after}&limit={PAGE if node is None else 1}"
        doc = await self._transport.request("/observations?" + path)
        if node is not None:
            _require(set(doc["nodes"]) == {node}, "wrong node scope")
        return doc

    def _nodes(self, app, doc):
        """Check the answer and return the fields offered per node, or None for all."""
        _require(set(doc) == _ANSWER and doc["schema"] == EXPORT
                 and type(doc["observations"]) is list, "invalid answer")
        found = {}
        for node, item in doc["nodes"].items():
            _require(set(item) == _NODE_KEYS and (app is None or set(item["apps"]) == {app}),
                     "invalid node")
            reads = [scope["measurements"] for scope in item["apps"].values()]
            _require(all(r == "all" or type(r) is list for r in reads), "invalid node")
            found[node] = None if "all" in reads else {f for r in reads for f in r}
        return found

    def _row(self, row):
        _require(set(row) == _ROW and type(row["node"]) is int and type(row["seq"]) is int
                 and row["seq"] > 0 and type(row["values"]) is dict
                 and type(row["stale"]) is bool, "invalid observation")
        node = str(row["node"])
        source = _optional(row["source"], lambda value: value == node)
        sent = _optional(row["sent_at"], _number)
        message = _optional(row["message_id"], lambda value: type(value) is str and value)
        result = {"values": row["values"], "stale": row["stale"], **self._acquired(row["values"])}
        if self._sampled:
            result |= {"time": sent, "identity": None if source is None else message}
        return node, result

    def _export(self, app, doc):
        found = {node: (None, offered) for node, offered in self._nodes(app, doc).items()}
        for node, row in map(self._row, doc["observations"]):
            _require(found[node][0] is None, "repeated node")
            found[node] = row, found[node][1]
        return found

    def _old(self, app, doc):
        _require(set(doc) == {"app", "measurements"} and doc["app"] == app, "invalid answer")
        found = {}
        for node, values in doc["measurements"].items():
            _optional(values, lambda value: type(value) is dict)
            found[node] = None if values is None else {"values": values}, set(values or ())
        return found

    # Following

    async def _follow(self, app, nodes, max_age, cursor):
        """On overflow keep a separate watermark for each selected node.

        A later node's snapshot can include writes made after the first GET.
        Advancing all nodes to its sequence would silently lose those writes.
        """
        if not isinstance(cursor, dict):
            try:
                return await self._page(app, max_age, cursor)
            except Refused as exc:
                if exc.code != 413:
                    raise
            cursor = dict.fromkeys(nodes, cursor)
        rows, states, positions, more = [], {}, {}, False
        for node in nodes:
            _, (samples, status, position, pending) = await self._page(
                app, max_age, cursor[node], node)
            rows.extend(samples)
            states.update(status)
            positions[node] = position
            more |= pending
        return "read", (rows, states, positions, more)

    async def _page(self, app, max_age, cursor, node=None):
        """Return the page after a cursor (instance, sequence), and the next cursor.

        Another instance means that the controller restarted and counts from one again,
        so the page starts over from the latest samples.
        """
        doc = await self._request(app, max_age, cursor and cursor[1], node)
        restarted = bool(cursor) and doc["instance"] != cursor[0]
        if restarted:
            cursor, doc = None, await self._request(app, max_age, node=node)
        nodes = self._nodes(app, doc)
        rows = [self._row(row) for row in doc["observations"]]
        after, order = cursor[1] if cursor else 0, [row["seq"] for row in doc["observations"]]
        _require(type(doc["instance"]) is str and doc["instance"] and type(doc["next"]) is int
                 and after <= doc["next"] and order == sorted(set(order))
                 and all(after < seq <= doc["next"] for seq in order)
                 and {node for node, _ in rows} <= set(nodes)
                 and all(item["status"] in ("ok", "stale", "none") and type(item["gap"]) is bool
                         for item in doc["nodes"].values()), "invalid page")
        states = {node: "restart" if restarted else "gap" if item["gap"] else item["status"]
                  for node, item in doc["nodes"].items()}
        return "read", (rows, states, (doc["instance"], doc["next"]), len(rows) >= (PAGE if node is None else 1))

    def _events(self, metrics, places, answer, now):
        """Yield the samples of one page, and why a series has none."""
        for place in places:
            for metric in metrics:
                if type(answer) is str:
                    yield self._absent(metric, place, "unavailable", answer, now)
                    continue
                rows, states, _, _ = answer[1]
                state = states.get(place.node, "not-offered")
                if state in ("restart", "gap"):
                    yield self._absent(metric, place, "unknown", state, now)
                for node, row in rows:
                    if node == place.node and self._fields[metric.key] in row["values"]:
                        yield self._record(metric, place, ("read", {node: (row, None)}), now)
                absence = {"none": ("unknown", "no-sample"), "stale": ("stale", "expired"),
                           "not-offered": ("unavailable", "not-offered")}.get(state)
                if absence:
                    yield self._absent(metric, place, *absence, now)

    async def subscribe(self, selection):
        """Yield every kept sample once, in the controller's order for each series.

        An absence is reported when it begins, not on every poll. "gap" means that the
        controller discarded messages before they were read, and "restart" that it began
        a new history. The next page is requested only when the caller asks for more, so
        a slow caller holds at most one page here and sees a gap.
        """
        selection.check(self.source)
        _require(not self._closed, "source is closed")
        metrics = [m for m in self.source.metrics if m.key in (selection.metrics or (m.key,))]
        places = selection.resources or self.source.resources
        cursors, said, failed = {}, {}, {}

        def ask(app, nodes, max_age):
            return self._follow(app, nodes, max_age, cursors.get(app))

        while not self._closed:
            answers = await self._fetch(places, max(m.max_age for m in metrics), ask)
            if self._closed:
                return
            now, more = self._clock(), False
            for app, answer in answers.items():
                if answer in ("busy", failed.get(app)):
                    continue
                outage = type(answer) is str
                failed[app] = answer if outage else None
                if not outage:
                    cursors[app], more = answer[1][2], more or answer[1][3]
                mine = [place for place in places if place.app == app]
                for record in self._events(metrics, mine, answer, now):
                    series, reason = (record.metric, record.place), getattr(record, "reason", None)
                    if outage or reason is None or said.get(series) != reason:
                        said[series] = reason
                        yield record
            if not more:
                await self._pause(self._interval)


def rest_sources(origins, tokens=()):
    """Return a registry factory limited to these origins and named token providers."""
    return factory(RESTObservationSource, origins, tokens)
