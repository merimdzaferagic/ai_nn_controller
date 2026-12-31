"""How the parts of the service are ordered, built, started, stopped and undone."""

import asyncio

import pytest

from agentic_orchestrator.runtime.assembly import Assembly, Part


class Thing:
    def __init__(self, name, said, **given):
        self.name, self.said, self.given = name, said, given
        said.append(f"build {name}")

    async def run(self):
        self.said.append(f"run {self.name}")
        try:
            await asyncio.sleep(60)
        finally:
            self.said.append(f"stop {self.name}")

    def close(self):
        self.said.append(f"close {self.name}")


def parts(said, **needs):
    return [Part(name, lambda name=name, **given: Thing(name, said, **given), tuple(wanted), run=Thing.run, close=Thing.close)
            for name, wanted in needs.items()]


def test_parts_are_built_in_the_order_of_their_needs_and_receive_them():
    said = []
    built = Assembly(parts(said, loop=["book", "eyes"], eyes=["book"], book=[])).build()
    assert said == ["build book", "build eyes", "build loop"] and built.names == ("book", "eyes", "loop")
    assert built["loop"].given == {"book": built["book"], "eyes": built["eyes"]} and "twin" not in built


@pytest.mark.parametrize("needs, words", [
    ({"a": ["b"]}, "a needs b"), ({"a": ["b"], "b": ["a"]}, "need each other")])
def test_an_impossible_order_is_refused_before_anything_is_built(needs, words):
    said = []
    with pytest.raises(ValueError, match=words):
        Assembly(parts(said, **needs)).build()
    with pytest.raises(ValueError, match="twice"):
        Assembly(parts(said, a=[]) * 2)
    assert said == []


def test_a_failure_undoes_what_was_built_in_reverse_and_is_not_hidden():
    said = []

    def broken(**_):
        raise OSError("no store")
    with pytest.raises(OSError, match="no store"):
        Assembly([*parts(said, a=[], b=["a"]), Part("c", broken, ("b",)), *parts(said, d=["c"])]).build()
    assert said == ["build a", "build b", "close b", "close a"]


def test_parts_stop_in_reverse_order():
    said = []

    async def go():
        async def soon():
            said.append("ready")
            await asyncio.sleep(0.02)
        await Assembly(parts(said, a=[], b=["a"])).build().run(soon)
    asyncio.run(go())
    assert said[2:] == ["run a", "run b", "ready", "stop b", "stop a", "close b", "close a"]


def test_a_part_that_fails_stops_the_others_and_is_reported():
    said = []

    async def fail(self):
        raise RuntimeError("broken")

    async def go():
        built = Assembly([*parts(said, a=[]), Part("b", lambda **_: 1, ("a",), run=fail)]).build()
        await built.run(lambda: asyncio.sleep(60))
    with pytest.raises(RuntimeError, match="broken"):
        asyncio.run(asyncio.wait_for(go(), 5))
    assert said[-2:] == ["stop a", "close a"]


def test_a_part_may_finish_early_and_cancellation_still_cleans_up():
    said = []

    async def go():
        async def short(_):
            return None
        built = Assembly([*parts(said, a=[]), Part("b", lambda **_: 1, ("a",), run=short)]).build()
        task = asyncio.create_task(built.run(lambda: asyncio.sleep(60)))
        await asyncio.sleep(0.05)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(go())
    assert said[-2:] == ["stop a", "close a"]


def test_a_part_that_listens_is_open_before_later_parts_run():
    from contextlib import asynccontextmanager
    said = []

    class Door:
        @asynccontextmanager
        async def listen(self):
            said.append("open")
            yield
            said.append("shut")

    async def go():
        built = Assembly([Part("door", lambda **_: Door(), listen=Door.listen), *parts(said, a=["door"])]).build()
        await built.run(lambda: asyncio.sleep(0.02))
    asyncio.run(go())
    assert said == ["build a", "open", "run a", "stop a", "shut", "close a"]
