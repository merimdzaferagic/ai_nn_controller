"""Optional service that builds the network context at the start and keeps it up to date.

It runs beside everything else and nothing waits for it. Readers get a snapshot only while
the context is usable, so a turn that needs one can abstain. This holds no route for
commands and changes nothing at a controller.
"""

import asyncio
from collections import Counter
from dataclasses import dataclass, replace
import json
import random
import time

from ..observation.evidence import _number
from ..observation.metrics import _environment, _require, read_file
from .contracts import RECORDS, snapshot
from .discovery import Discovery, DiscoverySource
from .normalization import CapabilityNormalizer
from .refresh import advance, basis, objections, pause, reconcile
from .registry import DiscoveryRegistry, controller_discovery
from .semantics import MAX_PROFILE, SemanticCatalogue

VERSION = 1
CLOSING = 5
SHOWN = 32
AGAIN = "timeout", "changed"    # gaps that another attempt may close


@dataclass(frozen=True, slots=True)
class Limits:
    """Seconds, except for the number of attempts."""

    attempts: int = 20    # in a row without any usable context, before it gives up
    retry: float = 2      # after the first failure, then twice as long each time
    most: float = 300     # longest wait between two attempts
    wait: float = 30      # for the answers to one attempt
    every: float = 20     # between two readings
    remember: float = 900    # how long something out of reach is kept as last known

    def __post_init__(self):
        _require(type(self.attempts) is int and 0 < self.attempts <= 100, "invalid attempts")
        for name, least, most in (("retry", 0.05, 3600), ("wait", 0.05, 120), ("every", 0.05, 3600),
                                  ("most", 0.05, 3600), ("remember", 0, 86400)):
            value = getattr(self, name)
            _require(_number(value) and least <= value <= most, f"invalid {name}")
        _require(self.retry <= self.most and self.every <= self.most, "invalid most")


class _Unusable(Exception):
    """An attempt that gives no context at all."""


class NetworkContextService:
    """One session. The sources, profiles and environment come from trusted setup."""

    def __init__(self, sources, catalogue=None, *, environment, enabled=True, limits=Limits(),
                 clock=time.time, log=None, chance=random.random, memory=None):
        self._sources, self._catalogue = tuple(sources), catalogue or SemanticCatalogue()
        _environment(*environment)
        _require(self._sources and all(isinstance(s, DiscoverySource) for s in self._sources)
                 and len({s.name for s in self._sources}) == len(self._sources), "invalid sources")
        _require(type(enabled) is bool, "invalid switch")
        self._environment, self._enabled = tuple(environment), enabled
        self._limits, self._clock, self._log = limits, clock, log or (lambda line: None)
        self._chance = chance    # spreads the readings of several orchestrators
        self._memory, self._unstored = memory, False    # history only, never read for an answer
        self._found, self._reason, self._digest = None, None, None
        self._gaps = ()    # of the latest attempt
        self._last, self._since, self._away = None, {}, set()    # survive an outage
        self._changes = {}
        self._attempts, self._failures, self._generation = 0, 0, 0
        self.refreshing = False
        self._wake = asyncio.Event()
        self._started = False
        self._first = asyncio.Event()
        self._next = asyncio.Event()    # set after the current attempt, then replaced
        self._said = None

    # Read-only side

    @property
    def environment(self):
        return self._environment

    @property
    def history(self):
        """The ContextMemory, or None if no history is kept."""
        return self._memory

    def now(self):
        """Return the time on the clock that every validity in the context refers to."""
        return self._clock()

    @property
    def state(self):
        """Say whether the context is usable now. An expired one is not."""
        if not self._enabled:
            return "disabled"
        if not self._first.is_set():
            return "initializing"
        if self._found is None or not self._found.current(self._clock()):
            return "unavailable"
        return "ready" if self._found.complete else "partial"

    def snapshot(self, partial=False):
        """Return the current context, or None. Only a caller that reads its gaps may ask for partial."""
        return self._found if self.state in ("ready", *(("partial",) if partial else ())) else None

    @property
    def given_up(self):
        """Say whether it has failed too often and now waits for a request."""
        return self._found is None and self._failures >= self._limits.attempts

    def last_known(self):
        """Return the latest context that was usable, however old. It is for display only."""
        return self._last

    def basis(self, *refs, partial=False):
        """Note what a turn relies on: these records, what they need and what is said of them."""
        return basis(self.snapshot(partial), self._since, refs, self._clock())

    def objections(self, base, *, partial=False):
        """Return why a basis no longer stands, or nothing. Ask again right before using it."""
        return objections(self.snapshot(partial), self._since, base, self._clock())

    def wake(self):
        """Ask for a new reading soon. Several requests lead to one."""
        self._wake.set()

    async def first(self):
        """Wait for the first result, whatever it is, or for the end of this session."""
        await self._first.wait()

    async def renewed(self):
        """Ask for a new reading and wait for the end of the next attempt, whatever its result."""
        if not self._enabled:
            return
        done = self._next
        self.wake()
        await done.wait()

    def status(self):
        """Describe this session without the addresses of controllers."""
        state = self.state
        if state == "disabled":
            return {"state": state}
        found = self._found
        doc = {"state": state, "attempts": self._attempts, "failures": self._failures,
               "given_up": self.given_up, "generation": self._generation, "changes": self._changes,
               "reason": "expired" if found and state == "unavailable" else self._reason,
               "valid_until": found.valid_until if found else None, "digest": self._digest,
               "counts": {name: len(getattr(found, name)) for name in RECORDS} if found else {},
               "gaps": [{"subject": g.subject, "reason": g.reason} for g in self._gaps[:SHOWN]]}
        if state == "unavailable" and self._last:
            doc["last_known"] = {"generation": self._last.generation,
                                 "age": round(max(self._clock() - self._last.created_at, 0), 1)}
        if self._memory:
            stored = self._memory.status()
            waiting = found is not None and stored["digest"] != self._digest
            doc["stored"] = {"state": "failed" if self._unstored else "waiting" if waiting else "ready",
                             **stored}
        return doc

    # Readings

    async def run(self):
        """Build the context and renew it until cancelled. A failure stays in here."""
        _require(not self._started, "a session runs once")
        self._started = True
        if not self._enabled:
            self._first.set()
            return
        try:
            while True:
                self.refreshing = True
                again = await self._attempt()
                self._failures = self._failures + 1 if again else 0
                self.refreshing = False
                self._first.set()
                self._turn()
                self._note()
                await self._remember()
                await self._rest()
        finally:
            self.refreshing, self._found, self._last, self._reason = False, None, None, "stopped"
            self._digest, self._gaps, self._changes = None, (), {}
            self._first.set()
            self._turn()
            await self._close()

    def _turn(self):
        done, self._next = self._next, asyncio.Event()
        done.set()

    async def _remember(self):
        """Add the context to the history. If that fails, the context itself is not affected."""
        if self._memory is None or self._found is None:
            return
        try:
            await asyncio.to_thread(self._memory.record, self._found)
            failed = False
        except (OSError, ValueError):
            failed = True
        if failed != self._unstored:
            self._unstored = failed
            self._log(json.dumps({"audit": "context", "at": self._clock(),
                                  "stored": "failed" if failed else "ready"}, sort_keys=True))

    async def _rest(self):
        """Wait for the next reading, or for a request once the shortest pause is over."""
        usable = self._found is not None
        if self.given_up:
            await self._wake.wait()
            self._failures = 0
        else:
            left = self._found.valid_until - self._clock() if usable else 0
            wait = pause(self._limits, self._failures, usable, left, self._chance())
            least = min(wait, self._limits.retry)
            await asyncio.sleep(least)
            try:
                async with asyncio.timeout(wait - least):
                    await self._wake.wait()
            except TimeoutError:
                pass
        self._wake.clear()

    async def _attempt(self):
        """Replace the context as a whole. Return whether another attempt may find more."""
        self._attempts += 1
        gaps, since, changes, away = (), self._since, {}, {s.name for s in self._sources}
        try:
            async with asyncio.timeout(self._limits.wait):
                answers = await asyncio.gather(*(s.discover() for s in self._sources))
            self._check(answers)
            gaps = tuple(gap for answer in answers for gap in answer.gaps)
            found, since, changes = self._build(answers)
            gaps, reason = found.gaps, None
            away = {a.controller.name for a in answers if a.status == "unavailable"}
            again = bool(away) or any(gap.reason in AGAIN for gap in gaps)
        except _Unusable as exc:
            found, again, reason = None, True, str(exc)
        except TimeoutError:
            found, again, reason = None, True, "timeout"
        except ValueError:
            found, again, reason = None, True, "invalid"
        except Exception:  # noqa: BLE001 - a source must not end the service, and its text stays out
            found, again, reason = None, True, "failed"
        # Nothing below waits, so a reader sees either the old state or the new one.
        self._found, self._reason, self._gaps, self._since = found, reason, gaps, since
        self._digest, self._changes = found.digest if found else None, changes
        self._away = away if found else self._away | away
        if found:
            self._last, self._generation = found, found.generation
        return again

    def _check(self, answers):
        now = self._clock()
        for source, answer in zip(self._sources, answers):
            if not self._qualified(source, answer, now):
                raise _Unusable("unqualified")

    def _build(self, answers):
        if all(answer.status == "unavailable" for answer in answers):
            raise _Unusable("no-controller")
        now = self._clock()
        records = reconcile(self._last, CapabilityNormalizer().normalize(*answers), answers, now,
                            self._limits.remember)
        records = self._catalogue.apply(
            records, now, self._memory.revoked if self._memory else ())
        # It is valid for as long as everything that is available in it.
        until = min(row.claim.until for name, rows in records.items() if name != "gaps"
                    for row in rows if row.claim.availability == "available")
        found = snapshot(self._generation + 1, now, until, **records)
        return found, *advance(self._since, self._last, found, self._away)

    def _qualified(self, source, answer, now):
        """A source speaks only for the controller it is named after, here and now."""
        if type(answer) is not Discovery:
            return False
        controller = answer.controller
        return (controller.name == source.name
                and (controller.environment_type, controller.environment_id) == self._environment
                and controller.claim.at <= now < controller.claim.until
                # An answer that calls itself incomplete must say why, or it would look complete.
                and (answer.status == "complete"
                     or answer.status in ("partial", "unavailable") and bool(answer.gaps)))

    async def _close(self):
        for source in self._sources:
            try:
                async with asyncio.timeout(CLOSING):
                    await source.close()
            except Exception:  # noqa: BLE001 - the others still need closing
                pass

    def _note(self):
        """Log each change once, without any name or text from a controller."""
        said = self.state, self._reason, dict(Counter(g.reason for g in self._gaps))
        if said != self._said or self._changes:
            self._said = said
            self._log(json.dumps({"audit": "context", "at": self._clock(), "state": said[0],
                                  "reason": said[1], "gaps": said[2], "changes": self._changes,
                                  "generation": self._generation}, sort_keys=True))


def configure(document, *, clock=time.time, log=None, kinds=None):
    """Build a session from a decoded trusted configuration. Nothing is asked before run().

    Reviewed code may pass its own kinds of discovery. By default there is one, limited to the
    origins that this configuration names.
    """
    needed = {"version", "environment", "sources"}
    _require(type(document) is dict and needed <= document.keys() <= needed | {
                 "enabled", "domains", "profiles", "limits", "store"}
             and type(document["version"]) is int and document["version"] == VERSION,
             "invalid context configuration")
    try:
        environment = document["environment"]
        _require(environment.keys() == {"type", "id"}, "invalid environment")
        place = {"environment_type": environment["type"], "environment_id": environment["id"]}
        entries = document["sources"]
        _require(type(entries) is list and all(
            e.keys() == {"type", "options"} and not e["options"].keys() & place.keys()
            for e in entries), "invalid sources")
        if kinds is None:
            origins = {e["options"]["origin"] for e in entries}
            kinds = DiscoveryRegistry({"controller": controller_discovery(origins)})
        sources = kinds.configure(
            [{"type": e["type"], "options": {**e["options"], **place}} for e in entries], clock)
        profiles = document.get("profiles", [])
        _require(type(profiles) is list and all(p.keys() == {"path", "sha256"} for p in profiles),
                 "invalid profiles")
        catalogue = SemanticCatalogue.build(document.get("domains", []), [
            (read_file(p["path"], MAX_PROFILE), p["sha256"]) for p in profiles])
        enabled, memory = document.get("enabled", True), None
        if "store" in document:
            options = dict(document["store"].items())
            path = options.pop("path", None)
            _require(options.keys() <= {"revisions", "keep"}, "invalid store")
            if enabled:    # otherwise no file is touched
                from .memory import ContextMemory
                from .storage import open_store
                store = None if path is None else open_store(path)
                memory = ContextMemory(tuple(place.values()), store, clock=clock, **options)
                memory.approve(catalogue.profiles)
        return NetworkContextService(
            sources, catalogue, environment=tuple(place.values()),
            enabled=enabled, clock=clock, log=log, memory=memory,
            limits=replace(Limits(), **document.get("limits", {})))
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("invalid context configuration") from exc
