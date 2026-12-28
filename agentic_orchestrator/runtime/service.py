"""Observe-only service lifecycle. Loaded only after the service is enabled."""

from dataclasses import dataclass
from datetime import datetime, timezone
import signal
import sys

from .composition import configure


@dataclass(frozen=True, slots=True)
class ServiceConfig:
    inspect: bool
    synthetic: bool
    intake: str | None = None

    @classmethod
    def from_env(cls, env):
        values = [env.get(name, "false")
                  for name in ("AGENTIC_INSPECTION", "AGENTIC_SYNTHETIC_MCP")]
        if any(value not in ("true", "false") for value in values) or values == ["false", "true"]:
            raise ValueError("invalid inspection configuration")
        return cls(*(value == "true" for value in values), env.get("AGENTIC_GOAL_INTAKE"))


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
        try:
            book, _memory = configure(self._env, self._clock, assigned)
        except (OSError, ValueError):
            print("Goal or memory store unavailable or incompatible", file=sys.stderr)
            return 1
        if found:
            return self._accept(book, found, config)
        if config.inspect:
            self._inspect(book, config.synthetic)
        else:
            self._wait()
        return 0

    @staticmethod
    def _clock():
        return datetime.now(timezone.utc)

    def _accept(self, book, found, config):
        import asyncio
        from ..goal_lifecycle.operator_intake import OperatorIntake

        def log(line):
            print(line, flush=True)

        try:
            intake = OperatorIntake(book, found, self._clock, log=log)
        except (OSError, ValueError):
            print("Stored goals do not match the goal intake configuration", file=sys.stderr)
            return 1

        async def run():
            if config.inspect:
                from ..observation.inspection import serve
                async with intake.listen():
                    await serve(book, config.synthetic)
                return
            stopped = asyncio.Event()
            for sig in (signal.SIGTERM, signal.SIGINT):
                asyncio.get_running_loop().add_signal_handler(sig, stopped.set)
            async with intake.listen():
                print("Agentic Orchestrator running (observe-only)", flush=True)
                await stopped.wait()

        asyncio.run(run())
        return 0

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
