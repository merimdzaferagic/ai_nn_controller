"""Source attribution and independent observations in a synthetic dataset."""

from dataclasses import FrozenInstanceError, replace

import pytest


@pytest.fixture
def dataset():
    from agentic_orchestrator.evidence import Evidence, Ledger

    now = [100]
    ledger = Ledger("synthetic", "run-1", lambda: now[0])
    sensor = ledger.bind("probe", "measurement")
    ack = ledger.bind("receiver", "ack")
    sample = Evidence("synthetic", "run-1", "probe", "s1", "node:3", "measurement",
                      99, 104, "fixture", gain=4, correlation_id="tx")
    return ledger, sensor, ack, sample, now


@pytest.mark.parametrize("changes", [
    {"environment_id": None}, {"environment_id": "run-2"}, {"environment_type": "twin"},
    {"environment_type": "physical"}, {"source_id": "receiver"}, {"source_ref": ""},
    {"observed_at": None}, {"observed_at": 95}, {"observed_at": 101},
    {"valid_until": 100}, {"valid_until": float("inf")}, {"gain": True},
    {"confidence": -1}, {"fidelity": float("nan")}, {"provenance": ""},
    {"source_ids": ["s1"]}, {"source_ids": ("s1",), "transformation": "scale"},
    {"source_ids": ("missing",), "transformation": "scale"}, {"transformation": "scale"},
])
def test_fail_closed(dataset, changes):
    ledger, sensor, _, sample, _ = dataset
    with pytest.raises(ValueError):
        ledger.append(sensor, replace(sample, **changes))
    assert ledger.records == ()


def test_separate_dataset_and_credentials(dataset):
    from agentic_orchestrator.evidence import Ledger

    ledger, sensor, _, sample, _ = dataset
    twin = Ledger("twin", "run-1", lambda: 100)
    other = twin.bind("probe", "measurement")
    for store, key in [(ledger, other), (twin, sensor), (twin, other)]:
        with pytest.raises(ValueError):
            store.append(key, sample)
    twin.append(other, replace(sample, environment_type="twin"))
    assert not ledger.records and twin.records


def test_lineage_and_replay(dataset):
    ledger, sensor, _, sample, now = dataset
    record = ledger.append(sensor, sample)
    assert record.ingested_at == 100 and record.evidence.observed_at == 99
    assert record.evidence.model_version is None and record.evidence.confidence is None
    with pytest.raises(FrozenInstanceError):
        record.evidence.source_ref = "altered"
    derived = replace(sample, source_ref="s2", source_ids=("s1",), transformation="normalize")
    for invalid in [sample, replace(sample, gain=6), replace(derived, source_ids=("s1", "s1")),
                    replace(derived, valid_until=105), replace(derived, identity="node:8")]:
        with pytest.raises(ValueError):
            ledger.append(sensor, invalid)
    assert ledger.append(sensor, derived).evidence.source_ids == ("s1",)
    now[0] = 104
    assert ledger.current("s2") is None


def test_receipt_is_not_an_outcome(dataset):
    ledger, sensor, receiver, sample, now = dataset
    receipt = replace(sample, source_id="receiver", source_ref="a1", kind="ack",
                      gain=None, observed_at=98, valid_until=103)
    ledger.append(receiver, receipt)
    assert ledger.outcome("a1", "a1") is None
    with pytest.raises(ValueError):
        ledger.append(receiver, sample)
    for i, change in enumerate([{"correlation_id": None}, {"identity": "node:8"},
                                {"observed_at": 98, "valid_until": 103}]):
        ref = f"x{i}"
        ledger.append(sensor, replace(sample, source_ref=ref, **change))
        assert ledger.outcome("a1", ref) is None
    ledger.append(sensor, sample)
    outcome = ledger.outcome("a1", "s1")
    assert (outcome.receipt_ref, outcome.observation_ref, outcome.gain) == ("a1", "s1", 4)
    now[0] = 103
    assert ledger.outcome("a1", "s1") is None


def test_bounded_history_does_not_evict_replay_protection(dataset):
    ledger, sensor, _, sample, now = dataset
    for i in range(32):
        ledger.append(sensor, replace(sample, source_ref=f"r{i}"))
    with pytest.raises(ValueError):
        ledger.append(sensor, sample)
    now[0] = 105
    ledger.append(sensor, replace(sample, observed_at=105, valid_until=110))
    assert len(ledger.records) == 32
    with pytest.raises(ValueError):
        ledger.append(sensor, replace(sample, source_ref="r0"))


def test_snapshot_withholds_expired_or_revoked_evidence(dataset):
    from agentic_orchestrator.inspection import Event, Intake, snapshot

    ledger, sensor, _, sample, now = dataset
    intake = Intake(lambda: now[0])
    intake.ledger = ledger
    sample = replace(sample, valid_until=101)
    ledger.append(sensor, sample)
    event = Event("telemetry", "probe", "synthetic", "node:3", 99, 4, sample)
    intake.offer(event)
    intake.take()
    intake.status = "observed"
    result = snapshot(None, intake)
    assert result["evidence"]["ingested_at"] == 100
    assert "evidence" not in result["last_event"]
    now[0] = 101
    assert snapshot(None, intake)["evidence"] is None
    assert snapshot(None, intake)["reason"] == "stale"
    now[0] = 100
    intake.offer(Event("revoked", "probe", "synthetic", "node:3", 100))
    assert snapshot(None, intake)["evidence"] is None
