"""Cancellation, disable and re-enable around the single toy mutation."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event

import pytest

from dummy_lifecycle import KnownGood, Lifecycle
from dummy_reconciliation import Observation, Request
from guarded_dummy import DummyFixture
from shadow_admission import Assessment, Intent, ShadowAdmission


SCOPE = Intent(1, "goal-1", "synthetic", "node:3", "raise-score", "p1")
CHECKS = Assessment(1, SCOPE, "validated-app", True, 130, "dummy:3", 100,
                    8, "hold", True, True, False)
WAIT = 5
STOPS = {
    "cancelled": lambda life: life.cancel("req-1"),
    "revoked": lambda life: life.cancel("req-1", revoke=True),
    "expired": lambda life: life.advance(110),
    "disabled": lambda life: life.set_mode("off"),
    "mode-change": lambda life: life.set_mode("shadow"),
}


def request(number=1):
    return Request(SCOPE, f"corr-{number}", f"req-{number}",
                   "orch-1", "client-1", "app-1", "meter-1")


def ready(mode="guarded", now=101):
    life = Lifecycle(mode, now=now, fallback_owner="ops-1")
    assert life.queue(request())
    assert life.approve("req-1", expires_at=110)
    return life


def fresh(life):
    """New independent assessment at the current synthetic time."""
    return replace(CHECKS, observed_at=life.now)


def sample(life, request_id="req-1", **changes):
    entry = life.inspect(request_id)
    reading = Observation(entry.request, "meter-1", life.now, life.score(request_id))
    return replace(reading, **changes)


def reconcile(life, request_id="req-1"):
    life.advance(life.now + 1)
    return life.reader(request_id).observe(sample(life, request_id), now=life.now)


# Before the mutation

@pytest.mark.parametrize("reason", STOPS)
def test_stop_before_submission_prevents_mutation(reason):
    life = ready()
    STOPS[reason](life)
    entry = life.inspect("req-1")
    assert entry.withdrawal.reason == reason
    assert not entry.withdrawal.submitted
    assert life.submit("req-1", fresh(life)).status == "withdrawn"
    assert not life.approve("req-1", expires_at=150)
    assert life.score("req-1") == 7
    assert life.inspect("req-1").outcome.state == "idle"


@pytest.mark.parametrize("reason", STOPS)
def test_stop_after_admission_but_before_mutation(monkeypatch, reason):
    """The caller already passed the lifecycle check when the stop arrives."""
    life = ready()
    checks = fresh(life)
    paused, resume = Event(), Event()
    update = DummyFixture.update

    def pause_after_update(self, assessment, *, now):
        update(self, assessment, now=now)
        if assessment is not None:
            paused.set()
            assert resume.wait(WAIT)

    monkeypatch.setattr(DummyFixture, "update", pause_after_update)
    with ThreadPoolExecutor(1) as pool:
        attempt = pool.submit(life.submit, "req-1", checks)
        try:
            assert paused.wait(WAIT)
            STOPS[reason](life)  # returns while the submission is still paused
            assert not attempt.done()
        finally:
            resume.set()
        assert attempt.result(WAIT).status == "no-delivery"
    entry = life.inspect("req-1")
    assert entry.withdrawal.reason == reason and entry.withdrawal.submitted
    assert life.score("req-1") == 7
    assert life.submit("req-1", fresh(life)).status == "withdrawn"


def test_clock_change_withdraws_evidence_from_a_paused_submission(monkeypatch):
    life = ready()
    checks = fresh(life)
    paused, resume = Event(), Event()
    update = DummyFixture.update

    def pause_before_update(self, assessment, *, now):
        if assessment is not None:
            paused.set()
            assert resume.wait(WAIT)
        update(self, assessment, now=now)

    monkeypatch.setattr(DummyFixture, "update", pause_before_update)
    with ThreadPoolExecutor(1) as pool:
        attempt = pool.submit(life.submit, "req-1", checks)
        try:
            assert paused.wait(WAIT)
            life.advance(102)
        finally:
            resume.set()
        assert attempt.result(WAIT).status == "withdrawn"
    assert life.inspect("req-1").withdrawal.reason == "stale"
    assert life.score("req-1") == 7


def test_first_stop_reason_is_retained():
    life = ready()
    first = life.cancel("req-1")
    assert first.reason == "cancelled" and first.at == 101
    assert life.cancel("req-1", revoke=True) is first
    life.set_mode("off")
    life.advance(200)
    assert life.inspect("req-1").withdrawal is first


# After the mutation

@pytest.mark.parametrize("reason", [r for r in STOPS if r != "expired"])
def test_stop_after_mutation_keeps_a_lost_reply_unknown(monkeypatch, reason):
    """The stop waits on the commit already holding the toy lock."""
    life = ready()
    checks = fresh(life)
    committed, resume, stopping = Event(), Event(), Event()
    readback, revoke = DummyFixture._readback, DummyFixture.revoke

    def pause_after_commit(self):
        committed.set()
        assert resume.wait(WAIT)
        return readback(self)

    def announce(self):
        stopping.set()
        revoke(self)

    monkeypatch.setattr(DummyFixture, "_readback", pause_after_commit)
    monkeypatch.setattr(DummyFixture, "revoke", announce)
    with ThreadPoolExecutor(2) as pool:
        lost = pool.submit(life.submit, "req-1", checks)
        try:
            assert committed.wait(WAIT)
            stop = pool.submit(STOPS[reason], life)
            assert stopping.wait(WAIT)
            assert not stop.done()
        finally:
            resume.set()
        stop.result(WAIT)
        assert lost.result(WAIT).status == "unknown"
    life.reader("req-1").disconnect()
    entry = life.inspect("req-1")
    assert entry.outcome.state == "unknown" and entry.outcome.timed_out
    assert entry.withdrawal.reason == reason and entry.withdrawal.submitted
    assert life.score("req-1") == 8  # no undo
    assert life.submit("req-1", fresh(life)).status == "withdrawn"
    assert life.score("req-1") == 8  # no repeat
    assert reconcile(life)
    after = life.inspect("req-1")
    assert after.outcome.state == "verified"
    assert after.withdrawal is entry.withdrawal


def test_expiry_after_submission_does_not_relabel_the_outcome():
    life = ready()
    life.submit("req-1", fresh(life))
    life.advance(110)
    entry = life.inspect("req-1")
    assert entry.withdrawal is None  # the approval was already consumed
    assert entry.outcome.state == "unknown" and life.score("req-1") == 8


def test_late_receipt_after_disable_is_delivery_only():
    life = ready()
    late = life.submit("req-1", fresh(life)).receipt
    life.set_mode("off")
    assert life.reader("req-1").receive(late)
    assert life.inspect("req-1").outcome.state == "delivered"
    assert reconcile(life)
    assert life.inspect("req-1").outcome.state == "verified"
    assert life.mode == "off"


@pytest.mark.parametrize("changes", [
    {"at": 101}, {"at": 97}, {"at": 103}, {"source": "app-1"}, {"score": 9},
    {"request": request()},
])
def test_unusable_evidence_leaves_the_outcome_open(changes):
    life = ready()
    life.submit("req-1", fresh(life))
    life.cancel("req-1")
    life.advance(102)
    assert not life.reader("req-1").observe(sample(life, **changes), now=life.now)
    assert life.inspect("req-1").outcome.state == "unknown"
    assert life.score("req-1") == 8


def test_contradictory_evidence_stays_partial_across_disable():
    life = ready()
    life.submit("req-1", fresh(life))
    life.advance(102)
    assert life.reader("req-1").observe(sample(life, score=7), now=102)
    life.set_mode("off")
    life.set_mode("guarded")
    assert life.inspect("req-1").outcome.state == "partial"
    assert life.submit("req-1", fresh(life)).status == "withdrawn"
    assert life.score("req-1") == 8


def test_settled_record_is_not_relabelled():
    life = ready()
    life.submit("req-1", fresh(life))
    assert reconcile(life)
    assert life.cancel("req-1") is None
    life.set_mode("off")
    entry = life.inspect("req-1")
    assert entry.withdrawal is None and entry.outcome.state == "verified"


def test_dropped_request_is_resolved_by_a_fresh_reading_only():
    life = ready()
    attempt = life.submit("req-1", fresh(life), drop=True)
    assert attempt.status == "unknown" and attempt.receipt is None
    life.cancel("req-1")
    assert life.inspect("req-1").outcome.state == "unknown"
    assert reconcile(life)
    assert life.inspect("req-1").outcome.state == "no-delivery"


# Modes and re-enable

def test_default_is_off_and_accepts_no_work():
    life = Lifecycle()
    assert life.mode == "off"
    assert not life.queue(request())
    with pytest.raises(KeyError):
        life.inspect("req-1")


@pytest.mark.parametrize("bad", ["", "on", "GUARDED", None, True, "live"])
def test_malformed_mode_fails_closed(bad):
    with pytest.raises(ValueError):
        Lifecycle(bad)
    life = ready()
    with pytest.raises(ValueError):
        life.set_mode(bad)
    assert life.mode == "off"
    assert life.inspect("req-1").withdrawal.reason == "disabled"
    assert life.submit("req-1", fresh(life)).status == "withdrawn"
    assert life.score("req-1") == 7


@pytest.mark.parametrize("mode", ["observe", "shadow"])
def test_non_guarded_modes_never_mutate_even_with_approval(mode):
    life = ready(mode)
    assert life.submit("req-1", fresh(life)).status == "no-delivery"
    assert life.score("req-1") == 7


def test_mode_alone_grants_nothing():
    life = Lifecycle("guarded", now=101)
    assert life.queue(request())
    assert life.submit("req-1", fresh(life)).status == "no-delivery"
    assert life.score("req-1") == 7


@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("path", [
    ("off", "guarded"), ("observe", "guarded"), ("shadow", "guarded"),
    ("off", "guarded", "off", "guarded"), ("guarded",),
])
def test_reenable_never_revives_queued_work(path, approved):
    life = Lifecycle("guarded", now=101)
    for number in (1, 2):
        life.queue(request(number))
        if approved:
            life.approve(f"req-{number}", expires_at=150)
    for mode in path:
        life.set_mode(mode)
    for number in (1, 2):
        name = f"req-{number}"
        entry = life.inspect(name)
        assert entry.withdrawal and entry.generation < life.generation
        assert not life.approve(name, expires_at=150)
        assert life.submit(name, fresh(life)).status == "withdrawn"
        assert life.score(name) == 7
        with pytest.raises(ValueError):
            life.queue(request(number))  # an identity is never reused


def test_fresh_guarded_example_after_off_on_off_on():
    life = ready()
    for mode in ("off", "guarded", "off", "guarded"):
        life.set_mode(mode)
    assert life.queue(request(2))
    assert life.approve("req-2", expires_at=120)
    attempt = life.submit("req-2", fresh(life))
    assert attempt.status == "unknown" and attempt.receipt
    assert life.reader("req-2").receive(attempt.receipt)
    assert reconcile(life, "req-2")
    assert life.inspect("req-2").outcome.state == "verified"
    assert (life.score("req-1"), life.score("req-2")) == (7, 8)


def test_unresolved_outcome_holds_new_work_after_reenable():
    life = ready()
    life.submit("req-1", fresh(life))
    life.set_mode("off")
    life.set_mode("guarded")
    life.queue(request(2))
    life.approve("req-2", expires_at=120)
    assert life.submit("req-2", fresh(life)).status == "held"
    assert life.score("req-2") == 7
    assert reconcile(life)
    assert life.submit("req-2", fresh(life)).receipt
    assert life.score("req-2") == 8


@pytest.mark.parametrize("changes", [{"correlation_id": "corr-1"}, {"request_id": "req-1"}])
def test_neither_identity_is_reused(changes):
    life = ready()
    kept = life.inspect("req-1")
    with pytest.raises(ValueError):
        life.queue(replace(request(2), **changes))
    assert life.inspect("req-1") == kept


@pytest.mark.parametrize("changes", [
    {"observed_at": 96}, {"observed_at": 102}, {"goal_expires_at": 101},
    {"safe": False}, {"intent": replace(SCOPE, goal="other")},
])
def test_bad_admission_evidence_consumes_the_attempt(changes):
    life = ready()
    assert life.submit("req-1", replace(fresh(life), **changes)).status == "no-delivery"
    assert life.submit("req-1", fresh(life)).status == "replay"
    assert life.score("req-1") == 7


def test_missing_evidence_and_elapsed_approval():
    life = ready()
    assert life.submit("req-1", None).status == "no-delivery"
    life = Lifecycle("guarded", now=101)
    life.queue(request())
    for bad in (101, 100, True, "110"):
        assert not life.approve("req-1", expires_at=bad)
    assert life.submit("req-1", fresh(life)).status == "no-delivery"
    assert life.score("req-1") == 7


def test_clock_cannot_rewind():
    life = ready()
    for bad in (100, True, 102.0, None):
        with pytest.raises(ValueError):
            life.advance(bad)
    assert life.now == 101


def test_concurrent_submissions_and_stops_mutate_at_most_once():
    for _ in range(20):
        life = ready()
        checks = fresh(life)
        with ThreadPoolExecutor(8) as pool:
            tries = [pool.submit(life.submit, "req-1", checks) for _ in range(6)]
            pool.submit(life.cancel, "req-1").result(WAIT)
            results = [t.result(WAIT) for t in tries]
        receipts = sum(r.receipt is not None for r in results)
        assert receipts <= 1
        assert life.score("req-1") == 7 + receipts
        expected = "unknown" if receipts else ("idle", "no-delivery")
        assert life.inspect("req-1").outcome.state in expected


def test_journal_is_bounded_without_eviction():
    life = Lifecycle("observe")
    for number in range(32):
        assert life.queue(request(number))
    with pytest.raises(ValueError):
        life.queue(request(32))
    assert life.inspect("req-0").request.request_id == "req-0"


# Restart boundaries

def test_reader_restart_keeps_the_owner_journal():
    life = ready()
    first = life.reader("req-1")
    late = life.submit("req-1", fresh(life)).receipt
    first.disconnect()
    life.set_mode("off")
    resumed = life.reader("req-1")
    assert resumed.outcome.state == "unknown" and resumed.outcome.timed_out
    assert reconcile(life)
    assert resumed.receive(late)
    assert resumed.outcome.state == "verified"


def test_service_stop_crash_and_restart_do_not_touch_the_owner():
    """The observe-only service and the dummy owner have separate lifecycles."""
    main = Path(__file__).resolve().parents[2] / "agentic_orchestrator" / "main.py"

    def service(flag):
        return subprocess.Popen([sys.executable, "-I", "-S", str(main)], text=True,
                                env={"AGENTIC_ORCHESTRATOR_ENABLED": flag},
                                stdout=subprocess.PIPE)

    life = ready()
    life.submit("req-1", fresh(life))
    life.queue(request(2))
    life.approve("req-2", expires_at=150)
    life.set_mode("off")
    before = [life.inspect(name) for name in ("req-1", "req-2")]
    for stop, code in ((signal.SIGTERM, 0), (signal.SIGKILL, -signal.SIGKILL),
                       (signal.SIGTERM, 0)):
        with service("true") as process:
            try:
                assert "observe-only" in process.stdout.readline()
                process.send_signal(stop)
                assert process.wait(WAIT) == code
            finally:
                process.kill()
    with service("false") as process:
        assert "disabled" in process.communicate(timeout=WAIT)[0]
    life.set_mode("guarded")
    assert [life.inspect(name) for name in ("req-1", "req-2")] == before
    assert life.submit("req-2", fresh(life)).status == "withdrawn"
    assert (life.score("req-1"), life.score("req-2")) == (8, 7)


def test_lost_owner_journal_is_escalated_not_reconstructed():
    old = ready()
    old.submit("req-1", fresh(old))
    unresolved = sample(old, at=102)
    new = Lifecycle("guarded", now=102, fallback_owner="ops-1")
    for call in (new.inspect, new.reader, new.cancel, new.score):
        with pytest.raises(KeyError):
            call("req-1")
    with pytest.raises(KeyError):
        new.submit("req-1", fresh(new))
    assert new.fallback("req-1", GOOD).action == "escalate"
    new.queue(request(2))
    assert not new.reader("req-2").observe(unresolved, now=102)


# Fallback

GOOD = KnownGood(owner="ops-1", source="meter-1", environment="synthetic",
                 target="node:3", score=7, at=101, feasible=True, healthy=True)


def test_fallback_recommendation_has_no_authority():
    life = ready()
    life.cancel("req-1")
    advice = life.fallback("req-1", GOOD)
    assert (advice.action, advice.candidate) == ("recommend", GOOD)
    assert advice.authorized is False
    with pytest.raises(TypeError):
        type(advice)("recommend", "known-good", GOOD, authorized=True)
    assert life.submit("req-1", fresh(life)).status == "withdrawn"
    assert life.score("req-1") == 7


@pytest.mark.parametrize("candidate,reason", [
    (None, "unavailable"), ({"score": 7}, "unavailable"),
    (replace(GOOD, owner="ops-2"), "ownership"),
    (replace(GOOD, owner="orch-1"), "ownership"),
    (replace(GOOD, source="app-1"), "source"),
    (replace(GOOD, source="ops-1"), "source"),
    (replace(GOOD, environment="live"), "scope"),
    (replace(GOOD, target="node:4"), "scope"),
    (replace(GOOD, at=96), "evidence"), (replace(GOOD, at=102), "evidence"),
    (replace(GOOD, at=101.0), "evidence"),
    (replace(GOOD, healthy=False), "degraded"),
    (replace(GOOD, healthy=None), "degraded"),
    (replace(GOOD, feasible=False), "degraded"),
    (replace(GOOD, feasible=1), "degraded"),
    (replace(GOOD, score=9), "unsupported"),
    (replace(GOOD, score=True), "unsupported"),
])
def test_unqualified_fallback_holds(candidate, reason):
    life = ready()
    advice = life.fallback("req-1", candidate)
    assert (advice.action, advice.reason) == ("hold", reason)
    assert advice.candidate is None and not advice.authorized
    assert life.score("req-1") == 7


@pytest.mark.parametrize("owner", [None, "orch-1", "client-1", "app-1", "meter-1"])
def test_fallback_needs_a_separate_configured_owner(owner):
    life = Lifecycle("guarded", now=101, fallback_owner=owner)
    life.queue(request())
    advice = life.fallback("req-1", replace(GOOD, owner=owner))
    assert (advice.action, advice.reason) == ("hold", "ownership")


def test_fallback_after_unknown_mutation_escalates_without_undo():
    life = ready()
    life.submit("req-1", fresh(life))
    life.set_mode("off")
    advice = life.fallback("req-1", GOOD)
    assert (advice.action, advice.reason) == ("escalate", "unresolved")
    assert life.score("req-1") == 8
    assert reconcile(life)
    assert life.fallback("req-1", replace(GOOD, at=life.now)).reason == "off"
    life.set_mode("observe")
    assert life.fallback("req-1", replace(GOOD, at=life.now)).action == "recommend"
    assert life.score("req-1") == 8


def test_fallback_evidence_must_postdate_the_reconciled_effect():
    life = ready()
    life.submit("req-1", fresh(life))
    assert reconcile(life)
    before = replace(GOOD, at=life.now - 1)
    assert life.fallback("req-1", before).reason == "evidence"
    assert life.fallback("req-1", replace(GOOD, at=life.now)).action == "recommend"


def test_unexpected_failure_closes_the_fixture(monkeypatch):
    life = ready()

    def broken(self, proposal, *, now):
        raise RuntimeError("verifier failed")

    with monkeypatch.context() as patch:
        patch.setattr(ShadowAdmission, "evaluate", broken)
        with pytest.raises(RuntimeError):
            life.submit("req-1", fresh(life))
    fixture = life._exercises["req-1"].fixture
    assert not fixture.application.raise_score(asdict(SCOPE)).acknowledged
    assert life.score("req-1") == 7
    assert life.inspect("req-1").outcome.state == "unknown"
    assert life.submit("req-1", fresh(life)).status == "replay"
