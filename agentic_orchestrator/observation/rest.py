"""Read-only observations from the controller's REST API. Sends GET to two fixed routes only."""

import asyncio
import hashlib
import re
import time
from urllib.parse import quote

from ..goal_lifecycle.goals import _identifier
from .evidence import _number
from .metrics import MetricObservation, NoSample, _require, load
from .sources import Health

EXPORT = "controller-observations/1"
MAX_BODY = 1 << 20
MAX_HEADER = 32768
MAX_TIMEOUT = 30

_ORIGIN = re.compile(r"(https?)://([A-Za-z0-9][A-Za-z0-9._-]{0,252})(?::([0-9]{1,5}))?")
_NODE = re.compile(r"0|[1-9][0-9]{0,9}")
_TOKEN = re.compile(r"[!-~]{1,4096}")
_STATUS = re.compile(rb"HTTP/1\.[01] ([0-9]{3})(?: .*)?")
_LOOPBACK = "127.0.0.1", "localhost"
_ANSWER = {"schema", "instance", "now", "next", "nodes", "observations"}
_NODE_KEYS = {"status", "gap", "refused", "apps"}
_ROW = {"seq", "node", "values", "sent_at", "received_at", "source", "message_id",
        "correlation_id", "stale"}


class _Refused(Exception):
    """The request had an answer or a condition that a retry cannot improve."""


def _origin(value):
    match = _ORIGIN.fullmatch(value) if type(value) is str else None
    _require(match and (match[3] is None or 0 < int(match[3]) < 65536), "invalid origin")
    return match[1], match[2], int(match[3] or (443 if match[1] == "https" else 80))


def _optional(value, check):
    _require(value is None or check(value), "invalid answer")
    return value


class RESTObservationSource:
    """Reads the latest declared measurements from one configured controller.

    The controller's `sent_at` becomes `measured_at` only if the declaration sets
    trusted_time, which accepts the node's send time as the time of the sample.
    Poll time is never used as measurement time. Values that lack a time or an
    identity, and all values of the older route, are reported as absent.
    """

    def __init__(self, source, options, clock=time.time, *, token=None):
        _require(type(options) is dict and {"origin", "fields"} <= set(options)
                 <= {"origin", "fields", "timeout", "legacy"}, "invalid REST options")
        self._scheme, self._host, self._port = _origin(options["origin"])
        self._authority = options["origin"].split("://")[1]
        fields = options["fields"]
        _require(type(fields) is dict and set(fields) == {m.key for m in source.metrics}
                 and all(type(f) is str and 0 < len(f) <= 256 for f in fields.values())
                 and len(set(fields.values())) == len(fields), "map each metric to its own field")
        self._timeout, self._legacy = options.get("timeout", 5), options.get("legacy", False)
        _require(_number(self._timeout) and 0 < self._timeout <= MAX_TIMEOUT
                 and type(self._legacy) is bool, "invalid REST options")
        places = {(p.app, p.node) for p in source.resources}
        _require(len(places) == len(source.resources)
                 and all(_NODE.fullmatch(node) for _, node in places),
                 "resources need distinct numeric nodes")
        _require(not any(m.labels for m in source.metrics), "labels are not available over REST")
        _require(token is None or self._scheme == "https" or self._host in _LOOPBACK,
                 "a token needs https or loopback")
        self.source = source
        self._fields = dict(fields)
        self._clock = clock
        self._token = token
        self._active = None
        self._closed = False
        self._state = "unknown", "not-read", clock()

    # Requests

    def _headers(self):
        lines = [f"Host: {self._authority}", "Accept: application/json", "Connection: close"]
        if self._token:
            try:
                token = self._token()
            except Exception:
                token = None
            if type(token) is not str or not _TOKEN.fullmatch(token):
                raise _Refused("credentials")
            lines.append(f"Authorization: Bearer {token}")
        return lines

    async def _exchange(self, path):
        lines = [f"GET {path} HTTP/1.1", *self._headers()]
        reader, writer = await asyncio.open_connection(
            self._host, self._port, limit=MAX_HEADER, ssl=self._scheme == "https" or None)
        try:
            writer.write("\r\n".join([*lines, "", ""]).encode())
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            first, *rest = head[:-4].split(b"\r\n")
            status = _STATUS.fullmatch(first)
            _require(status, "invalid status line")
            code = int(status[1])
            if code != 200:
                raise _Refused({401: "refused", 403: "refused", 404: "not-offered",
                                405: "not-offered"}.get(code, "redirect" if 300 <= code < 400
                                                        else "status"))
            headers = {}
            for line in rest:
                name, colon, value = line.partition(b":")
                name = name.lower()
                _require(colon and name not in headers, "invalid header")
                headers[name] = value.strip()
            size = headers.get(b"content-length", b"")
            _require(headers.get(b"content-type", b"").split(b";")[0] == b"application/json"
                     and not {b"transfer-encoding", b"content-encoding"} & set(headers)
                     and re.fullmatch(rb"[0-9]{1,8}", size) and int(size) <= MAX_BODY,
                     "unsupported body")
            return load(await reader.readexactly(int(size)), MAX_BODY)
        finally:
            writer.close()

    async def _get(self, path):
        for last in (False, True):
            try:
                return await self._exchange(path)
            except (OSError, asyncio.IncompleteReadError):
                if last:
                    raise _Refused("connection") from None
                await asyncio.sleep(0.1)
            except (ValueError, asyncio.LimitOverrunError):
                raise _Refused("invalid") from None

    async def _app(self, app, max_age):
        """Return {node: (row or None, offered fields or None for all)}, and whether it is legacy."""
        name = None if app is None else quote(app, safe="")
        query = f"max_age={max_age:g}"
        try:
            doc = await self._get("/observations?" + (f"app={name}&" if name else "") + query)
            return self._export(app, doc), False
        except _Refused as exc:
            if str(exc) != "not-offered" or not self._legacy or app is None:
                raise
        return self._old(app, await self._get(f"/apps/{name}/measurements")), True

    async def _all(self, apps, max_age):
        answers, end = {}, time.monotonic() + self._timeout
        for app in apps:
            try:
                answers[app] = await asyncio.wait_for(self._app(app, max_age),
                                                      max(0, end - time.monotonic()))
            except _Refused as exc:
                answers[app] = str(exc)
            except TimeoutError:
                answers[app] = "timeout"
            except (AttributeError, KeyError, TypeError, ValueError):
                answers[app] = "invalid"
        return answers

    async def _fetch(self, places, max_age):
        _require(not self._closed, "source is closed")
        apps = sorted({p.app for p in places}, key=lambda app: app or "")
        if self._active:
            return dict.fromkeys(apps, "busy")
        self._active = asyncio.ensure_future(self._all(apps, max_age))
        try:
            answers = await self._active
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():  # the caller's own cancellation, not close()
                raise
            return dict.fromkeys(apps, "closed")
        finally:
            self._active = None
        failed = [a for a in answers.values() if type(a) is str]
        legacy = any(type(a) is tuple and a[1] for a in answers.values())
        self._state = ("unavailable" if failed else "ready",
                       failed[0] if failed else "legacy" if legacy else "read", self._clock())
        return answers

    # Answers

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
            _optional(row["source"], lambda value: value == node)
            _optional(row["sent_at"], _number)
            _optional(row["message_id"], lambda value: type(value) is str and value)
            found[node] = row, found[node][1]
        return found

    def _old(self, app, doc):
        _require(set(doc) == {"app", "measurements"} and doc["app"] == app, "invalid answer")
        found = {}
        for node, values in doc["measurements"].items():
            _optional(values, lambda value: type(value) is dict)
            found[node] = None if values is None else {"values": values}, set(values or ())
        return found

    def _record(self, metric, place, answer, now):
        def absent(status, reason):
            return NoSample(status, self.source.source_id, metric.key, place, reason, now)

        if type(answer) is str:
            return absent("unavailable", answer)
        found, legacy = answer
        if place.node not in found:
            return absent("unavailable", "not-offered")
        row = found[place.node][0]
        if row is None:
            return absent("unknown", "no-sample")
        if self._fields[metric.key] not in row["values"]:
            return absent("unknown", "not-reported")
        if legacy:
            return absent("unknown", "unqualified")
        if not self.source.trusted_time:
            return absent("unknown", "untrusted-time")
        if row["source"] is None or row["message_id"] is None:
            return absent("unknown", "no-identity")
        sent = row["sent_at"]
        if sent is None:
            return absent("unknown", "no-source-time")
        if sent > now:
            return absent("unknown", "future-time")
        if row["stale"] or now >= sent + metric.max_age:
            return absent("stale", "expired")
        # The same sample gets the same ID on every poll, so a ledger refuses a repeat.
        identity = "\0".join((self.source.source_id, place.app or "", place.node, metric.key,
                              row["message_id"]))
        record = MetricObservation(
            hashlib.sha256(identity.encode("utf-8", "surrogatepass")).hexdigest(),
            self.source.source_id, self.source.producer, self.source.environment_type,
            self.source.environment_id, place.node, place.resource, metric.key, metric.unit,
            row["values"][self._fields[metric.key]], sent, now, sent + metric.max_age, place.app)
        try:
            record.conform(self.source, now)
        except ValueError:
            return absent("unknown", "invalid-value")
        return record

    # Interface

    async def discover(self):
        answers = await self._fetch(self.source.resources, max(m.max_age for m in self.source.metrics))
        offered = [answers[p.app][0][p.node][1] for p in self.source.resources
                   if type(answers[p.app]) is tuple and p.node in answers[p.app][0]]
        return tuple(m for m in self.source.metrics
                     if any(o is None or self._fields[m.key] in o for o in offered))

    async def read(self, selection):
        selection.check(self.source)
        metrics = [m for m in self.source.metrics if m.key in (selection.metrics or (m.key,))]
        places = selection.resources or self.source.resources
        answers = await self._fetch(places, max(m.max_age for m in metrics))
        now = self._clock()
        return tuple(self._record(metric, place, answers[place.app], now)
                     for place in places for metric in metrics)

    async def health(self):
        return Health("closed", "closed", self._clock()) if self._closed else Health(*self._state)

    async def close(self):
        self._closed = True
        if self._active:
            self._active.cancel()


def rest_sources(origins, tokens=()):
    """Return a registry factory limited to these origins and named token providers.

    Reviewed code chooses both. A provider is called once per request and returns
    the token. Configuration can only pick from the names given here.
    """
    allowed, tokens = tuple(origins), dict(tokens)
    for origin in allowed:
        _origin(origin)
    for name, provider in tokens.items():
        _identifier(name)
        _require(callable(provider), "invalid token provider")

    def make(source, options, clock=time.time):
        _require(type(options) is dict and options.get("origin") in allowed, "origin is not allowed")
        options, token = dict(options), None
        if "token" in options:
            token = tokens.get(options.pop("token"))
            _require(token, "unknown token")
        return RESTObservationSource(source, options, clock, token=token)

    return make
