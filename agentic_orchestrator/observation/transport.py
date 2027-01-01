"""Bounded JSON over HTTP to one configured controller, shared by the polled sources."""

import asyncio
import hashlib
import json
import re
import time

from ..goal_lifecycle.goals import _identifier
from .evidence import _number
from .metrics import MetricObservation, NoSample, _require, load
from .sources import Health

MAX_BODY = 1 << 20
MAX_HEADER = 32768
MAX_TIMEOUT = 30

_ORIGIN = re.compile(r"(https?)://([A-Za-z0-9][A-Za-z0-9._-]{0,252})(?::([0-9]{1,5}))?")
_NODE = re.compile(r"0|[1-9][0-9]{0,9}")
_TOKEN = re.compile(r"[!-~]{1,4096}")
_STATUS = re.compile(rb"HTTP/1\.[01] ([0-9]{3})(?: .*)?")
_LOOPBACK = "127.0.0.1", "localhost"
_FRAMING = b"content-length", b"content-type", b"content-encoding", b"transfer-encoding"


class Refused(Exception):
    """There is no usable answer. code is the HTTP status, and wait the delay it asked for.

    sent=False means that the request never left.
    """

    def __init__(self, reason, code=None, wait=None, *, sent=True):
        super().__init__(reason)
        self.code, self.wait, self.sent = code, wait, sent


def _origin(value):
    match = _ORIGIN.fullmatch(value) if type(value) is str else None
    _require(match and (match[3] is None or 0 < int(match[3]) < 65536), "invalid origin")
    return match[1], match[2], int(match[3] or (443 if match[1] == "https" else 80))


def _wait(lines):
    """Return a delay in whole seconds from a Retry-After header, if there is one."""
    for line in lines:
        name, _, value = line.partition(b":")
        if name.lower() == b"retry-after" and re.fullmatch(rb"[0-9]{1,6}", value.strip()):
            return int(value)
    return None


async def _chunks(reader, limit):
    """Read a body that is sent in parts. Trailers are ignored with the connection."""
    parts, total = [], 0
    while True:
        line = await reader.readuntil(b"\r\n")
        match = re.fullmatch(rb"([0-9A-Fa-f]{1,8})[ \t]*(?:;[^\r\n]*)?\r\n", line)
        _require(match, "invalid chunk")
        size = int(match[1], 16)
        if not size:
            return b"".join(parts)
        total += size
        _require(total <= limit, "oversized body")
        parts.append(await reader.readexactly(size))
        _require(await reader.readexactly(2) == b"\r\n", "invalid chunk")


class Transport:
    """One connection per request. No redirect, proxy, cookie or compression.

    chunked accepts a body that is sent in parts, which the controller never does.
    """

    def __init__(self, origin, token=None, *, chunked=False):
        self._scheme, self._host, self._port = _origin(origin)
        self._authority = origin.split("://")[1]
        _require(token is None or self._scheme == "https" or self._host in _LOOPBACK,
                 "a token needs https or loopback")
        self._token, self._chunked = token, chunked

    def _headers(self):
        lines = [f"Host: {self._authority}", "Accept: application/json", "Connection: close"]
        if self._token:
            try:
                token = self._token()
            except Exception:
                token = None
            if type(token) is not str or not _TOKEN.fullmatch(token):
                raise Refused("credentials", sent=False)
            lines.append(f"Authorization: Bearer {token}")
        return lines

    async def _connect(self):
        return await asyncio.open_connection(
            self._host, self._port, limit=MAX_HEADER, ssl=self._scheme == "https" or None)

    async def _exchange(self, path, message):
        body = b"" if message is None else json.dumps(message).encode()
        lines = [f"{'GET' if message is None else 'POST'} {path} HTTP/1.1", *self._headers()]
        if message is not None:
            lines += ["Content-Type: application/json", f"Content-Length: {len(body)}"]
        try:
            reader, writer = await self._connect()
        except OSError:
            raise Refused("connection", sent=False) from None
        try:
            writer.write("\r\n".join([*lines, "", ""]).encode() + body)
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            first, *rest = head[:-4].split(b"\r\n")
            status = _STATUS.fullmatch(first)
            _require(status, "invalid status line")
            code = int(status[1])
            if code != 200:
                raise Refused({401: "refused", 403: "refused", 404: "not-offered",
                               405: "not-offered"}.get(code, "redirect" if 300 <= code < 400
                                                       else "status"), code, _wait(rest))
            headers = {}
            for line in rest:
                name, colon, value = line.partition(b":")
                name = name.lower()
                _require(colon and (name not in headers or name not in _FRAMING), "invalid header")
                headers[name] = value.strip()
            size = headers.get(b"content-length", b"")
            _require(headers.get(b"content-type", b"").split(b";")[0] == b"application/json"
                     and b"content-encoding" not in headers, "unsupported body")
            if self._chunked and headers.get(b"transfer-encoding", b"").lower() == b"chunked":
                _require(not size, "ambiguous length")
                return load(await _chunks(reader, MAX_BODY), MAX_BODY)
            _require(b"transfer-encoding" not in headers
                     and re.fullmatch(rb"[0-9]{1,8}", size) and int(size) <= MAX_BODY,
                     "unsupported body")
            return load(await reader.readexactly(int(size)), MAX_BODY)
        finally:
            writer.close()

    async def once(self, path, message=None):
        """Send exactly one request."""
        try:
            return await self._exchange(path, message)
        except (OSError, asyncio.IncompleteReadError):
            raise Refused("connection") from None
        except (ValueError, asyncio.LimitOverrunError):
            raise Refused("invalid") from None

    async def request(self, path, message=None):
        """GET, or POST a message. Callers only read, so a lost connection is retried once."""
        try:
            return await self.once(path, message)
        except Refused as exc:
            if str(exc) != "connection":
                raise
        await asyncio.sleep(0.1)
        return await self.once(path, message)


class PolledSource:
    """An ObservationSource that asks a controller once per read, one read at a time.

    A subclass sets OPTIONS and implements _ask(app, nodes, max_age). It returns a
    note for health() and {node: (row or None, offered fields or None for all)}. A
    row has values and, if known, time, identity and stale. A row without a time
    field is unqualified and never becomes an observation. Poll time is never used
    as measurement time.

    The `time` and `identity` options name fields in which the node itself reports when
    it acquired a sample and which one it is. A node that sends a cached reading again
    then repeats both, however fresh the message around it is.
    """

    OPTIONS = frozenset()

    def __init__(self, source, options, clock=time.time, *, token=None):
        _require(type(options) is dict and {"origin", "fields"} <= set(options)
                 <= {"origin", "fields", "timeout", "time", "identity"} | self.OPTIONS,
                 "invalid options")
        fields = options["fields"]
        _require(type(fields) is dict and set(fields) == {m.key for m in source.metrics}
                 and all(type(f) is str and 0 < len(f) <= 256 for f in fields.values())
                 and len(set(fields.values())) == len(fields), "map each metric to its own field")
        own = [options[key] for key in ("time", "identity") if key in options]
        _require(len(own) in (0, 2) and all(type(f) is str and 0 < len(f) <= 256 for f in own)
                 and len({*own, *fields.values()}) == len(own) + len(fields),
                 "name separate time and identity fields, or neither")
        self._own = tuple(own)
        self._timeout = options.get("timeout", 5)
        _require(_number(self._timeout) and 0 < self._timeout <= MAX_TIMEOUT, "invalid timeout")
        places = {(p.app, p.node) for p in source.resources}
        _require(len(places) == len(source.resources)
                 and all(_NODE.fullmatch(node) for _, node in places),
                 "resources need distinct numeric nodes")
        _require(not any(m.labels for m in source.metrics), "labels are not available")
        self.source = source
        self._transport = Transport(options["origin"], token)
        self._fields = dict(fields)
        self._clock = clock
        self._active = None
        self._pauses = set()
        self._closed = False
        self._state = "unknown", "not-read", clock()

    def _acquired(self, values):
        """Return the node's own time and identity for a sample, if configured."""
        if not self._own:
            return {}
        when, identity = (values.get(field) for field in self._own)
        return {"time": when if _number(when) else None,
                "identity": identity if type(identity) is str and identity else None}

    async def _ask(self, app, nodes, max_age):
        raise NotImplementedError

    async def _all(self, wanted, max_age, ask):
        answers, end = {}, time.monotonic() + self._timeout
        for app, nodes in wanted.items():
            try:
                answers[app] = await asyncio.wait_for(ask(app, nodes, max_age),
                                                      max(0, end - time.monotonic()))
            except Refused as exc:
                answers[app] = str(exc)
            except TimeoutError:
                answers[app] = "timeout"
            except (AttributeError, KeyError, TypeError, ValueError):
                answers[app] = "invalid"
        return answers

    async def _fetch(self, places, max_age, ask=None):
        _require(not self._closed, "source is closed")
        apps = sorted({p.app for p in places}, key=lambda app: app or "")
        if self._active:
            return dict.fromkeys(apps, "busy")
        wanted = {app: [p.node for p in places if p.app == app] for app in apps}
        self._active = asyncio.ensure_future(self._all(wanted, max_age, ask or self._ask))
        try:
            answers = await self._active
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():  # the caller's own cancellation, not close()
                raise
            return dict.fromkeys(apps, "closed")
        finally:
            self._active = None
        failed = [a for a in answers.values() if type(a) is str]
        self._state = ("unavailable" if failed else "ready",
                       failed[0] if failed else min(note for note, _ in answers.values()),
                       self._clock())
        return answers

    async def _pause(self, seconds):
        """Wait, or return at once when the source closes."""
        pause = asyncio.get_running_loop().create_future()
        self._pauses.add(pause)
        try:
            await asyncio.wait_for(pause, seconds)
        except TimeoutError:
            pass
        finally:
            self._pauses.discard(pause)

    def _absent(self, metric, place, status, reason, now):
        return NoSample(status, self.source.source_id, metric.key, place, reason, now)

    def _record(self, metric, place, answer, now):
        def absent(status, reason):
            return self._absent(metric, place, status, reason, now)

        if type(answer) is str:
            return absent("unavailable", answer)
        _, found = answer
        if place.node not in found:
            return absent("unavailable", "not-offered")
        row = found[place.node][0]
        if row is None:
            return absent("unknown", "no-sample")
        if self._fields[metric.key] not in row["values"]:
            return absent("unknown", "not-reported")
        if "time" not in row:
            return absent("unknown", "unqualified")
        if not self.source.trusted_time:
            return absent("unknown", "untrusted-time")
        if row["identity"] is None:
            return absent("unknown", "no-identity")
        measured = row["time"]
        if measured is None:
            return absent("unknown", "no-source-time")
        if measured > now:
            return absent("unknown", "future-time")
        if row["stale"] or now >= measured + metric.max_age:
            return absent("stale", "expired")
        # The same sample gets the same ID on every poll, so a ledger refuses a repeat.
        identity = "\0".join((self.source.source_id, place.app or "", place.node, metric.key,
                              row["identity"]))
        record = MetricObservation(
            hashlib.sha256(identity.encode("utf-8", "surrogatepass")).hexdigest(),
            self.source.source_id, self.source.producer, self.source.environment_type,
            self.source.environment_id, place.node, place.resource, metric.key, metric.unit,
            row["values"][self._fields[metric.key]], measured, now, measured + metric.max_age,
            place.app)
        try:
            record.conform(self.source, now)
        except ValueError:
            return absent("unknown", "invalid-value")
        return record

    # Interface

    async def discover(self):
        answers = await self._fetch(self.source.resources,
                                    max(m.max_age for m in self.source.metrics))
        offered = [answers[p.app][1][p.node][1] for p in self.source.resources
                   if type(answers[p.app]) is tuple and p.node in answers[p.app][1]]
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
        for pause in self._pauses:
            if not pause.done():
                pause.set_result(None)


def factory(kind, origins, tokens=()):
    """Return a registry factory for one kind, limited to these origins and token providers.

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
        _require(type(options) is dict and options.get("origin") in allowed,
                 "origin is not allowed")
        options, token = dict(options), None
        if "token" in options:
            token = tokens.get(options.pop("token"))
            _require(token, "unknown token")
        return kind(source, options, clock, token=token)

    return make
