"""Observe-only service lifecycle. Loaded only after the service is enabled."""

from dataclasses import dataclass
from datetime import datetime, timezone
import signal
import sys

from .composition import configure

MAX_FILE = 65536


@dataclass(frozen=True, slots=True)
class ServiceConfig:
    inspect: bool
    synthetic: bool
    intake: str | None = None
    coordinator: str | None = None
    providers: str | None = None

    @classmethod
    def from_env(cls, env):
        values = [env.get(name, "false")
                  for name in ("AGENTIC_INSPECTION", "AGENTIC_SYNTHETIC_MCP")]
        if any(value not in ("true", "false") for value in values) or values == ["false", "true"]:
            raise ValueError("invalid inspection configuration")
        return cls(*(value == "true" for value in values), env.get("AGENTIC_GOAL_INTAKE"),
                   env.get("AGENTIC_COORDINATOR"), env.get("AGENTIC_MODEL_PROVIDERS"))


class _Invalid(Exception):
    """A configuration that cannot be used. The cause is not printed."""


class Service:
    """One process lifetime. Accepts goals only through the optional operator intake."""

    def __init__(self, env):
        self._env = env

    def run(self):
        """Return the process exit code."""
        try:
            config = ServiceConfig.from_env(self._env)
        except ValueError:
            print("Invalid inspection configuration", file=sys.stderr)
            return 2
        found, assigned = (), {}
        if config.intake is not None:
            from ..goal_lifecycle.operator_intake import assignments, operators
            try:
                found = operators(config.intake)
                assigned = assignments(found)
            except (OSError, TypeError, ValueError):
                print("Invalid goal intake configuration", file=sys.stderr)
                return 2
        if config.coordinator is not None and not found:
            print("AGENTIC_COORDINATOR needs AGENTIC_GOAL_INTAKE", file=sys.stderr)
            return 2
        if config.providers is not None and config.coordinator is None:
            print("AGENTIC_MODEL_PROVIDERS needs AGENTIC_COORDINATOR", file=sys.stderr)
            return 2
        try:
            book, memory = configure(self._env, self._clock, assigned)
        except (OSError, ValueError):
            print("Goal or memory store unavailable or incompatible", file=sys.stderr)
            return 1
        if found:
            return self._accept(book, found, config, memory)
        if config.inspect:
            self._inspect(book, config.synthetic)
        else:
            self._wait()
        return 0

    @staticmethod
    def _clock():
        return datetime.now(timezone.utc)

    def _accept(self, book, found, config, memory):
        import asyncio
        from ..goal_lifecycle.operator_intake import OperatorIntake

        def log(line):
            print(line, flush=True)

        try:
            intake = OperatorIntake(book, found, self._clock, log=log)
        except (OSError, ValueError):
            print("Stored goals do not match the goal intake configuration", file=sys.stderr)
            return 1

        async def wait():
            stopped = asyncio.Event()
            for sig in (signal.SIGTERM, signal.SIGINT):
                asyncio.get_running_loop().add_signal_handler(sig, stopped.set)
            print("Agentic Orchestrator running (observe-only)", flush=True)
            await stopped.wait()

        async def run():
            reviews = self._coordinator(config, book, log, memory)
            async with intake.listen(), asyncio.TaskGroup() as group:
                worker = group.create_task(reviews.run()) if reviews else None
                if config.inspect:
                    from ..observation.inspection import serve
                    await serve(book, config.synthetic, reviews.status if reviews else None)
                else:
                    await wait()
                if worker:
                    worker.cancel()

        try:
            asyncio.run(run())
        except _Invalid:
            print("Invalid coordinator configuration", file=sys.stderr)
            return 2
        return 0

    @staticmethod
    def _coordinator(config, book, log, memory):
        """Build the optional review loop, or return None when it is not configured."""
        if config.coordinator is None:
            return None
        from ..observation.metrics import load_file
        from .coordinator import configure as coordinate
        try:
            providers = None
            if config.providers is not None:
                from ..reasoning.providers.configuration import configure as external
                providers = external(load_file(config.providers, MAX_FILE))
            return coordinate(load_file(config.coordinator, MAX_FILE), book, log=log,
                              memory=memory, providers=providers)
        except (OSError, TypeError, ValueError) as exc:
            raise _Invalid from exc

    @staticmethod
    def _inspect(book, synthetic):
        import asyncio
        from ..observation.inspection import serve

        asyncio.run(serve(book, synthetic))

    @staticmethod
    def _wait():
        # Block shutdown signals before announcing readiness so none are lost.
        shutdown = {signal.SIGINT, signal.SIGTERM}
        signal.pthread_sigmask(signal.SIG_BLOCK, shutdown)
        print("Agentic Orchestrator running (observe-only)", flush=True)
        signal.sigwait(shutdown)
