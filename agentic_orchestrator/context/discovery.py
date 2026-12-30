"""Finds out what one configured controller exposes, with GET requests only.

It reads the app list, each app's own description and the generated tool schemas. It never
calls a tool or reads a measurement. Whatever is missing, cut off or inconsistent becomes a
gap, so an incomplete answer cannot look like a complete one. Free text from the controller,
such as a tool's description, is dropped here.
"""

import asyncio
from dataclasses import dataclass, replace
import re
import time
from typing import Protocol, runtime_checkable
from urllib.parse import quote

from ..goal_lifecycle.goals import _ID, _identifier
from ..observation.evidence import _number
from ..observation.mcp_source import SERVER
from ..observation.metrics import _environment, _require, _tuple
from ..observation.transport import Refused, Transport
from .contracts import Claim, Controller, Gap, MAX_SCHEMA, canonical, ref

ALL = "*"    # the app reads every metric of the node, so it names none
MAX_APPS = 64
MAX_TOOLS = 256
MAX_NODES = 64
MAX_METRICS = 256
MAX_DEPTH = 16
MAX_LIFETIME = 3600
MAX_TIMEOUT = 60
_APP = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
_TOOL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_NODE = re.compile(r"-?[0-9]{1,10}")


@dataclass(frozen=True, slots=True)
class Tool:
    """A tool as exposed. type is the controller's own label for it."""

    name: str
    type: str
    schema: str


@dataclass(frozen=True, slots=True)
class App:
    """What one app says about itself. Pairs give each node its metric or command names."""

    name: str
    state: str | None = None
    reads: tuple[tuple[str, tuple[str, ...]], ...] = ()
    controls: tuple[tuple[str, tuple[str, ...]], ...] = ()
    tools: tuple[Tool, ...] = ()

    @property
    def nodes(self):
        return tuple(sorted({node for node, _ in (*self.reads, *self.controls)}))


@dataclass(frozen=True, slots=True)
class Discovery:
    """One answer. unavailable: nothing usable. partial: read the gaps first."""

    controller: Controller
    apps: tuple[App, ...]
    gaps: tuple[Gap, ...]
    status: str


@runtime_checkable
class DiscoverySource(Protocol):
    """One configured place to discover. No method can change anything there."""

    name: str

    async def discover(self) -> Discovery: ...
    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class Scope:
    """The apps and nodes that may be looked at. None means all of them."""

    apps: tuple[str, ...] | None = None
    nodes: tuple[str, ...] | None = None

    def __post_init__(self):
        for values, limit, form in ((self.apps, MAX_APPS, _APP), (self.nodes, MAX_NODES, _NODE)):
            _require(values is None or all(map(form.fullmatch, _tuple(values, str, limit, 1))),
                     "invalid scope")


class _Partial(Exception):
    """Part of one app's answer cannot be used."""


def _check(condition, reason="invalid"):
    if not condition:
        raise _Partial(reason)


def _shallow(value, depth=MAX_DEPTH):
    _require(depth, "excessive nesting")
    for item in value.values() if type(value) is dict else value if type(value) is list else ():
        _shallow(item, depth - 1)


class ControllerDiscovery:
    """Reads the existing controller API of one origin."""

    OPTIONS = {"name", "origin", "environment_type", "environment_id", "timeout", "lifetime",
               "apps", "nodes"}

    def __init__(self, options, clock=time.time, *, token=None):
        needed = {"name", "origin", "environment_type", "environment_id"}
        _require(type(options) is dict and needed <= options.keys() <= self.OPTIONS,
                 "invalid options")
        self.name, self._origin = options["name"], options["origin"]
        _identifier(self.name)
        self._place = options["environment_type"], options["environment_id"]
        _environment(*self._place)
        self._timeout = options.get("timeout", 10)
        self._lifetime = options.get("lifetime", 60)
        _require(_number(self._timeout) and 0 < self._timeout <= MAX_TIMEOUT
                 and _number(self._lifetime) and 0 < self._lifetime <= MAX_LIFETIME, "invalid limit")
        for key in ("apps", "nodes"):
            _require(type(options.get(key)) in (type(None), list), "invalid scope")
        self._scope = Scope(*(None if options.get(key) is None else tuple(options[key])
                              for key in ("apps", "nodes")))
        self._transport = Transport(self._origin, token)
        self._clock, self._active, self._closed = clock, None, False

    async def close(self):
        self._closed = True
        if self._active:
            self._active.cancel()

    async def discover(self):
        """Return one answer. It raises only when closed or already busy."""
        _require(not self._closed, "source is closed")
        _require(self._active is None, "discovery is already running")
        self._active = asyncio.ensure_future(self._discover())
        try:
            return await self._active
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():  # the caller's own cancellation, not close()
                raise
            raise ValueError("source is closed") from None
        finally:
            self._active = None

    async def _discover(self):
        at, instance, apps, gaps = self._clock(), None, {}, set()
        me = ref("controller", self.name)
        try:
            async with asyncio.timeout(self._timeout) as deadline:
                total = await self._hello()
                instance = await self._instance(gaps, me)
                listed = await self._listing()
                for number, (name, state) in enumerate(sorted(listed.items())):
                    if self._scope.apps is not None and name not in self._scope.apps:
                        continue
                    if not _APP.fullmatch(name):
                        gaps.add((me, "unsupported-name"))
                        continue
                    if len(apps) == MAX_APPS:
                        gaps.add((me, "too-many-apps"))
                        break
                    apps[name] = App(name, state)
                # Leave a fifth of the remaining time to validate even an incomplete list of details.
                remaining = deadline.when() - asyncio.get_running_loop().time()
                try:
                    async with asyncio.timeout(remaining * 0.8):
                        await self._details(apps, gaps)
                except TimeoutError:
                    gaps.add((me, "timeout"))
                self._compare(listed, await self._listing(), apps, gaps, me)
                # Last of all, so it covers everything above. Also asked if the list has changed.
                ended = instance is not None and await self._instance(gaps, me) != instance
                if ended:
                    gaps.add((me, "changed"))
                if self._scope.apps is None and not gaps - {(me, "no-instance")}:
                    if sum(len(app.tools) for app in apps.values()) != total:
                        gaps.add((me, "unlisted-tools"))
            # What was read from a run that has ended describes nothing that is there now.
            status = "unavailable" if ended else "partial" if gaps else "complete"
        except TimeoutError:
            gaps.add((me, "timeout"))
            # The closing checks did not finish. No app from this reading can be trusted.
            status = "unavailable"
        except Refused as exc:
            gaps.add((me, str(exc)))
            status = "unavailable"
        except (_Partial, AttributeError, KeyError, TypeError, ValueError):
            gaps.add((me, "invalid"))
            status = "unavailable"
        if status == "unavailable":
            apps, gaps = {}, {gap for gap in gaps if gap[0] == me}
        claim = Claim(self.name, "observed", at, at + self._lifetime,
                      availability="unavailable" if status == "unavailable" else "available")
        controller = Controller(self.name, self._origin, *self._place, claim, instance)
        return Discovery(controller, tuple(apps.values()),
                         tuple(Gap(*gap) for gap in sorted(gaps)), status)

    async def _get(self, *path):
        return await self._transport.request("/" + "/".join(path))

    async def _hello(self):
        """Check that this looks like the controller. It has no login, so it proves no identity."""
        doc = await self._get("mcp", "")
        _require({"name": doc["name"], "version": doc["version"]} == SERVER, "unexpected server")
        total = doc["stats"]["total_tools"]
        _require(type(total) is int and total >= 0, "invalid total")
        return total

    async def _instance(self, gaps, me):
        """Return the ID of this run of the controller. Only the optional export has one."""
        try:
            doc = await self._get("observations?limit=1")
            _identifier(doc["instance"])
            return doc["instance"]
        except (Refused, KeyError, ValueError):
            gaps.add((me, "no-instance"))
            return None

    async def _listing(self):
        doc = await self._get("apps")
        found = {}
        for item in doc["apps"]:
            name, state = item["name"], item["state"]
            _require(type(name) is str and name not in found, "repeated app")
            found[name] = state if type(state) is str and _ID.fullmatch(state) else None
        _require(doc["total"] == len(doc["apps"]), "truncated list of apps")
        return found

    def _compare(self, before, after, apps, gaps, me):
        """Keep only what two lists of one reading agree on. Apps outside the scope do not matter."""
        scope = self._scope.apps
        if any(scope is None or name in scope for name in before.keys() ^ after.keys()):
            gaps.add((me, "changed"))
        for name, app in list(apps.items()):
            if name not in after:
                del apps[name]
            elif after[name] != before[name]:
                apps[name] = replace(app, state=None)
                gaps.add((ref("application", self.name, name), "changed"))

    async def _details(self, apps, gaps):
        """Replace each app by its description. A failure concerns only that app."""
        waiting = dict.fromkeys(apps)
        room = MAX_TOOLS
        try:
            for name, app in list(apps.items()):
                me = ref("application", self.name, name)
                try:
                    app = apps[name] = await self._info(app)
                    tools, missing = await self._tools(name, room)
                    room -= len(tools)
                    apps[name] = App(name, app.state, app.reads, app.controls, tools)
                    gaps.update((me, reason) for reason in missing)
                except (_Partial, Refused) as exc:
                    gaps.add((me, str(exc)))
                except (AttributeError, KeyError, TypeError, ValueError):
                    gaps.add((me, "invalid"))
                del waiting[name]
        finally:
            gaps.update((ref("application", self.name, name), "timeout") for name in waiting)

    async def _info(self, app):
        doc = await self._get("apps", app.name, "info")
        _check(doc["app_name"] == app.name)
        reads, controls = (self._by_node(doc[key])
                           for key in ("read_measurements", "control_functions"))
        _check(type(doc["cell_ids"]) is list
               and {str(n) for n in doc["cell_ids"]} == reads.keys() | controls.keys(),
               "inconsistent")
        return App(app.name, app.state, *(
            tuple((node, names) for node, names in sorted(found.items())
                  if self._scope.nodes is None or node in self._scope.nodes)
            for found in (reads, controls)))

    @staticmethod
    def _by_node(doc):
        _check(type(doc) is dict)
        _check(len(doc) <= MAX_NODES, "too-many-nodes")
        found = {}
        for node, names in doc.items():
            _check(_NODE.fullmatch(node) and type(names) is list)
            _check(len(names) <= MAX_METRICS, "too-many-names")
            if any(type(n) is int and n == 0 for n in names):
                names = [ALL]    # the framework's marker for every measurement
            _check(all(type(n) is str and 0 < len(n) <= 256 and n.isprintable() and n.strip()
                       for n in names))
            found[node] = tuple(sorted(set(names)))
        return found

    async def _tools(self, app, room):
        doc = await self._get("mcp", "tools", app)
        items, missing, found = doc["tools"], set(), {}
        _check(doc["app"] == app and type(items) is list and doc["count"] == len(items), "truncated")
        _check(len({item["name"] for item in items}) == len(items), "repeated-tool")
        for item in sorted(items, key=lambda item: item["name"]):
            name = item["name"]
            if len(found) == room:
                missing.add("too-many-tools")
                break
            if not _TOOL.fullmatch(name):
                missing.add("unsupported-name")
                continue
            try:
                found[name] = await self._tool(app, item)
            except _Partial as exc:
                missing.add(str(exc))
            except (KeyError, TypeError, ValueError, RecursionError):
                missing.add("invalid-schema")
        return tuple(found.values()), missing

    async def _tool(self, app, item):
        detail = await self._get("mcp", "schema", quote(item["name"], safe=""))
        # Another app may have registered the same name since the list was read.
        _check(detail["name"] == item["name"] and detail["app"] == app
               and detail["inputSchema"] == item["inputSchema"], "changed")
        _identifier(detail["type"])
        _require(type(item["inputSchema"]) is dict, "invalid schema")
        _shallow(item["inputSchema"])
        schema = canonical(item["inputSchema"])
        _check(len(schema) <= MAX_SCHEMA, "oversized-schema")
        return Tool(item["name"], detail["type"], schema)
