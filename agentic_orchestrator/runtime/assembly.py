"""Builds the parts of the service in the order of their needs, and stops them in reverse.

A part names what it needs and receives exactly that. What is not listed is never built, imported
or started, so an optional part that is off leaves no trace.
"""

import asyncio
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any, Callable

STOPPING = 2    # seconds that one part has before the next one is stopped too


@dataclass(frozen=True, slots=True)
class Part:
    """build receives the needed parts by name. The other functions receive what it returned.

    listen returns an async context manager that opens before later parts run. run works until it
    is cancelled or done. close frees what build took, also if another part could not be built.
    """

    name: str
    build: Callable[..., Any]
    needs: tuple[str, ...] = ()
    listen: Callable[[Any], Any] | None = None
    run: Callable[[Any], Any] | None = None
    close: Callable[[Any], None] | None = None


class Assembly:
    def __init__(self, parts):
        parts = tuple(parts)
        self._parts = {part.name: part for part in parts}
        if len(self._parts) != len(parts):
            raise ValueError("a part is listed twice")
        for part in parts:
            for need in part.needs:
                if need not in self._parts:
                    raise ValueError(f"{part.name} needs {need}")
        # As listed where the needs allow it, so the order depends on nothing else.
        order, waiting = [], list(self._parts)
        while waiting:
            name = next((n for n in waiting if set(self._parts[n].needs) <= set(order)), None)
            if name is None:
                raise ValueError("two parts need each other")
            waiting.remove(name)
            order.append(name)
        self._names, self._built, self._used = tuple(order), {}, False

    @property
    def names(self):
        return self._names

    @property
    def needs(self):
        """Return {part: the parts that it receives}, in the order of building."""
        return {name: self._parts[name].needs for name in self._names}

    def __getitem__(self, name):
        return self._built[name]

    def __contains__(self, name):
        return name in self._built

    def build(self):
        """Build every part once. A failure undoes the parts before it and is passed on."""
        if self._used:
            raise ValueError("an assembly is built once")
        self._used = True
        try:
            for name in self._names:
                part = self._parts[name]
                self._built[name] = part.build(**{need: self._built[need] for need in part.needs})
        except BaseException:
            self._close()
            raise
        return self

    def _close(self):
        for name in reversed(self._names):
            close = self._parts[name].close
            if close and name in self._built:
                close(self._built[name])

    async def run(self, until):
        """Run every part until the given function has returned, or until one of them fails."""
        failed = asyncio.get_running_loop().create_future()

        def ended(task):
            if not task.cancelled() and task.exception() and not failed.done():
                failed.set_exception(task.exception())

        tasks = []
        try:
            async with AsyncExitStack() as doors:
                try:
                    for name in self._names:
                        part = self._parts[name]
                        if part.listen:
                            await doors.enter_async_context(part.listen(self._built[name]))
                        if part.run:
                            tasks.append(asyncio.create_task(part.run(self._built[name]), name=name))
                            tasks[-1].add_done_callback(ended)
                    waiting = asyncio.create_task(until())
                    tasks.append(waiting)
                    waiting.add_done_callback(ended)
                    await asyncio.wait({waiting, failed}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in reversed(tasks):
                        task.cancel()
                        await asyncio.wait({task}, timeout=STOPPING)
                    await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._close()
        if failed.done():
            failed.result()
        failed.cancel()
