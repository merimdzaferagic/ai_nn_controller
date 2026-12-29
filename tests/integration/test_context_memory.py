"""What is remembered of the context: history only, bounded, optional and never current again."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys

import pytest

from agentic_orchestrator.context import contracts as c
from agentic_orchestrator.context import memory as m
from agentic_orchestrator.context import service as s
from agentic_orchestrator.context import storage
from agentic_orchestrator.context.graph import graph
from agentic_orchestrator.context.semantics import SemanticCatalogue
from test_context_refresh import DOWN, World, app, run, seen
from test_context_service import Clock, Server, config, finish, inspect, launch, save, world
from test_coordinator import eventually

BENCH = "synthetic", "bench"
DAY = 86400


def snap(*apps, at=1000.0, generation=1, away=(), instance="run-1"):
    up, down = (c.Claim("lab", "observed", at, at + 60, availability=a) for a in ("available", "unavailable"))
    return c.snapshot(generation, at, at + 60,
                      controllers=(c.Controller("lab", "http://a", *BENCH, up, instance),),
                      applications=tuple(c.Application("lab", a, down if a in away else up) for a in apps or ("Demo",)))


def catalogue(unit="dB", revision="1.0.0"):
    raw = json.dumps({"schema": "network-profile/1", "profile": "dummy", "revision": revision, "controller": "lab",
                      "environment_type": "synthetic", "environment_id": "bench", "valid_from": 0, "valid_until": 9000,
                      "metrics": [{"app": "Demo", "node": "3", "name": "level", "domain": "dummy", "quantity": "any", "unit": unit}]})
    return SemanticCatalogue.build([{"name": "dummy", "quantities": {"any": ["dB", "percent"]}}],
                                   [(raw, hashlib.sha256(raw.encode()).hexdigest())])


def memory(path=None, clock=None, place=BENCH, **options):
    return m.ContextMemory(place, None if path is None else storage.open_store(str(path)), clock=clock or Clock(), **options)


# Revisions

def test_only_a_change_of_content_makes_a_revision():
    clock = Clock()
    kept = memory(clock=clock)
    assert kept.revisions() == () and kept.record(snap()) == "new"
    clock.now += 10
    assert kept.record(snap(at=1010.0, generation=2)) == "same"
    clock.now += 10
    assert kept.record(snap("Demo", "New", at=1020.0, generation=3)) == "new"
    clock.now += 10
    assert kept.record(snap(at=1030.0, generation=4)) == "new"    # back to the first content is a change too
    assert [(r.changes, r.first_seen) for r in kept.revisions()] == [
        ((), 1000.0), ((("added", 1),), 1020.0), ((("removed", 1),), 1030.0)]
    assert kept.revisions()[0].digest == snap().digest == kept.revisions()[2].digest


def test_a_new_run_of_a_controller_is_a_change():
    kept = memory()
    kept.record(snap())
    assert kept.record(snap(instance="run-2")) == "new" and kept.revisions()[1].changes == (("changed", 1),)


def test_what_was_out_of_reach_stays_recognizable():
    kept = memory()
    kept.record(snap("Demo", "New", away=("New",)))
    assert kept.revisions()[0].out_of_reach == ("application:lab:New",)


@pytest.mark.parametrize("stored", [False, True])
def test_nothing_that_is_read_back_is_current(tmp_path, stored):
    kept = memory(tmp_path if stored else None)
    kept.record(snap())
    past = kept.revisions()[0].snapshot
    assert [a.name for a in past.applications] == ["Demo"] and past.applications[0].claim.at == 1000.0
    for now in (1000.0, 1000.1, 1030.0):    # its original validity has not even ended
        assert not any(row.claim.current(now) for row in past.records())
        assert now == 1000.0 or not past.current(now)
    with pytest.raises(ValueError):
        graph(past, 1001.0)


def test_no_measured_value_and_no_reading_is_stored(tmp_path):
    kept = memory(tmp_path)
    kept.record(snap())
    doc = json.loads((tmp_path / "context.json").read_text())["payload"]
    assert doc.keys() == {"schema", "environment", "revisions", "profiles", "dropped"}
    assert doc["revisions"][0]["snapshot"].keys() == {f for f in c.Snapshot.__dataclass_fields__}


# Retention

def test_the_number_age_and_size_of_revisions_are_limited(monkeypatch):
    clock = Clock()
    kept = memory(clock=clock, revisions=3, keep=100)
    for n in range(5):
        clock.now += 1
        kept.record(snap(f"App{n}", at=clock.now))
    assert [r.snapshot.applications[0].name for r in kept.revisions()] == ["App2", "App3", "App4"]
    assert kept.status()["dropped"] == 2
    clock.now += 100
    assert kept.revisions() == () and kept.status()["dropped"] == 5
    monkeypatch.setattr(m, "MAX_STORED", 6000)
    for n in range(30):
        clock.now += 1
        kept.record(snap(f"App{n}", at=clock.now))
    assert 1 <= len(kept.revisions()) <= 3 and len(kept.export()) < 6500
    assert kept.revisions()[-1].snapshot.applications[0].name == "App29"


@pytest.mark.parametrize("options", [{"revisions": 0}, {"revisions": True}, {"revisions": 65}, {"keep": 0},
                                     {"keep": 367 * DAY}, {"keep": "1"}])
def test_limits_are_checked(options):
    with pytest.raises(ValueError):
        memory(**options)


def test_everything_can_be_deleted_except_what_was_revoked(tmp_path):
    kept, profile = memory(tmp_path), catalogue().profiles[0]
    kept.approve(catalogue().profiles)
    kept.record(snap())
    kept.revoke(profile.digest)
    assert kept.delete() == 1 and kept.revisions() == ()
    assert memory(tmp_path).revoked == {profile.digest}


# Restart

def test_history_survives_a_restart(tmp_path):
    first = memory(tmp_path)
    first.record(snap())
    again = memory(tmp_path)
    assert again.revisions() == first.revisions() and again.export() == first.export()
    assert again.record(snap()) == "same" and len(again.revisions()) == 1


def test_two_writers_lose_nothing(tmp_path):
    one, two = memory(tmp_path), memory(tmp_path)
    one.record(snap("A"))
    two.record(snap("B"))
    one.record(snap("C"))
    assert [r.snapshot.applications[0].name for r in two.revisions()] == ["A", "B", "C"]


def test_writers_in_other_processes_lose_nothing(tmp_path):
    code = ("import sys; sys.path[:0] = sys.argv[3:]\n"
            "from test_context_memory import memory, snap\n"
            "for n in range(8): memory(sys.argv[1], revisions=64).record(snap(f'{sys.argv[2]}{n}'))\n")
    paths = [p for p in sys.path if p]
    work = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path), name, *paths]) for name in "abc"]
    assert [p.wait(60) for p in work] == [0, 0, 0]
    found = [r.snapshot.applications[0].name for r in memory(tmp_path, revisions=64).revisions()]
    assert sorted(found) == sorted(f"{name}{n}" for name in "abc" for n in range(8))


class Failing(storage.MemoryStore):
    """A store whose writes can fail, and which looks at the reported state while it writes."""

    kept, broken, seen = None, False, None

    def write(self, key, value, tags=None):
        if self.kept:
            self.seen = self.kept.status()["revisions"]
        if self.broken:
            raise OSError("disk full")
        super().write(key, value, tags)


def test_a_failed_write_is_neither_reported_as_stored_nor_forgotten():
    store = Failing()
    kept = store.kept = m.ContextMemory(BENCH, store, clock=Clock())
    kept.record(snap("A"))
    assert store.seen == 0    # not before it is written
    store.broken = True
    with pytest.raises(OSError):
        kept.record(snap("B"))
    assert kept.status()["revisions"] == 1 and kept.status()["digest"] == snap("A").digest
    store.broken = False
    assert kept.record(snap("B")) == "new" and len(kept.revisions()) == 2


def test_a_revocation_holds_in_this_process_even_if_it_cannot_be_stored():
    store = Failing()
    kept, profile = m.ContextMemory(BENCH, store, clock=Clock()), catalogue().profiles[0]
    kept.approve([profile])
    store.broken = True
    with pytest.raises(OSError):
        kept.revoke(profile.digest)
    assert kept.revoked == {profile.digest}
    store.broken = False
    assert kept.revoke(profile.digest) == "accepted" and kept.profiles()[0].revoked_at == 1000.0


# Damage and other versions

def damage(path, change):
    raw = path.read_bytes()
    if callable(change):
        doc = json.loads(raw)
        change(doc["payload"])
        payload = json.dumps(doc["payload"], sort_keys=True, separators=(",", ":")).encode()
        doc["sha256"] = hashlib.sha256(payload).hexdigest()
        raw = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    else:
        raw = change if change is not None else raw[:-20]
    path.write_bytes(raw)
    return raw


@pytest.mark.parametrize("change", [
    None, b"", b"{}", b"[]", b"\xff\xfe",
    lambda p: p.update(schema=2), lambda p: p.update(schema=True), lambda p: p.update(extra=1), lambda p: p.pop("profiles"),
    lambda p: p.update(environment=["synthetic", "hall"]), lambda p: p.update(environment=["physical", "bench"]),
    lambda p: p.update(dropped=-1), lambda p: p["revisions"][0].update(last_seen=1),
    lambda p: p["revisions"][0].update(digest="x"), lambda p: p["revisions"][0]["snapshot"].update(schema="network-context/2"),
    lambda p: p["revisions"][0]["snapshot"].update(valid_until=9e9),
    lambda p: p["revisions"][0]["snapshot"]["applications"][0]["claim"].update(availability="available"),
    lambda p: p.update(revisions=[p["revisions"][0]] * 65), lambda p: p.update(profiles=[{"name": "x"}])])
def test_a_store_that_does_not_fit_is_refused_and_left_alone(tmp_path, change):
    memory(tmp_path).record(snap())
    raw = damage(tmp_path / "context.json", change)
    with pytest.raises(ValueError):
        memory(tmp_path)
    assert (tmp_path / "context.json").read_bytes() == raw


def test_an_unfinished_write_is_ignored(tmp_path):
    memory(tmp_path).record(snap())
    (tmp_path / ".pending").write_bytes(b'{"half":')
    assert len(memory(tmp_path).revisions()) == 1


def test_an_oversized_or_foreign_directory_is_refused(tmp_path, monkeypatch):
    memory(tmp_path).record(snap())
    monkeypatch.setattr(storage, "MAX_FILE", 100)
    with pytest.raises(ValueError):
        memory(tmp_path)
    monkeypatch.undo()
    (tmp_path / "goals.json").write_text("{}")    # never the directory of another store
    with pytest.raises(ValueError):
        memory(tmp_path)
    with pytest.raises(ValueError):
        storage.open_store("relative")
    with pytest.raises(OSError):
        memory(tmp_path / "missing")


def test_a_clock_that_went_back_is_refused(tmp_path):
    memory(tmp_path).record(snap())
    early = Clock()
    early.now = 900.0
    with pytest.raises(ValueError):
        memory(tmp_path, early)


# Reviewed profiles

def test_the_history_of_reviewed_profiles_is_kept(tmp_path):
    clock = Clock()
    kept = memory(tmp_path, clock)
    old, new = catalogue().profiles, catalogue("percent", "1.1.0").profiles
    kept.approve(old)
    clock.now += 5
    kept = memory(tmp_path, clock)
    kept.approve(new)
    found = {p.revision: p for p in kept.profiles()}
    assert (found["1.0.0"].approved_at, found["1.0.0"].withdrawn_at, found["1.0.0"].digest) == (1000.0, 1005.0, old[0].digest)
    assert (found["1.1.0"].approved_at, found["1.1.0"].withdrawn_at) == (1005.0, None)
    kept.approve(old)
    assert {p.revision: p.withdrawn_at for p in kept.profiles()} == {"1.0.0": None, "1.1.0": 1005.0}


def test_a_revoked_profile_stays_revoked_after_a_restart(tmp_path):
    kept, profile = memory(tmp_path), catalogue().profiles[0]
    assert kept.revoke(profile.digest) == "unknown-profile"
    kept.approve([profile])
    assert (kept.revoke(profile.digest), kept.revoke(profile.digest)) == ("accepted", "duplicate")
    later = Clock()
    later.now += 300 * DAY    # retention does not bring it back either
    again = memory(tmp_path, later, keep=1)
    again.approve([profile])
    assert again.revoked == {profile.digest} and again.profiles()[0].revoked_at == 1000.0


# Beside the running service

def service(w, kept, catalogue=None):
    return s.NetworkContextService(w.sites, catalogue, environment=BENCH, clock=w.clock, memory=kept,
                                   log=lambda line: w.lines.append(json.loads(line)), chance=lambda: 0.0,
                                   limits=s.Limits(attempts=3, retry=0.05, every=1000, most=1000))


class Kept(World):
    def __init__(self, *first, kept, catalogue=None):
        super().__init__(*first)
        self.service = service(self, kept, catalogue)

    async def settled(self):
        async with asyncio.timeout(5):
            while self.service.status()["stored"]["state"] == "waiting" or self.service.refreshing:
                await asyncio.sleep(0.001)
        return self.service.status()["stored"]


def test_the_service_records_each_change(tmp_path):
    async def go():
        async with Kept(seen(app()), kept=memory(tmp_path)) as w:
            assert (await w.settled())["revisions"] == 1
            await w.see(seen(app()))
            assert (await w.settled())["revisions"] == 1
            await w.see(seen(app(), app("New")))
            stored = await w.settled()
            assert (stored["state"], stored["revisions"], stored["digest"]) == ("ready", 2, w.service.snapshot().digest)
            await w.see(DOWN)
            assert (await w.settled())["revisions"] == 2    # an outage is no knowledge
    run(go())


def test_after_a_restart_nothing_is_current_until_it_is_discovered_again(tmp_path):
    memory(tmp_path).record(snap())

    async def go():
        async with Kept(DOWN, kept=memory(tmp_path)) as w:
            assert w.service.state == "unavailable" and w.service.snapshot(partial=True) is None and w.service.last_known() is None
            assert (await w.settled())["revisions"] == 1 and "last_known" not in w.service.status()
            with pytest.raises(ValueError):
                w.service.basis("application:lab:Demo", partial=True)
            await w.see(seen(app("Other")))
            assert [a.name for a in w.service.snapshot().applications] == ["Other"]
    run(go())


def test_a_store_that_fails_later_does_not_stop_the_context(tmp_path):
    async def go():
        async with Kept(seen(app()), kept=memory(tmp_path)) as w:
            await w.settled()
            (tmp_path / "context.json").write_bytes(b"broken")
            await w.see(seen(app(), app("New")))
            assert (await w.settled())["state"] == "failed" and w.service.state == "ready"
            assert (tmp_path / "context.json").read_bytes() == b"broken"
            assert [line["stored"] for line in w.lines if "stored" in line] == ["failed"]
    run(go())


def test_a_revoked_profile_no_longer_describes_anything(tmp_path):
    reviewed, level = catalogue(), "measurement:lab:Demo:3:level"

    async def go():
        kept = memory(tmp_path)
        kept.approve(reviewed.profiles)
        async with Kept(seen(app()), kept=kept, catalogue=reviewed) as w:
            assert w.service.snapshot().meaning(level, "unit") == ("dB", "declared")
            basis = w.service.basis(level)
            await w.settled()
            kept.revoke(reviewed.profiles[0].digest)
            await w.see(seen(app()))
            found = w.service.snapshot(partial=True)
            assert found.meaning(level, "unit") == (None, "unknown") and not found.complete
            assert {g.reason for g in found.gaps} == {"profile-revoked"} and w.service.objections(basis, partial=True)
        again = memory(tmp_path)
        again.approve(reviewed.profiles)
        async with Kept(seen(app()), kept=again, catalogue=reviewed) as w:
            assert w.service.snapshot(partial=True).meaning(level, "unit") == (None, "unknown")
    run(go())


# Configuration and the whole process

@pytest.mark.parametrize("store", [{"path": "relative"}, {"path": 3}, {"size": 1}, {"revisions": 0}, [], None])
def test_the_configuration_of_the_store_is_exact(store):
    with pytest.raises(ValueError):
        s.configure(config(store=store))


def test_without_a_store_nothing_is_written_or_shown(tmp_path):
    for changes in ({}, {"store": {}}, {"enabled": False, "store": {"path": str(tmp_path)}}):
        found = s.configure(config(**changes))
        assert os.listdir(tmp_path) == [] and ("stored" in found.status()) == (changes == {"store": {}})


def test_the_process_keeps_history_and_goes_on_without_it(tmp_path):
    kept = tmp_path / "context"
    kept.mkdir()

    with Server(world()) as stub:
        for turn, store in enumerate(({"path": str(kept)}, {"path": str(kept)}, None)):
            path = save(tmp_path / f"c{turn}.json", config(stub.origin, **({"store": store} if store else {})))
            process = launch(tmp_path, AGENTIC_NETWORK_CONTEXT=path, AGENTIC_INSPECTION="true")
            try:
                def settled():
                    status = inspect(process)["context"]
                    return status if status["state"] == "ready" and status.get("stored", {}).get("state") != "waiting" else None
                status = eventually(settled)
                assert ("stored" in status) == bool(store) and str(kept) not in json.dumps(status)
                assert not store or status["stored"]["revisions"] == 1
            finally:
                finish(process)
    raw = (kept / "context.json").read_bytes()
    assert len(json.loads(raw)["payload"]["revisions"]) == 1
    (kept / "context.json").write_bytes(raw[:50])
    broken = launch(tmp_path, wait=False, AGENTIC_NETWORK_CONTEXT=save(tmp_path / "d.json", config(store={"path": str(kept)})))
    assert broken.wait(10) == 2 and "Invalid network context configuration" in broken.stderr.read()
    assert (kept / "context.json").read_bytes() == raw[:50]
