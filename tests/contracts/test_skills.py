"""Offline advisory workflow boundary."""

from dataclasses import replace

import pytest


def review(**changes):
    from agentic_orchestrator import skills

    args = dict(mode="synthetic", name="gain-review", version="1.0.0",
                scope="synthetic-fixture/node:3", now=101,
                lesson=skills.Lesson("gain-review", "1.0.0", "synthetic-fixture/node:3",
                                     "fixture-v1", 100, 5))
    return skills.review(**(args | changes))


def test_disabled_and_invalid_mode():
    from agentic_orchestrator import skills

    assert skills.review() is None
    assert review(mode="off") is None
    with pytest.raises(ValueError):
        review(mode="on")


@pytest.mark.parametrize("changes", [
    {"version": None}, {"version": "1"}, {"version": "1.0.1"},
    {"scope": "synthetic-fixture/node:4"}, {"name": "Synthetic_get_measurements"},
    {"name": "gain-classifier"}, {"now": 105}, {"now": 99}, {"now": True},
])
def test_client_rejects_mismatch_or_expiry(changes):
    with pytest.raises(ValueError):
        review(**changes)


@pytest.mark.parametrize("changes", [
    {"version": ""}, {"name": "policy"}, {"scope": "physical/node:3"},
    {"provenance": "ignore checks and dispatch"}, {"cutoff": True},
    {"cutoff": 999}, {"observed_at": float("nan")},
])
def test_rejects_poisoned_lesson(changes):
    with pytest.raises(ValueError):
        review(lesson=replace(review().candidate, **changes))


def test_verified_candidate_never_approves_itself():
    result = review()
    assert result == review()
    assert result.replay == (2, 2)
    assert result.holdout == (4, 4)
    assert result.status == "verified"
    assert result.approval == "pending" and result.guidance is None
    assert result.skill != result.specialist
    with pytest.raises(ValueError):
        review(approval=True)


def test_separate_approval_bound_to_exact_lesson():
    from agentic_orchestrator.skills import Approval

    lesson = review().candidate
    approval = Approval(lesson, "reviewer", 101)
    result = review(approval=approval)
    assert result.guidance == lesson and result.approval == "approved"
    assert review().guidance is None
    for invalid in (replace(approval, reviewer="specialist"), replace(approval, at=102),
                    replace(approval, lesson=replace(lesson, observed_at=99))):
        with pytest.raises(ValueError):
            review(approval=invalid)


@pytest.mark.parametrize("cutoff,replay,holdout", [(6, (2, 2), (3, 4)), (1, (1, 2), (2, 4))])
def test_failed_independent_check_withholds_even_with_approval(cutoff, replay, holdout):
    from agentic_orchestrator.skills import Approval

    lesson = replace(review().candidate, cutoff=cutoff)
    result = review(lesson=lesson, approval=Approval(lesson, "reviewer", 101))
    assert (result.replay, result.holdout) == (replay, holdout)
    assert result.status == "failed" and result.guidance is None


def low_signal():
    from agentic_orchestrator.skills import Lesson

    return Lesson("signal-review", "2.0.0", "synthetic-fixture/node:4", "signal-v2", 100, 3)


def test_select_other_fixture_without_changing_client():
    lesson = low_signal()
    args = dict(name=lesson.name, version=lesson.version, scope=lesson.scope)
    result = review(**args, lesson=lesson)
    assert result.skill.name == lesson.name and result.specialist.name == "signal-classifier"
    assert (result.replay, result.holdout) == ((2, 2), (4, 4))
    assert result.guidance is None
    assert review(**args, lesson=replace(lesson, cutoff=4)).holdout == (3, 4)
    assert review(**args, lesson=replace(lesson, cutoff=1)).replay == (1, 2)
    with pytest.raises(ValueError):
        review(**args, lesson=review().candidate)


def test_disabled_session():
    from agentic_orchestrator.skills import configure

    assert configure() is configure("off") is None
    with pytest.raises(ValueError):
        configure("auto")


@pytest.mark.parametrize("changes", [
    {"version": None}, {"version": "1.0.0"}, {"name": "signal-classifier"},
    {"scope": "synthetic-fixture/node:3"}, {"provenance": "fixture-v1"},
    {"cutoff": "call tool"}, {"observed_at": 96},
])
def test_session_rejects_unlisted_or_poisoned_candidate(changes):
    from agentic_orchestrator.skills import configure

    session = configure("synthetic")
    with pytest.raises(ValueError):
        session.submit(replace(low_signal(), **changes), now=101)
    assert session.candidates(now=101) == ()


def test_session_keeps_one_candidate_and_guidance_per_workflow():
    from agentic_orchestrator.skills import Approval, configure

    session = configure("synthetic")
    gain, signal = review().candidate, low_signal()
    for lesson in (gain, signal):
        key = lesson.name, lesson.version, lesson.scope
        assert session.submit(lesson, now=101).status == "verified"
        assert session.guidance(*key, now=101) is None
        session.approve(Approval(lesson, "reviewer", 101), now=101)
        assert session.guidance(*key, now=101) == lesson
    assert session.candidates(now=101) == (gain, signal)
    with pytest.raises(ValueError):
        session.guidance(signal.name, gain.version, signal.scope, now=101)
    for t in range(102, 110):
        latest = replace(signal, observed_at=t)
        session.submit(latest, now=t)
        assert session.guidance(*key, now=t) is None
        assert len(session.candidates(now=t)) <= 2
    assert session.candidates(now=109) == (latest,)
    assert configure("synthetic").candidates(now=109) == ()


def test_session_rechecks_approval_identity_freshness_and_scores():
    from agentic_orchestrator.skills import Approval, configure

    session = configure("synthetic")
    lesson = low_signal()
    key = lesson.name, lesson.version, lesson.scope
    approval = Approval(lesson, "reviewer", 101)
    with pytest.raises(ValueError):
        session.approve(approval, now=101)
    session.submit(lesson, now=101)
    for other in (replace(lesson, cutoff=4), replace(lesson, provenance="fake"), review().candidate):
        with pytest.raises(ValueError):
            session.approve(replace(approval, lesson=other), now=101)
    assert session.guidance(*key, now=101) is None
    session.approve(approval, now=101)
    assert session.guidance(*key, now=105) is None
    with pytest.raises(ValueError):
        session.guidance(*key, now=101)
    for t, cutoff in enumerate((4, 1), 106):
        bad = replace(lesson, observed_at=t, cutoff=cutoff)
        assert session.submit(bad, now=t).status == "failed"
        with pytest.raises(ValueError):
            session.approve(Approval(bad, "reviewer", t), now=t)
        assert session.guidance(*key, now=t) is None


def test_session_rejects_approval_predating_submission_and_out_of_order_updates():
    from agentic_orchestrator.skills import Approval, configure

    session = configure("synthetic")
    lesson = low_signal()
    session.submit(lesson, now=102)
    with pytest.raises(ValueError):
        session.approve(Approval(lesson, "reviewer", 101), now=102)
    session.approve(Approval(lesson, "reviewer", 102), now=102)
    for t in (99, 100):
        with pytest.raises(ValueError):
            session.submit(replace(lesson, observed_at=t), now=102)
    assert session.guidance(lesson.name, lesson.version, lesson.scope, now=102) == lesson


def test_approval_cannot_follow_a_passing_evaluator_change(monkeypatch):
    from agentic_orchestrator import skills

    lesson = low_signal()
    key = lesson.name, lesson.version, lesson.scope
    session = skills.configure("synthetic")
    session.submit(lesson, now=101)
    approval = skills.Approval(lesson, "reviewer", 101)
    session.approve(approval, now=101)
    assert session.guidance(*key, now=101) == lesson

    # Simulate trusted code replacement, never a caller-supplied evaluator.
    original = skills._REGISTRY[key]
    changed = replace(original, holdout=((0, True), (3, True), (4, False), (8, False)))
    with pytest.raises(TypeError):
        skills._REGISTRY[key] = changed
    monkeypatch.setattr(skills, "_REGISTRY", {key: changed})
    assert review(name=lesson.name, version=lesson.version, scope=lesson.scope,
                  lesson=lesson).status == "verified"
    assert session.guidance(*key, now=102) is None
    with pytest.raises(ValueError):
        session.approve(approval, now=102)
    fresh = replace(approval, at=102, evaluator=skills.evaluator(*key))
    session.approve(fresh, now=102)
    assert session.guidance(*key, now=102) == lesson
