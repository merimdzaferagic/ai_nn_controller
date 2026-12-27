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

    @classmethod
    def from_env(cls, env):
        values = [env.get(name, "false") for name in ("AGENTIC_INSPECTION", "AGENTIC_SYNTHETIC_MCP")]
        if any(value not in ("true", "false") for value in values) or values == ["false", "true"]:
            raise ValueError("invalid inspection configuration")
        return cls(*(value == "true" for value in values))


class Service:
    """One process lifetime. Holds no assignments and accepts no goals."""

    def __init__(self, env):
        self._env = env

    def run(self):
        """Return the process exit code."""
        try:
            config = ServiceConfig.from_env(self._env)
        except ValueError:
            print("Invalid inspection configuration", file=sys.stderr)
            return 2
        try:
            book, _memory = configure(self._env, lambda: datetime.now(timezone.utc), {})
        except (OSError, ValueError):
            print("Goal or memory store unavailable or incompatible", file=sys.stderr)
            return 1
        if config.inspect:
            self._inspect(book, config.synthetic)
        else:
            self._wait()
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
