"""Optional bootstrap that builds the network context when the orchestrator starts.

It runs beside everything else and nothing waits for it. Readers get a snapshot only while
the context is usable, so a turn that needs one can abstain. This holds no route for
commands and changes nothing at a controller.
"""

import asyncio
from collections import Counter
from dataclasses import dataclass, replace
import json
import time

from ..observation.evidence import _number
from ..observation.metrics import _environment, _require, read_file
from .contracts import RECORDS, snapshot
from .discovery import Discovery, DiscoverySource
from .normalization import CapabilityNormalizer
from .registry import DiscoveryRegistry, controller_discovery
from .semantics import MAX_PROFILE, SemanticCatalogue

VERSION = 1
CLOSING = 5
SHOWN = 32
AGAIN = "timeout", "changed"    # gaps that another attempt may close


@dataclass(frozen=True, slots=True)
class Limits:
    """Seconds, except for the number of attempts."""

    attempts: int = 5    # to find every controller after the start
    retry: float = 2     # between two attempts
    wait: float = 30     # for the answers to one attempt

    def __post_init__(self):
        _require(type(self.attempts) is int and 0 < self.attempts <= 100, "invalid attempts")
        for name, least, most in (("retry", 0.05, 3600), ("wait", 0.05, 120)):
            value = getattr(self, name)
            _require(_number(value) and least <= value <= most, f"invalid {name}")


class _Unusable(Exception):
    """An attempt that gives no context at all."""


class NetworkContextService:
    """One session. The sources, profiles and environment come from trusted setup."""

    def __init__(self, sources, catalogue=None, *, environment, enabled=True, limits=Limits(),
                 clock=time.time, log=None):
        self._sources, self._catalogue = tuple(sources), catalogue or SemanticCatalogue()
        _environment(*environment)
        _require(self._sources and all(isinstance(s, DiscoverySource) for s in self._sources)
                 and len({s.name for s in self._sources}) == len(self._sources), "invalid sources")
        _require(type(enabled) is bool, "invalid switch")
        self._environment, self._enabled = tuple(environment), enabled
        self._limits, self._clock, self._log = limits, clock, log or (lambda line: None)
        self._found, self._reason, self._digest = None, None, None
        self._gaps = ()    # of the latest attempt
        self._attempts, self._generation = 0, 0
        self._started = False
        self._first = asyncio.Event()
        self._said = None

    # Read-only side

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

    async def first(self):
        """Wait for the first result, whatever it is, or for the end of this session."""
        await self._first.wait()

    def status(self):
        """Describe this session without the addresses of controllers."""
        state = self.state
        if state == "disabled":
            return {"state": state}
        found = self._found
        return {"state": state, "attempts": self._attempts, "generation": self._generation,
                "reason": "expired" if found and state == "unavailable" else self._reason,
                "valid_until": found.valid_until if found else None, "digest": self._digest,
                "counts": {name: len(getattr(found, name)) for name in RECORDS} if found else {},
                "gaps": [{"subject": g.subject, "reason": g.reason} for g in self._gaps[:SHOWN]]}

    # Bootstrap

    async def run(self):
        """Build the context, then keep it until cancelled. A failure stays in here."""
        _require(not self._started, "a session runs once")
        self._started = True
        if not self._enabled:
            self._first.set()
            return
        try:
            while self._attempts < self._limits.attempts:
                again = await self._attempt()
                self._first.set()
                self._note()
                if not again:
                    break
                await asyncio.sleep(self._limits.retry)
            await asyncio.Event().wait()
        finally:
            self._found, self._reason, self._digest, self._gaps = None, "stopped", None, ()
            self._first.set()
            await self._close()

    async def _attempt(self):
        """Replace the context as a whole. Return whether another attempt may find more."""
        self._attempts += 1
        self._gaps = ()
        try:
            async with asyncio.timeout(self._limits.wait):
                answers = await asyncio.gather(*(s.discover() for s in self._sources))
            found, again = self._build(answers)
            reason = None
        except _Unusable as exc:
            found, again, reason = None, True, str(exc)
        except TimeoutError:
            found, again, reason = None, True, "timeout"
        except ValueError:
            found, again, reason = None, True, "invalid"
        except Exception:  # noqa: BLE001 - a source must not end the service, and its text stays out
            found, again, reason = None, True, "failed"
        self._found, self._reason = found, reason
        self._digest = found.digest if found else None
        self._gaps = found.gaps if found else self._gaps
        self._generation += found is not None
        return again

    def _build(self, answers):
        now = self._clock()
        for source, answer in zip(self._sources, answers):
            if not self._qualified(source, answer, now):
                raise _Unusable("unqualified")
        self._gaps = tuple(gap for answer in answers for gap in answer.gaps)
        if all(answer.status == "unavailable" for answer in answers):
            raise _Unusable("no-controller")
        records = self._catalogue.apply(CapabilityNormalizer().normalize(*answers), now)
        # It is valid for as long as everything in it is.
        until = min(row.claim.until for name, rows in records.items() if name != "gaps" for row in rows)
        found = snapshot(self._generation + 1, now, until, **records)
        return found, (any(a.status == "unavailable" for a in answers)
                       or any(gap.reason in AGAIN for gap in found.gaps))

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
        """Log each change of the result once, without any text from a controller."""
        said = self.state, self._reason, dict(Counter(g.reason for g in self._gaps))
        if said != self._said:
            self._said = said
            self._log(json.dumps({"audit": "context", "at": self._clock(), "state": said[0],
                                  "reason": said[1], "gaps": said[2],
                                  "generation": self._generation}, sort_keys=True))


def configure(document, *, clock=time.time, log=None, kinds=None):
    """Build a session from a decoded trusted configuration. Nothing is asked before run().

    Reviewed code may pass its own kinds of discovery. By default there is one, limited to the
    origins that this configuration names.
    """
    needed = {"version", "environment", "sources"}
    _require(type(document) is dict and needed <= document.keys() <= needed | {
                 "enabled", "domains", "profiles", "limits"}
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
        return NetworkContextService(
            sources, catalogue, environment=tuple(place.values()),
            enabled=document.get("enabled", True), clock=clock, log=log,
            limits=replace(Limits(), **document.get("limits", {})))
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("invalid context configuration") from exc
