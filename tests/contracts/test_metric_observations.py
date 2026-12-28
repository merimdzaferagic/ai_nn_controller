"""Generic metric observations, declared sources and their legacy interoperability."""

import asyncio
from dataclasses import FrozenInstanceError, asdict, replace
import inspect
import json

import pytest

from agentic_orchestrator.observation.evidence import Evidence, Ledger
from agentic_orchestrator.observation.metric_ledger import MetricLedger
from agentic_orchestrator.observation.metrics import (
    MAX_BYTES, SCHEMA, Metric, MetricObservation, NoSample, Resource, Source,
    decode, encode, from_evidence, to_evidence)
from agentic_orchestrator.observation.sources import (
    FixtureSource, Health, ObservationSource, Selection, SourceRegistry, SubscribingSource)

GAIN = Metric("gain", "number", "dB", 0, 40)
POWER = Metric("rx.power", "number", "dBm", -60, 10, labels=(("direction", ("east", "west")),))
ALARMS = Metric("alarms", "integer", "count", 0)
MODE = Metric("mode", "state", "none", states=("auto", "manual"))
LOCKED = Metric("locked", "boolean", "none")
AMP = Resource("3", "node:3")
SOURCE = Source("probe", "dummy-agent", "synthetic", "lab", (GAIN, POWER, ALARMS, MODE, LOCKED),
                (AMP, Resource("4", "node:4", "Monitor")), trusted_time=True)


def sample(**changes):
    values = dict(observation_id="o1", source_id="probe", producer="dummy-agent",
                  environment_type="synthetic", environment_id="lab", node="3",
                  resource="node:3", metric="gain", unit="dB", value=4.5,
                  measured_at=99, received_at=99.5, valid_until=104)
    return MetricObservation(**values | changes)


@pytest.fixture
def ledger():
    now = [100]
    book = MetricLedger("synthetic", "lab", lambda: now[0])
    return book, book.bind(SOURCE), now


# Records

def test_several_metrics_types_and_units_are_kept_exactly(ledger):
    book, key, _ = ledger
    rows = [
        sample(),
        sample(observation_id="o2", metric="rx.power", unit="dBm", value=-17.25,
               labels=(("direction", "east"),)),
        sample(observation_id="o3", metric="alarms", unit="count", value=2),
        sample(observation_id="o4", metric="mode", unit="none", value="auto"),
        sample(observation_id="o5", metric="locked", unit="none", value=False),
        sample(observation_id="o6", node="4", resource="node:4", app="Monitor", quality=0.5),
    ]
    for row in rows:
        assert book.append(key, row) is row
    assert book.records == tuple(rows)
    assert len({row.series for row in rows}) == 6
    assert [decode(encode(row)) for row in rows] == rows
    with pytest.raises(FrozenInstanceError):
        rows[0].value = 5


@pytest.mark.parametrize("changes", [
    {"environment_id": "lab-2"}, {"environment_type": "twin"}, {"environment_type": "physical"},
    {"source_id": "other"}, {"producer": "other"}, {"observation_id": ""}, {"observation_id": None},
    {"metric": "loss"}, {"unit": "dBm"}, {"unit": None},
    {"node": "9"}, {"node": 3}, {"resource": "node:4"}, {"app": "Monitor"},
    {"value": float("nan")}, {"value": float("inf")}, {"value": True}, {"value": None},
    {"value": "4.5"}, {"value": 41}, {"value": -1},
    {"measured_at": None}, {"measured_at": float("nan")}, {"measured_at": -1},
    {"measured_at": 101, "received_at": 101}, {"received_at": 98}, {"received_at": 101},
    {"received_at": None}, {"valid_until": 100}, {"valid_until": 99}, {"valid_until": 105},
    {"valid_until": float("inf")}, {"quality": 1.1}, {"quality": True},
    {"labels": (("direction", "east"),)}, {"labels": [("direction", "east")]},
    {"receipt_id": "bad id"}, {"schema": "metric-observation/2"}, {"schema": None},
    {"transformation": "scale"}, {"source_ids": ("o0",)}, {"source_ids": ["o0"]},
])
def test_undeclared_or_unattributed_samples_are_refused(ledger, changes):
    book, key, _ = ledger
    with pytest.raises(ValueError):
        book.append(key, sample(**changes))
    assert book.records == ()


@pytest.mark.parametrize("labels", [
    (), (("direction", "north"),), (("port", "1"),), (("direction", "east"), ("port", "1")),
    (("direction", "east"), ("direction", "west")), "direction", ((1, 2, 3),)])
def test_labels_must_match_the_declaration(ledger, labels):
    book, key, _ = ledger
    with pytest.raises(ValueError):
        book.append(key, sample(metric="rx.power", unit="dBm", value=-17, labels=labels))


@pytest.mark.parametrize("metric,value", [
    ("alarms", 2.0), ("alarms", True), ("mode", "other"), ("mode", 1), ("locked", 1),
    ("locked", "true")])
def test_values_keep_their_declared_type(ledger, metric, value):
    book, key, _ = ledger
    unit = "count" if metric == "alarms" else "none"
    with pytest.raises(ValueError):
        book.append(key, sample(metric=metric, unit=unit, value=value))


# Ledger

def test_replay_and_another_ledgers_credential_are_refused(ledger):
    book, key, _ = ledger
    twin = MetricLedger("twin", "lab", lambda: 100)
    other = twin.bind(replace(SOURCE, environment_type="twin"))
    book.append(key, sample())
    for credential, row in [(key, sample()), (key, sample(value=5)), (other, sample(observation_id="o2")),
                            (None, sample(observation_id="o2"))]:
        with pytest.raises(ValueError):
            book.append(credential, row)
    with pytest.raises(ValueError):
        twin.append(other, sample())
    assert len(book.records) == 1 and twin.records == ()


def test_expiry_is_half_open_and_clock_cannot_go_back(ledger):
    book, key, now = ledger
    book.append(key, sample())
    now[0] = 103.9
    assert book.current("o1").value == 4.5
    now[0] = 104
    assert book.current("o1") is None and book.current("missing") is None
    now[0] = 99.9
    assert book.current("o1") is None
    with pytest.raises(ValueError):
        book.append(key, sample(observation_id="o2"))


def test_lineage_stays_within_one_source_resource_and_lifetime(ledger):
    book, key, _ = ledger
    second = book.bind(replace(SOURCE, source_id="probe-2"))
    book.append(key, sample())
    book.append(second, sample(observation_id="x1", source_id="probe-2"))
    derived = sample(observation_id="d1", source_ids=("o1",), transformation="mean")
    for changes in [{"source_ids": ("x1",)}, {"source_ids": ("missing",)}, {"source_ids": ("d1",)},
                    {"source_ids": ("o1", "o1")}, {"source_ids": ("o1", "x1")},
                    {"valid_until": 104.5, "measured_at": 99.5},
                    {"measured_at": 98, "valid_until": 103},
                    {"node": "4", "resource": "node:4", "app": "Monitor"},
                    {"source_ids": tuple(f"r{i}" for i in range(33))}]:
        with pytest.raises(ValueError):
            book.append(key, replace(derived, **changes))
    assert book.append(key, derived).source_ids == ("o1",)
    assert not derived.raw and sample().raw


def test_records_and_sources_are_bounded():
    now = [100]
    book = MetricLedger("synthetic", "lab", lambda: now[0], capacity=3)
    key = book.bind(SOURCE)
    for i in range(3):
        book.append(key, sample(observation_id=f"o{i}"))
    with pytest.raises(ValueError, match="full"):
        book.append(key, sample(observation_id="o3"))
    now[0] = 105
    fresh = dict(measured_at=105, received_at=105, valid_until=110)
    book.append(key, sample(observation_id="o3", **fresh))
    assert [r.observation_id for r in book.records] == ["o1", "o2", "o3"]
    for i in range(31):
        book.bind(replace(SOURCE, source_id=f"s{i}"))
    with pytest.raises(ValueError):
        book.bind(replace(SOURCE, source_id="s31"))
    for capacity in (0, 1025, True, 2.0):
        with pytest.raises(ValueError):
            MetricLedger("synthetic", "lab", capacity=capacity)


def test_a_source_without_its_own_timestamps_cannot_be_bound(ledger):
    book, *_ = ledger
    for source in (replace(SOURCE, source_id="p2", trusted_time=False), SOURCE,
                   replace(SOURCE, source_id="p3", environment_id="lab-2"), "probe"):
        with pytest.raises(ValueError):
            book.bind(source)
    with pytest.raises(ValueError):
        MetricLedger("unknown", "lab")


@pytest.mark.parametrize("build", [
    lambda: Metric("bad key", "number", "dB"), lambda: Metric("m", "vector", "dB"),
    lambda: Metric("m", "number", ""), lambda: Metric("m", "number", "dB", 2, 1),
    lambda: Metric("m", "number", "dB", float("nan")), lambda: Metric("m", "state", "none"),
    lambda: Metric("m", "number", "dB", states=("a",)),
    lambda: Metric("m", "boolean", "none", 0, 1), lambda: Metric("m", "number", "dB", max_age=0),
    lambda: Metric("m", "number", "dB", max_age=3601),
    lambda: Metric("m", "number", "dB", labels=(("a", ()),)),
    lambda: Metric("m", "number", "dB", labels=(("a", ("x",)), ("a", ("y",)))),
    lambda: Metric("m", "state", "none", states=tuple(f"s{i}" for i in range(33))),
    lambda: replace(SOURCE, metrics=()), lambda: replace(SOURCE, metrics=(GAIN, GAIN)),
    lambda: replace(SOURCE, metrics=[GAIN]), lambda: replace(SOURCE, resources=()),
    lambda: replace(SOURCE, resources=(AMP, AMP)), lambda: replace(SOURCE, trusted_time=1),
    lambda: replace(SOURCE, environment_type="lab"),
    lambda: replace(SOURCE, metrics=tuple(replace(GAIN, key=f"m{i}") for i in range(65))),
    lambda: replace(SOURCE, resources=tuple(Resource(str(i), f"node:{i}") for i in range(65))),
])
def test_declarations_are_strict_and_bounded(build):
    with pytest.raises(ValueError):
        build()


def test_declared_age_replaces_the_default(ledger):
    book, *_ = ledger
    slow = replace(SOURCE, source_id="slow", metrics=(replace(GAIN, max_age=60),))
    key = book.bind(slow)
    row = sample(source_id="slow", measured_at=50, valid_until=110)
    assert book.append(key, row) is row


# Absence

def test_absence_is_typed_and_never_a_value():
    for status in ("unavailable", "unknown", "stale"):
        gap = NoSample(status, "probe", "gain", AMP, "no-sample", 100)
        assert decode(encode(gap)) == gap and not hasattr(gap, "value")
    for bad in [("missing", "no-sample", 100), ("stale", "no sample", 100), ("stale", "x", None)]:
        with pytest.raises(ValueError):
            NoSample(bad[0], "probe", "gain", AMP, *bad[1:])


# Serialization

def test_encoding_is_canonical_and_strict():
    row = sample(labels=(), quality=1, receipt_id="r1")
    raw = encode(row)
    doc = json.loads(raw)
    assert doc["schema"] == SCHEMA and doc["measured_at"] == 99 and doc["received_at"] == 99.5
    assert encode(decode(raw)) == raw
    broken = [raw[:-1], b"[]", b"", b"[" * 100000, raw + b" " * MAX_BYTES, raw[:-1] + b',"unit":"dB"}',
              json.dumps(doc | {"extra": 1}).encode(), json.dumps(doc | {"schema": "v9"}).encode(),
              json.dumps({k: v for k, v in doc.items() if k != "measured_at"}).encode(),
              json.dumps(doc | {"value": float("nan")}).encode(),
              json.dumps(doc | {"value": {"a": 1}}).encode(),
              json.dumps(doc | {"labels": {"a": 1}}).encode()]
    for item in broken:
        with pytest.raises(ValueError):
            decode(item)
    for item in (sample(value=float("nan")), sample(source_ids=tuple("x" * 9000)), asdict(row), None):
        with pytest.raises(ValueError):
            encode(item)


# Legacy version 1 records

def legacy(**changes):
    values = dict(environment_type="synthetic", environment_id="lab", source_id="probe",
                  source_ref="s1", identity="node:3", kind="measurement", observed_at=99,
                  valid_until=104, provenance="fixture-v1", gain=4.5, confidence=0.5)
    return Evidence(**values | changes)


def test_version_1_gain_round_trips_only_as_gain():
    old = legacy(correlation_id="tx")
    row = from_evidence(old, node="3", producer="dummy-agent", received_at=99.5)
    assert (row.metric, row.unit, row.value) == ("gain", "dB", 4.5)
    assert (row.observation_id, row.receipt_id, row.quality) == ("s1", "tx", 0.5)
    assert to_evidence(row, provenance="fixture-v1") == old
    book = Ledger("synthetic", "lab", lambda: 100)
    assert book.append(book.bind("probe", "measurement"), to_evidence(row, provenance="fixture-v1"))
    for metric, unit in (("rx.power", "dBm"), ("gain", "dBm"), ("target_gain", "dB")):
        with pytest.raises(ValueError):
            to_evidence(replace(row, metric=metric, unit=unit), provenance="fixture-v1")


def test_a_receipt_or_enriched_record_is_never_converted():
    for old in (legacy(kind="ack", gain=None), legacy(kind="ack"), legacy(fidelity=0.9), legacy(model_version="m1"),
                legacy(policy_version="p1"), legacy(gain=None), None):
        with pytest.raises(ValueError):
            from_evidence(old, node="3", producer="dummy-agent", received_at=99.5)
    row = from_evidence(legacy(), node="3", producer="dummy-agent", received_at=99.5)
    for extra in ({"app": "Monitor"}, {"labels": (("a", "b"),)}):
        with pytest.raises(ValueError):
            to_evidence(replace(row, **extra), provenance="fixture-v1")


def test_version_1_types_are_untouched():
    assert [p for p in inspect.signature(Evidence).parameters] == [
        "environment_type", "environment_id", "source_id", "source_ref", "identity", "kind",
        "observed_at", "valid_until", "provenance", "gain", "confidence", "fidelity",
        "model_version", "policy_version", "correlation_id", "transformation", "source_ids"]
    book = Ledger("synthetic", "lab", lambda: 100)
    with pytest.raises(ValueError):
        book.append(book.bind("probe", "measurement"), sample())


# Sources

OPTIONS = {"values": [
    {"metric": "gain", "node": "3", "value": 4.5},
    {"metric": "rx.power", "node": "3", "value": -17, "labels": {"direction": "west"}},
    {"metric": "alarms", "node": "4", "value": 0},
    {"metric": "gain", "node": "4", "absent": "unavailable"}]}


def declaration(source=SOURCE):
    data = asdict(source)
    for metric in data["metrics"]:
        metric["labels"] = {name: list(values) for name, values in metric["labels"]}
    return json.loads(json.dumps(data))


def configuration(**changes):
    entry = dict(type="fixture", source=declaration(), options=OPTIONS) | changes
    return json.dumps({"version": 1, "sources": [entry]})


def test_fixture_source_implements_the_protocol_and_feeds_the_ledger(ledger):
    book, key, _ = ledger
    source, = SourceRegistry().configure(configuration(), lambda: 100)
    assert isinstance(source, FixtureSource) and isinstance(source, ObservationSource)
    assert isinstance(source, SubscribingSource) and source.source == SOURCE

    async def use():
        assert {m.key for m in await source.discover()} == {"gain", "rx.power", "alarms"}
        rows = await source.read(Selection())
        assert [type(r) for r in rows] == [MetricObservation] * 3 + [NoSample]
        for row in rows[:3]:
            book.append(key, row)
        again = await source.read(Selection(metrics=("gain",), resources=(AMP,)))
        assert len(again) == 1 and again[0].observation_id != rows[0].observation_id
        assert await source.read(Selection(metrics=("mode",))) == (
            NoSample("unknown", "probe", "mode", AMP, "not-reported", 100),
            NoSample("unknown", "probe", "mode", SOURCE.resources[1], "not-reported", 100))
        for bad in (Selection(metrics=("loss",)), Selection(resources=(Resource("9", "node:9"),))):
            with pytest.raises(ValueError):
                await source.read(bad)
        feed = source.subscribe(Selection(metrics=("alarms",)))
        assert (await anext(feed)).value == 0
        await feed.aclose()
        assert await source.health() == Health("ready", "fixture", 100)
        await source.close()
        await source.close()
        assert (await source.health()).state == "closed"
        with pytest.raises(ValueError):
            await source.read(Selection())

    asyncio.run(use())


def test_nothing_is_configured_by_default():
    registry = SourceRegistry()
    assert registry.configure(None) == () and registry.configure('{"version":1,"sources":[]}') == ()


@pytest.mark.parametrize("raw", [
    "", "[]", "{}", '{"version":2,"sources":[]}', '{"version":true,"sources":[]}',
    '{"version":1,"sources":[],"x":1}', '{"version":1,"version":1,"sources":[]}',
    '{"version":1,"sources":{}}', configuration(type="os.system"), configuration(type=None),
    configuration(options={"path": "/etc"}), configuration(options=[]), configuration(source={}),
    configuration(source=declaration() | {"extra": 1}),
    configuration(options={"values": [{"metric": "loss", "node": "3", "value": 1}]}),
    configuration(options={"values": [{"metric": "gain", "node": "3", "value": 99}]}),
    configuration(options={"values": [{"metric": "gain", "node": "3", "absent": "gone"}]}),
    " " * 70000])
def test_configuration_is_strict(raw):
    with pytest.raises(ValueError):
        SourceRegistry().configure(raw)


def test_duplicate_sources_and_unreviewed_factories_are_refused():
    doc = json.loads(configuration())
    doc["sources"] *= 2
    with pytest.raises(ValueError):
        SourceRegistry().configure(json.dumps(doc))
    for name, factory in (("bad name", FixtureSource), ("fixture", FixtureSource), ("x", "os.system")):
        with pytest.raises(ValueError):
            SourceRegistry({name: factory})
    source, = SourceRegistry({"other": FixtureSource}).configure(configuration(type="other"))
    assert source.source.source_id == "probe"
