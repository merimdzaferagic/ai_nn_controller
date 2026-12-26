"""Loss and restart at the offline dummy boundary."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace

import pytest

from dummy_reconciliation import Episode, Observation, Reader, Request
from guarded_dummy import DummyFixture
from shadow_admission import Assessment, Intent


SCOPE = Intent(1, "goal-1", "synthetic", "node:3", "raise-score", "p1")
CHECKS = Assessment(1, SCOPE, "validated-app", True, 108, "dummy:3", 100,
                    8, "hold", True, True, False)


def setup_episode(mode="guarded"):
    owner = DummyFixture(mode)
    owner.approve(SCOPE, expires_at=110)
    request = Request(SCOPE, "corr-1", "req-1", "orch-1", "client-1", "app-1", "meter-1")
    return owner, Episode(owner, request)


def sample(episode, score=8, at=102):
    return Observation(episode.request, "meter-1", at, score)


@pytest.mark.parametrize("drop", [True, False])
def test_timeout_and_reader_restart(drop):
    owner, episode = setup_episode()
    first = Reader(episode)
    delayed = episode.submit(CHECKS, available=True, now=101, drop=drop)
    first.disconnect()
    assert not first.observe(sample(episode), now=102)
    resumed = Reader(episode)
    assert resumed.outcome.state == "unknown"
    assert resumed.outcome.timed_out
    assert episode.submit(CHECKS, available=True, now=102) is None
    assert owner.score == (7 if drop else 8)
    evidence = sample(episode, owner.score)
    assert resumed.observe(evidence, now=102)
    result = resumed.outcome
    assert result.state == ("no-delivery" if drop else "verified")
    assert result.observation is evidence
    assert result.receipt is None
    if not drop:
        assert resumed.receive(delayed)
        assert resumed.outcome.receipt.request is evidence.request
        assert resumed.outcome.state == "verified"
    assert episode.submit(CHECKS, available=True, now=103) is None


def test_ack_is_only_delivery_and_metric_can_disagree():
    owner, episode = setup_episode()
    reader = Reader(episode)
    receipt = episode.submit(CHECKS, available=True, now=101)
    assert reader.receive(receipt)
    assert not reader.receive(receipt)
    assert reader.outcome.state == "delivered"
    assert reader.outcome.observation is None
    assert owner.score == 8
    assert reader.observe(sample(episode, 7), now=102)
    assert reader.outcome.state == "partial"
    assert not reader.observe(sample(episode), now=102)
    assert reader.observe(sample(episode, at=103), now=103)
    assert reader.outcome.state == "verified"


def test_reordered_events_and_cross_episode_replay():
    _, episode = setup_episode()
    _, other = setup_episode()
    reader = Reader(episode)
    assert not reader.observe(sample(episode), now=102)
    foreign = other.submit(CHECKS, available=True, now=101)
    receipt = episode.submit(CHECKS, available=True, now=101)
    assert not reader.receive(foreign)
    assert not reader.receive(replace(receipt, source="other"))
    assert not reader.observe(sample(other), now=102)
    assert reader.observe(sample(episode), now=102)
    assert reader.receive(receipt)
    assert reader.outcome.state == "verified"


@pytest.mark.parametrize("field,value", [
    ("correlation_id", "old"), ("request_id", "other"), ("client", "wrong"),
    ("orchestrator", "other"), ("application", "other"), ("observer", "wrong"),
    ("intent", replace(SCOPE, goal="wrong")),
])
def test_wrong_attribution(field, value):
    _, episode = setup_episode()
    reader = Reader(episode)
    receipt = episode.submit(CHECKS, available=True, now=101)
    wrong = replace(episode.request, **{field: value})
    assert not reader.receive(replace(receipt, request=wrong))
    assert not reader.observe(replace(sample(episode), request=wrong), now=102)
    assert reader.outcome.state == "unknown"


@pytest.mark.parametrize("changes", [
    {"source": "app-1"}, {"at": 101}, {"at": 104}, {"at": 102.0},
    {"score": None}, {"score": 8.0}, {"score": True}, {"score": 9},
])
def test_untrusted_or_invalid_measurement(changes):
    _, episode = setup_episode()
    reader = Reader(episode)
    episode.submit(CHECKS, available=True, now=101)
    assert not reader.observe(replace(sample(episode), **changes), now=103)
    assert reader.outcome.state == "unknown"


def test_stale_evidence_and_clock_rollback():
    _, episode = setup_episode()
    episode.submit(CHECKS, available=True, now=101)
    reader = Reader(episode)
    assert not reader.observe(sample(episode), now=110)
    assert not reader.observe(sample(episode), now=102)
    assert reader.outcome.state == "unknown"


@pytest.mark.parametrize("mode", ["off", "observe", "shadow"])
def test_non_mutating_modes(mode):
    owner, episode = setup_episode(mode)
    assert episode.submit(CHECKS, available=True, now=101) is None
    assert Reader(episode).outcome.state == "no-delivery"
    assert owner.score == 7


@pytest.mark.parametrize("available", [False, None, 1, "true"])
def test_orchestrator_absent(available):
    owner, episode = setup_episode()
    assert episode.submit(CHECKS, now=101, available=available) is None
    assert episode.submit(CHECKS, available=True, now=102) is None
    assert owner.score == 7


@pytest.mark.parametrize("changes", [
    {"client": "app-1"}, {"observer": " "}, {"request_id": True},
    {"correlation_id": ""}, {"intent": replace(SCOPE, environment="live")},
])
def test_invalid_request(changes):
    _, episode = setup_episode()
    with pytest.raises(ValueError):
        replace(episode.request, **changes)


def test_guard_rechecks_at_submission_and_no_repeat():
    owner, episode = setup_episode()
    assert episode.submit(CHECKS, available=True, now=110) is None
    assert owner.score == 7
    owner, episode = setup_episode()
    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(lambda _: episode.submit(CHECKS, available=True, now=101), range(10)))
    assert sum(r is not None for r in replies) == 1
    assert owner.score == 8


def test_default_abstains_and_consumes_exercise():
    owner, episode = setup_episode()
    assert episode.submit(CHECKS, now=101) is None
    assert not owner.application.raise_score(asdict(SCOPE)).acknowledged
    assert owner.score == 7


def test_prepared_measurement_cannot_be_replayed_after_submission():
    _, episode = setup_episode()
    earlier = sample(episode)
    episode.submit(CHECKS, available=True, now=101)
    assert not Reader(episode).observe(earlier, now=102)


def test_lost_journal_cannot_attribute_an_old_effect():
    owner, episode = setup_episode()
    episode.submit(CHECKS, available=True, now=101)
    fresh = Episode(owner, episode.request)
    with pytest.raises(ValueError):
        fresh.submit(CHECKS, available=True, now=102)
    assert Reader(fresh).outcome.state == "unknown"
    assert not Reader(fresh).observe(sample(fresh, at=103), now=103)


def test_late_receipt_after_timeout_still_needs_a_measurement():
    owner, episode = setup_episode()
    receipt = episode.submit(CHECKS, available=True, now=101)
    Reader(episode).disconnect()
    reader = Reader(episode)
    assert reader.receive(receipt)
    assert reader.outcome.timed_out
    assert reader.outcome.state == "delivered"
    assert reader.observe(sample(episode, owner.score), now=102)
    assert reader.outcome.state == "verified"
