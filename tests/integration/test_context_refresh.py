"""Refreshing: what counts as gone, what is only out of reach, and what may still be relied on."""

import asyncio
from dataclasses import replace
import json

import pytest

from agentic_orchestrator.context import refresh as r
from agentic_orchestrator.context import service as s
from agentic_orchestrator.context.contracts import Claim, Controller, Gap
from agentic_orchestrator.context.discovery import App, Discovery, Tool
from test_context_service import Clock, Local, stop

EMPTY = '{"properties":{},"required":[],"type":"object"}'
OTHER = '{"properties":{"x":{"type":"number"}},"required":[],"type":"object"}'


def app(name="Demo", *nodes, hold=EMPTY, state="running"):
    nodes = nodes or ("3",)
    measured = json.dumps({"properties": {"node_id": {"description": "f", "enum": [int(n) for n in nodes], "type": "integer"}},
                           "required": [], "type": "object"}, separators=(",", ":"))
    return App(name, state, tuple((n, ("level",)) for n in nodes), (), (
        Tool(f"{name}_get_state", "state", EMPTY), Tool(f"{name}_set_state", "state", EMPTY),
        Tool(f"{name}_get_measurements", "measurement", measured), Tool(f"{name}_hold", "agent_controlled", hold)))


def seen(*apps, gaps=(), run="run-1", name="lab", status=None):
    """An answer without times. The source adds them when it is asked."""
    rows = [(f"controller:{name}", reason) if ":" not in reason else tuple(reason.rsplit("=", 1)) for reason in gaps]
    if run is None:
        rows.append((f"controller:{name}", "no-instance"))
    status = status or ("partial" if rows else "complete")
    return Discovery(Controller(name, "http://a", "synthetic", "bench", Claim(name, "observed", 0, 1), run), apps,
                     tuple(Gap(*row) for row in sorted(rows)), status)


DOWN = seen(gaps=("connection",), run=None, status="unavailable")


class Site(Local):
    """Gives whatever `now` holds, stamped with the time."""

    def __init__(self, clock, now, name="lab"):
        super().__init__(None, name=name)
        self.clock, self.now, self.gate = clock, now, None

    async def discover(self):
        self.asked += 1
        if self.gate:
            await self.gate.wait()
        if isinstance(self.now, BaseException):
            raise self.now
        up = "unavailable" if self.now.status == "unavailable" else "available"
        at = self.clock()
        return replace(self.now, controller=replace(self.now.controller, claim=Claim(
            self.name, "observed", at, at + 60, availability=up)))


class World:
    """A running service whose refreshes happen only when a test asks for one."""

    def __init__(self, *first, catalogue=None, **limits):
        self.clock, self.lines = Clock(), []
        self.sites = [Site(self.clock, found, found.controller.name) for found in first]
        self.service = s.NetworkContextService(
            self.sites, catalogue, environment=("synthetic", "bench"), clock=self.clock,
            log=lambda line: self.lines.append(json.loads(line)), chance=lambda: 0.0,
            limits=s.Limits(**{"attempts": 3, "retry": 0.05, "every": 1000, "most": 1000} | limits))

    async def __aenter__(self):
        self.task = asyncio.create_task(self.service.run())
        await asyncio.wait_for(self.service.first(), 5)
        return self

    async def __aexit__(self, *_):
        await stop(self.task)

    async def see(self, *now, after=1):
        self.clock.now += after
        for site, found in zip(self.sites, now):
            site.now = found
        asked = self.sites[0].asked
        self.service.wake()
        async with asyncio.timeout(5):
            while self.sites[0].asked == asked or self.service.refreshing:
                await asyncio.sleep(0.001)
        return self.service


def run(work):
    asyncio.run(asyncio.wait_for(work, 20))


def names(service):
    return {a.name for a in service.snapshot(partial=True).applications}


HOLD, DEMO = "operation:lab:Demo:Demo_hold", "application:lab:Demo"


# Appearing, disappearing and changing

def test_apps_nodes_and_operations_come_and_go():
    async def go():
        async with World(seen(app())) as w:
            assert names(w.service) == {"Demo"}
            await w.see(seen(app("Demo", "3", "4"), app("New")))
            assert names(w.service) == {"Demo", "New"} and w.service.state == "ready"
            assert w.service.status()["changes"]["added"] > 0
            await w.see(seen(app("New")))
            assert names(w.service) == {"New"} and w.service.state == "ready"
            assert [n.node for n in w.service.snapshot().nodes] == ["3"]
            assert w.service.snapshot().find(HOLD) is None
            assert [line["generation"] for line in w.lines] == [1, 2, 3]
    run(go())


def test_the_same_content_is_no_change():
    async def go():
        async with World(seen(app())) as w:
            basis, digest = w.service.basis(HOLD), w.service.status()["digest"]
            await w.see(seen(app()))
            status = w.service.status()
            assert status["digest"] == digest and status["changes"] == {} and len(w.lines) == 1
            assert w.service.objections(basis) == ()
            assert w.service.snapshot().created_at == w.clock.now
    run(go())


@pytest.mark.parametrize("later,reason", [
    (seen(app(hold=OTHER)), "changed"), (seen(app(state="paused")), "changed"), (seen(app("Other")), "gone"),
    (seen(app(), run="run-2"), "changed"), (seen(app(), run=None), "changed")])
def test_what_a_turn_relied_on_no_longer_stands(later, reason):
    async def go():
        async with World(seen(app())) as w:
            basis = w.service.basis(HOLD)
            await w.see(later)
            assert reason in {why for _, why in w.service.objections(basis, partial=True)}
    run(go())


def test_a_change_elsewhere_does_not_matter():
    async def go():
        async with World(seen(app(), app("Other"))) as w:
            basis = w.service.basis(HOLD)
            await w.see(seen(app(), app("Other", hold=OTHER)))
            assert w.service.objections(basis) == ()
    run(go())


def test_an_app_that_went_and_came_back_is_not_the_old_one():
    async def go():
        async with World(seen(app(), app("Other"))) as w:
            basis = w.service.basis(HOLD)
            await w.see(seen(app("Other")))
            await w.see(seen(app(), app("Other")))
            assert (DEMO, "changed") in w.service.objections(basis)
            assert w.service.objections(w.service.basis(HOLD)) == ()
    run(go())


def test_a_schema_that_changes_during_a_turn_is_noticed_before_its_end():
    async def go():
        async with World(seen(app())) as w:
            before, basis = w.service.snapshot(), w.service.basis(HOLD)
            await w.see(seen(app(hold=OTHER)))
            assert before.find(HOLD).schema == EMPTY    # the turn's own copy never changes
            assert (HOLD, "changed") in w.service.objections(basis)
    run(go())


# Out of reach is not gone

@pytest.mark.parametrize("later", [
    seen(app("Other"), gaps=("timeout",)), seen(app("Other"), gaps=("too-many-apps",)),
    seen(app("Other"), gaps=("changed",))])
def test_a_list_that_was_cut_off_deletes_nothing_and_confirms_nothing(later):
    async def go():
        async with World(seen(app())) as w:
            basis = w.service.basis(HOLD)
            await w.see(later)
            assert w.service.state == "partial" and names(w.service) == {"Demo", "Other"}
            kept = w.service.snapshot(partial=True).find(HOLD)
            assert (kept.claim.availability, kept.claim.at) == ("unavailable", 1000.0)
            assert (HOLD, "lost") in w.service.objections(basis, partial=True)
            with pytest.raises(ValueError):
                w.service.basis(HOLD, partial=True)
            await w.see(seen(app()))    # the same run says that it was there all the time
            assert w.service.state == "ready" and names(w.service) == {"Demo"}
            assert w.service.objections(basis) == ()
    run(go())


def test_an_app_that_cannot_be_read_keeps_what_was_known():
    async def go():
        async with World(seen(app(), app("Other"))) as w:
            await w.see(seen(App("Demo", "running"), app("Other"), gaps=("application:lab:Demo=timeout",)))
            found = w.service.snapshot(partial=True)
            assert found.find(DEMO).claim.availability == "available"
            assert found.find(HOLD).claim.availability == "unavailable"
            assert found.find("measurement:lab:Demo:3:level").claim.availability == "unavailable"
            await w.see(seen(replace(app(), tools=app().tools[:3]), app("Other")))
            assert w.service.snapshot(partial=True).find(HOLD) is None    # read completely, and not there
    run(go())


def test_an_outage_is_unavailable_at_once_and_recovers():
    async def go():
        async with World(seen(app())) as w:
            basis = w.service.basis(HOLD)
            await w.see(DOWN, after=5)
            assert w.service.state == "unavailable" and w.service.snapshot(partial=True) is None
            assert w.service.objections(basis, partial=True) == (("context", "unavailable"),)
            known, status = w.service.last_known(), w.service.status()
            assert known.find(HOLD) and status["last_known"] == {"generation": 1, "age": 5.0}
            await w.see(seen(app()))
            assert w.service.state == "ready" and w.service.objections(basis) == ()
            await w.see(DOWN)
            await w.see(seen(app(), run="run-2"))
            assert (HOLD, "changed") in w.service.objections(basis)
    run(go())


def test_without_an_instance_an_outage_may_hide_a_restart():
    async def go():
        async with World(seen(app(), run=None)) as w:
            basis = w.service.basis(HOLD, partial=True)
            await w.see(seen(app(), run=None))
            assert w.service.objections(basis, partial=True) == ()
            await w.see(DOWN)
            await w.see(seen(app(), run=None))
            assert (HOLD, "changed") in w.service.objections(basis, partial=True)
    run(go())


def test_one_controller_out_of_reach_leaves_the_other_usable():
    async def go():
        async with World(seen(app()), seen(app("Far"), name="far")) as w:
            near, far = w.service.basis(HOLD), w.service.basis("operation:far:Far:Far_hold")
            down = seen(gaps=("connection",), run=None, name="far", status="unavailable")
            await w.see(seen(app()), down)
            assert w.service.state == "partial" and w.service.objections(near, partial=True) == ()
            assert ("operation:far:Far:Far_hold", "lost") in w.service.objections(far, partial=True)
            assert w.service.objections(near) == (("context", "unavailable"),)    # not asked for partial
            await w.see(seen(app()), down, after=1000)
            assert names(w.service) == {"Demo"}    # what is too old to mean anything is dropped
    run(go())


def test_another_run_of_the_controller_ends_what_was_known_about_the_last_one():
    async def go():
        async with World(seen(app(), app("Old"))) as w:
            await w.see(seen(app(), gaps=("timeout",), run="run-2"))
            assert names(w.service) == {"Demo"}
    run(go())


def test_a_profile_that_runs_out_changes_the_meaning():
    import hashlib
    from agentic_orchestrator.context.semantics import SemanticCatalogue
    raw = json.dumps({"schema": "network-profile/1", "profile": "p", "revision": "1.0.0", "controller": "lab",
                      "environment_type": "synthetic", "environment_id": "bench", "valid_from": 0, "valid_until": 1030,
                      "nodes": [{"node": "3", "domain": "dummy"}]})
    catalogue = SemanticCatalogue.build([{"name": "dummy"}], [(raw, hashlib.sha256(raw.encode()).hexdigest())])

    async def go():
        async with World(seen(app()), catalogue=catalogue) as w:
            basis = w.service.basis("node:lab:3")
            assert w.service.snapshot().valid_until == 1030 and w.service.objections(basis) == ()
            await w.see(seen(app()), after=31)
            assert w.service.state == "partial"
            assert {why for _, why in w.service.objections(basis, partial=True)} == {"gone"}
    run(go())


# While a refresh is running

def test_readers_see_the_old_or_the_new_context_and_never_a_mixture():
    async def go():
        async with World(seen(app())) as w:
            site, old = w.sites[0], w.service.snapshot()
            site.gate, site.now, asked = asyncio.Event(), seen(app("New")), site.asked
            for _ in range(5):
                w.service.wake()
            while site.asked == asked:
                await asyncio.sleep(0.001)
            assert w.service.refreshing and w.service.snapshot() is old
            site.gate.set()
            while w.service.refreshing:
                assert names(w.service) in ({"Demo"}, {"New"})
                await asyncio.sleep(0)
            assert names(w.service) == {"New"}
            await asyncio.sleep(0.2)
            assert site.asked <= asked + 2    # many requests, at most one more read
    run(go())


def test_cancelling_during_a_refresh_leaves_nothing_usable():
    async def go():
        w = World(seen(app()))
        async with w:
            basis = w.service.basis(HOLD)
            w.sites[0].gate = asyncio.Event()
            w.service.wake()
            await asyncio.sleep(0.1)
            assert w.service.refreshing
        assert w.service.state == "unavailable" and w.sites[0].closed == 1 and not w.service.refreshing
        assert w.service.objections(basis, partial=True) == (("context", "unavailable"),)
        assert w.service.last_known() is None
    run(go())


# When to look again

def test_it_refreshes_by_itself_before_the_context_expires():
    async def go():
        w = World(seen(app()), every=0.05)
        async with w:
            await asyncio.sleep(0.4)
            assert 3 <= w.sites[0].asked <= 9 and w.service.state == "ready" and len(w.lines) == 1
    run(go())


def test_failures_slow_down_and_end_and_a_request_starts_again():
    async def go():
        async with World(seen(app()), every=0.05) as w:
            w.sites[0].now = RuntimeError("x")
            await asyncio.sleep(0.8)
            asked = w.sites[0].asked
            await asyncio.sleep(0.4)
            status = w.service.status()
            assert w.sites[0].asked == asked and (status["reason"], status["given_up"], status["failures"]) == ("failed", True, 3)
            await w.see(seen(app()))
            assert w.service.state == "ready" and (w.service.given_up, w.service.status()["failures"]) == (False, 0)
    run(go())


def test_the_pause_doubles_up_to_a_limit_and_varies():
    limits = s.Limits(retry=2, every=20, most=100)
    pause = lambda failures, usable=False, left=0, chance=0.0: r.pause(limits, failures, usable, left, chance)
    assert [pause(n) for n in (1, 2, 3, 6, 7, 90)] == [2, 4, 8, 64, 100, 100]
    assert pause(0, True, 1000) == 20 and pause(0, True, 10) == 5 and pause(0, True, 1) == 2
    assert pause(1, True, 1000) == 2 and pause(90, True, 1000) == 20    # part of it is missing
    assert pause(3, chance=1.0) == 8 * 0.8 and pause(0, True, 1000, 0.5) == 18


@pytest.mark.parametrize("wrong", [{"every": 0}, {"most": 1, "every": 20}, {"remember": -1}, {"every": 3601}, {"remember": True}])
def test_limits_are_checked(wrong):
    with pytest.raises(ValueError):
        s.Limits(**wrong)


def test_a_basis_needs_something_current():
    async def go():
        async with World(seen(app())) as w:
            for refs in ((), ("operation:lab:Demo:none",), (HOLD, "x"), (f"gap:{DEMO}:x",)):
                with pytest.raises(ValueError):
                    w.service.basis(*refs)
            assert dict(w.service.basis(HOLD).entries).keys() >= {HOLD, DEMO, "controller:lab"}
            w.clock.now += 60
            assert w.service.objections(r.Basis(("x",), (("x", 1),))) == (("context", "unavailable"),)
    run(go())
