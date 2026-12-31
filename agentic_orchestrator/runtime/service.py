"""Observe-only service lifecycle. Loaded only after the service is enabled."""

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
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
    context: str | None = None
    reviews: str | None = None

    @classmethod
    def from_env(cls, env):
        values = [env.get(name, "false")
                  for name in ("AGENTIC_INSPECTION", "AGENTIC_SYNTHETIC_MCP")]
        if any(value not in ("true", "false") for value in values) or values == ["false", "true"]:
            raise ValueError("invalid inspection configuration")
        return cls(*(value == "true" for value in values), env.get("AGENTIC_GOAL_INTAKE"),
                   env.get("AGENTIC_COORDINATOR"), env.get("AGENTIC_MODEL_PROVIDERS"),
                   env.get("AGENTIC_NETWORK_CONTEXT"), env.get("AGENTIC_CONTEXT_REVIEWS"))


class _Invalid(Exception):
    """A configuration that cannot be used. The cause is not printed."""


class Service:
    """One process lifetime. Accepts goals only through the optional operator intake.

    skills maps names to factories, for trusted code that adds skills to the context reviews.
    """

    def __init__(self, env, *, skills=None):
        self._env, self._skills = env, skills

    def run(self):
        """Return the process exit code."""
        if "AGENTIC_CONFIG" in self._env:
            return self._experiment()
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
        if config.reviews is not None and None in (config.coordinator, config.context):
            print("AGENTIC_CONTEXT_REVIEWS needs AGENTIC_COORDINATOR and AGENTIC_NETWORK_CONTEXT",
                  file=sys.stderr)
            return 2
        try:
            context = self._context(config)
        except (OSError, ValueError):
            print("Invalid network context configuration", file=sys.stderr)
            return 2
        try:
            book, memory = configure(self._env, self._clock, assigned)
        except (OSError, ValueError):
            print("Goal or memory store unavailable or incompatible", file=sys.stderr)
            return 1
        if found:
            return self._accept(book, found, config, memory, context)
        if context:
            self._observe(book, config, context)
        elif config.inspect:
            self._inspect(book, config.synthetic)
        else:
            self._wait()
        return 0

    def _experiment(self):
        """Run what one configuration file describes."""
        import asyncio
        from ..config.legacy import SWITCH, chosen
        from ..config.resolve import load

        def refuse(why):
            print(f"Invalid configuration: {why}", file=sys.stderr)
            return 2

        try:
            settings = load(chosen(self._env))
        except OSError:
            return refuse("the file cannot be read")
        except ValueError as exc:    # these texts name settings, never values
            return refuse(exc)
        if not settings.enabled:
            if self._env.get(SWITCH) == "true":
                print(f"{SWITCH} is true, but the configuration file says enabled: false", file=sys.stderr)
                return 2
            print("Agentic Orchestrator disabled")
            return 0
        from ..config.fields import Invalid
        from .experiment import Experiment
        try:
            parts = Experiment(settings, env=self._env, log=self._log).build()
        except Invalid as exc:
            return refuse(exc)
        except (OSError, ValueError):
            print("A store is unavailable or does not fit the configuration", file=sys.stderr)
            return 1

        async def wait():
            if not settings.inspection:
                return await self._stopped()
            from ..observation.inspection import serve
            await serve(parts["goals"], False, *(parts[name].status if name in parts else None
                                                 for name in ("loop", "context")))

        asyncio.run(parts.run(wait))
        return 0

    @staticmethod
    def _clock():
        return datetime.now(timezone.utc)

    @staticmethod
    def _log(line):
        print(line, flush=True)

    @classmethod
    def _context(cls, config):
        """Build the optional network context, or return None when it is not configured."""
        if config.context is None:
            return None
        from ..context.service import configure as describe
        from ..observation.metrics import load_file
        return describe(load_file(config.context, MAX_FILE), log=cls._log)

    @staticmethod
    async def _stopped():
        """Say that the service runs, then wait for a signal to stop."""
        import asyncio
        stopped = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            asyncio.get_running_loop().add_signal_handler(sig, stopped.set)
        print("Agentic Orchestrator running (observe-only)", flush=True)
        await stopped.wait()

    def _observe(self, book, config, context):
        """Build the network context beside the plain service."""
        import asyncio

        async def run():
            async with asyncio.TaskGroup() as group:
                worker = group.create_task(context.run())
                if config.inspect:
                    from ..observation.inspection import serve
                    await serve(book, config.synthetic, context=context.status)
                else:
                    await self._stopped()
                worker.cancel()

        asyncio.run(run())

    def _accept(self, book, found, config, memory, context):
        import asyncio
        from ..goal_lifecycle.operator_intake import OperatorIntake

        try:
            intake = OperatorIntake(book, found, self._clock, log=self._log)
        except (OSError, ValueError):
            print("Stored goals do not match the goal intake configuration", file=sys.stderr)
            return 1

        async def run():
            asked, reviews = self._coordinator(config, book, self._log, memory, context)
            async with intake.listen(), asyncio.TaskGroup() as group:
                workers = [group.create_task(part.run()) for part in (reviews, context, asked) if part]
                if config.inspect:
                    from ..observation.inspection import serve
                    await serve(book, config.synthetic, reviews.status if reviews else None,
                                context.status if context else None)
                else:
                    await self._stopped()
                for worker in workers:
                    worker.cancel()

        try:
            asyncio.run(run())
        except _Invalid:
            print("Invalid coordinator configuration", file=sys.stderr)
            return 2
        return 0

    def _coordinator(self, config, book, log, memory, context):
        """Build the optional parts (context reviews, review loop), each None if not configured."""
        if config.coordinator is None:
            return None, None
        from ..observation.metrics import load_file
        from .coordinator import ADVISERS, configure as coordinate
        try:
            document = load_file(config.coordinator, MAX_FILE)
            asked, options = None, {"memory": memory}
            if config.reviews is not None:
                asked = self._reviews(config, document, book, context)
                options |= {"advisers": {**ADVISERS, "context": asked}, "observer": asked}
            elif config.providers is not None:
                from ..reasoning.providers.configuration import configure as external
                options["providers"] = external(load_file(config.providers, MAX_FILE))
            return asked, coordinate(document, book, log=log, **options)
        except (OSError, TypeError, ValueError) as exc:
            raise _Invalid from exc

    def _reviews(self, config, document, book, context):
        """Let the loop ask with the network context."""
        from ..observation.metrics import load_file
        from .context_reviews import configure as ask
        providers = None
        if config.providers is not None:
            from ..reasoning.providers.context_provider import configure as external
            providers = partial(external, load_file(config.providers, MAX_FILE))
        return ask(load_file(config.reviews, MAX_FILE), document, book, context,
                   providers=providers, skills=self._skills)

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
