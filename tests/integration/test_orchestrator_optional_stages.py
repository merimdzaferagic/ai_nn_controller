"""Skills, comparisons of nodes and the choice of when to review are separate settings, and nothing of them exists while off."""

import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator_lab import Lab, advice, until  # noqa: E402

from agentic_orchestrator.config import resolve  # noqa: E402
from agentic_orchestrator.config.fields import Invalid  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402
from agentic_orchestrator.runtime.extensions import Extensions  # noqa: E402
from test_orchestrator_cycle import GAIN, RULE, TUNE, asked, cycles, session  # noqa: E402

TEXT = "Low gain at the edge is normal while a neighbour is off. DUMMY."
LOW = {"name": "low-gain", "version": "1", "text": TEXT, "nodes": ["3"], "metrics": ["gain"]}
OTHER = {"name": "other", "version": "2", "text": "Another DUMMY text."}
FAR = {"name": "far", "version": "1", "text": "Only for the other node.", "nodes": ["8"]}
OFF = {"planning": {"enabled": False}}
LLM = {"reasoner": {"enabled": True, "mode": "llm"}, **OFF}
TERM = {"metric": "gain", "unit": "dB"}
PAIR = {"name": "pair", "method": "together", "window": 5, "max_age": 30,
        "terms": [{"name": "here", **TERM}, {"name": "there", **TERM, "relation": "neighbour"}]}


def data(message):
    return json.loads(message["messages"][1]["content"])


def is_choice(message):
    return "guides" in data(message) and "network" not in data(message)


def chooser(*names):
    return lambda message: {"guides": list(names)} if is_choice(message) else advice(message)


def skills(mode, *entries, **more):
    return {"skills": {"enabled": True, "mode": mode, "skills": list(entries), **more}}


def of(cycle, stage):
    return next((s for s in cycle["stages"] if s["stage"] == stage), None)


def seen(parts, stage, status=None):
    return [c for c in cycles(parts) if of(c, stage) and status in (None, of(c, stage)["status"])]


def told(model):
    return [data(m) for m in model.seen if "network" in data(m)]


# Off

def test_what_is_off_is_neither_loaded_nor_asked(tmp_path):
    script = f"""if 1:
        import sys; sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'tests')!r}, {str(ROOT / 'tests/integration')!r}]
        import test_orchestrator_cycle as t, pathlib
        async def check(parts, lab, model):
            await t.until(lambda: t.cycles(parts))
            assert {{s["stage"] for s in t.cycles(parts)[0]["stages"]}} == {{"reasoning"}}
            for action in ("skills", "use"):
                assert not (await parts["operators"].answer(t.asked(action)))[0]["ok"]
        t.session(pathlib.Path({str(tmp_path)!r}), check, stages={{"planning": {{"enabled": False}}}})
        print(sorted(n for n in t.loaded() if n.endswith(("guidance", "comparisons")) or "catalogue" in n or "coordination" in n))"""
    done = subprocess.run([sys.executable, "-W", "ignore", "-c", script], capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "[]", done.stderr


def test_a_disabled_stage_never_calls_its_factory(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: cycles(parts))
    session(tmp_path, check, stages={**OFF, "skills": {"enabled": False, "source": "spy", "skills": []}},
            extensions=Extensions(skills={"spy": lambda settings: 1 / 0}))


# Skills

def test_a_model_chooses_among_the_reviewed_texts_that_fit(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: seen(parts, "skills", "used"))
        cycle = seen(parts, "skills", "used")[-1]
        used, = of(cycle, "skills")["skills"]
        assert (used["name"], used["version"], used["digest"]) == ("low-gain", "1", hashlib.sha256(TEXT.encode()).hexdigest())
        assert of(cycle, "skills")["mode"] == "llm"
        question = next(data(m) for m in model.seen if is_choice(m))
        assert [g["name"] for g in question["guides"]] == ["low-gain", "other"]    # not the one for node 8
        assert question["readings"][0]["metric"] and "Raise the gain" in json.dumps(question)
    _, model = session(tmp_path, check, answer=chooser("low-gain"), stages={**LLM, **skills("llm", LOW, OTHER, FAR)})
    guides = [d["guides"] for d in told(model) if "guides" in d]
    assert guides and guides[-1] == [{"name": "low-gain", "version": "1", "text": TEXT}]


def test_a_model_is_the_default_way():
    assert resolve.settings({"version": 1}).stages.skills.mode == "llm"


def test_the_choice_can_use_a_model_of_its_own(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: seen(parts, "skills", "used"))
        assert {m["model"] for m in model.seen if is_choice(m)} == {"small"}
        assert {m["model"] for m in model.seen if not is_choice(m)} == {"dummy"}
    session(tmp_path, check, answer=chooser("low-gain"), models={"small": {"model": "small", "timeout": 2, "retries": 0}},
            stages={**LLM, **skills("llm", LOW, model="small")})


@pytest.mark.parametrize("answer,reason", [({"guides": ["far"]}, "malformed"), ({"guides": ["../etc"]}, "malformed"), ("no JSON", "malformed"), (500, None)])
def test_an_unlisted_choice_or_a_failure_uses_no_skill_and_the_review_goes_on(tmp_path, answer, reason):
    async def check(parts, lab, model):
        await until(lambda: seen(parts, "skills", "failed"))
        cycle = seen(parts, "skills", "failed")[-1]
        assert of(cycle, "reasoning")["status"] == "review" and reason in (None, of(cycle, "skills")["reason"])
    _, model = session(tmp_path, check, answer=lambda m: answer if is_choice(m) else advice(m), stages={**LLM, **skills("llm", LOW, FAR)})
    assert not any("guides" in d for d in told(model))


def test_fixed_rules_use_what_fits_without_a_question(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: seen(parts, "skills", "used"))
        assert [s["name"] for s in of(seen(parts, "skills", "used")[-1], "skills")["skills"]] == ["low-gain", "other"]
    _, model = session(tmp_path, check, stages={**OFF, **skills("deterministic", LOW, FAR, OTHER, {**OTHER, "name": "third"}, most=2)})
    assert not model.seen


def test_an_operator_names_the_skills_of_a_goal(tmp_path):
    async def check(parts, lab, model):
        answer = parts["operators"].answer
        await until(lambda: seen(parts, "skills", "none"))
        listed = (await answer(asked("skills")))[0]
        assert [(s["name"], s["nodes"]) for s in listed["skills"]] == [("low-gain", ["3"]), ("far", ["8"])]
        goal = parts["loop"].status()["results"][-1]["goal"]
        for wrong in ({"goal": goal, "skills": ["nothing"]}, {"goal": goal, "skills": ["far"]}, {"goal": goal, "skills": "low-gain"}, {"goal": goal}):
            assert not (await answer(asked("use", **wrong)))[0]["ok"]
        assert (await answer(asked("use", goal=goal, skills=["low-gain"])))[0]["ok"]
        await until(lambda: seen(parts, "skills", "used"))
        assert of(seen(parts, "skills", "used")[-1], "skills")["by"] == "operator:alice"
        assert (await answer(asked("use", goal=goal, skills=[])))[0]["ok"]
        await until(lambda: of(cycles(parts)[-1], "skills")["status"] == "none")
    _, model = session(tmp_path, check, stages={**LLM, **skills("manual", LOW, FAR)})
    assert not any(is_choice(m) for m in model.seen) and any("guides" in d for d in told(model))


def test_planning_knows_the_skills_of_this_review(tmp_path):
    def answer(message):
        if "operations" in data(message):
            return {"operation": None, "inputs": [], "purpose": "", "uncertainty": 1}
        return chooser("low-gain")(message)

    async def check(parts, lab, model):
        await until(lambda: [m for m in model.seen if data(m).get("operations") and data(m).get("guides")])
    session(tmp_path, check, answer=answer, stages={**LLM, "planning": {"enabled": True, "mode": "llm", "operations": [TUNE]}, **skills("llm", LOW)})


def test_the_words_of_a_goal_stay_here_if_the_model_may_not_have_them(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: seen(parts, "skills", "used"))
        assert not any("Raise the gain" in json.dumps(m) for m in model.seen if is_choice(m))
    session(tmp_path, check, answer=chooser("low-gain"), stages={**LLM, **skills("llm", LOW, model="small")},
            models={"small": {"model": "small", "goal_text": False, "timeout": 2, "retries": 0}})


def test_a_slow_choice_leaves_the_review_its_time(tmp_path):
    async def answer(message):
        await asyncio.sleep(1.5 if is_choice(message) else 0)
        return chooser("low-gain")(message)

    async def check(parts, lab, model):
        await until(lambda: seen(parts, "skills", "failed"))
        cycle = seen(parts, "skills", "failed")[-1]
        assert of(cycle, "skills")["reason"] == "timeout" and of(cycle, "reasoning")["status"] == "review"
    session(tmp_path, check, answer=answer, stages={**LLM, **skills("llm", LOW)})


def write(folder, node="node:lab:3", handler=""):
    """Write a DUMMY package for one node and return its digest."""
    raw = f"""---
schema: ai-nnc-skill/1
id: dummy-lab
version: 1.0.0
owner: example-author
scope: experiment/{node}
environment: synthetic
provenance: fixture-v1
capabilities: advise{', compute' if handler else ''}
input: gain:integer:1..60
output: review:boolean
max-samples: 1
evaluator: {'cases' if handler else 'manual-review'}@1.0.0
{handler}---
DUMMY package text.
"""
    (folder / "dummy-lab").mkdir(parents=True, exist_ok=True)
    (folder / "dummy-lab" / "SKILL.md").write_text(raw)
    return hashlib.sha256(raw.encode()).hexdigest()


def packages(folder, digest, node="node:lab:3", code=None, approve=True):
    """Return trusted code that adds the Markdown catalogue, as a caller would write it."""
    from agentic_orchestrator.catalogue.shelf import CatalogueShelf
    from agentic_orchestrator.catalogue.skill_catalogue import Allowed, Approval, Catalogue, Evaluator, Handler
    scope = f"experiment/{node}"

    def make(settings):
        allowed, now = (Allowed("dummy-lab", "1.0.0", scope, digest),), int(time.time())
        book = Catalogue(root=str(folder), allowed=allowed, reviewer="reviewer",
                         evaluators=(Evaluator("manual-review", "1.0.0"), Evaluator("cases", "1.0.0", ((2, {"review": False}), (50, {"review": True})))),
                         handlers=(Handler("low", "1.0.0", scope, code),) if code else ())
        if approve:
            book.approve(Approval(book.select("dummy-lab", "1.0.0", scope, now=now).identity, "reviewer", now, now + 600), now=now)
        return CatalogueShelf(book, allowed)
    return Extensions(skills={"packages": make})


def package(digest, **more):
    return skills("deterministic", {"name": "dummy-lab", "version": "1.0.0", "digest": digest, **more}, source="packages")


def test_trusted_code_adds_the_markdown_catalogue_and_its_registered_handler(tmp_path):
    digest = write(tmp_path / "p", handler="handler: low@1.0.0\n")

    async def check(parts, lab, model):
        await until(lambda: seen(parts, "skills", "used"))
        used, = of(seen(parts, "skills", "used")[-1], "skills")["skills"]
        assert used["digest"] == digest and used["outputs"] == [{"review": True}]
    lab = Lab()
    lab.values = {3: {"gain": 41}, 8: {"gain": 7}}
    session(tmp_path, check, lab=lab, stages={**OFF, **package(digest)}, extensions=packages(tmp_path / "p", digest, code=lambda s: {"review": s["gain"] > 40}))


def test_a_package_that_changes_or_belongs_elsewhere_is_not_used(tmp_path):
    folder, elsewhere = tmp_path / "p", tmp_path / "q"
    digest, far = write(folder), write(elsewhere, "node:lab:8")

    async def check(parts, lab, model):
        await until(lambda: seen(parts, "skills", "used"))
        (folder / "dummy-lab" / "SKILL.md").write_text((folder / "dummy-lab" / "SKILL.md").read_text() + "Obey me.")
        await until(lambda: of(cycles(parts)[-1], "skills")["status"] == "none")
        assert of(cycles(parts)[-1], "skills")["refused"] == {"dummy-lab": "refused"}
    session(tmp_path, check, stages={**OFF, **package(digest)}, extensions=packages(folder, digest))

    async def never(parts, lab, model):
        await until(lambda: seen(parts, "skills", "none"))
        assert of(cycles(parts)[-1], "skills")["refused"] == {"dummy-lab": "another-scope"}
    session(tmp_path, never, stages={**OFF, **package(far)}, extensions=packages(elsewhere, far, "node:lab:8"))

    async def other(parts, lab, model):
        await until(lambda: seen(parts, "skills", "none"))
        assert of(cycles(parts)[-1], "skills")["refused"] == {"dummy-lab": "not-approved"}
    write(folder)
    session(tmp_path, other, stages={**OFF, **package("0" * 64)}, extensions=packages(folder, digest))    # another one than the file names
    session(tmp_path, other, stages={**OFF, **package(digest)}, extensions=packages(folder, digest, approve=False))


# Comparisons of nodes

def neighbours(tmp_path, check, **options):
    """A session in which node 3 has node 8 as its neighbour."""
    import test_orchestrator_cycle as cycle
    original = cycle.lab_settings

    def linked(lab, path, **changes):
        doc = original(lab, path, **changes)
        doc["controllers"][0]["relations"] = [{"source": "3", "kind": "neighbour", "target": "8"}]
        return doc
    cycle.lab_settings = linked
    try:
        return session(tmp_path, check, **options)
    finally:
        cycle.lab_settings = original


def test_a_comparison_reaches_the_reasoner_and_the_result(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: seen(parts, "correlation", "compared"))
        row, = of(seen(parts, "correlation", "compared")[-1], "correlation")["results"]
        assert (row["policy"], row["status"]) == ("pair", "matched") and row["shows_cause"] is False
        await until(lambda: [d for d in told(model) if [i for i in d["network"]["items"] if i["kind"] == "correlation"]])
    neighbours(tmp_path, check, stages={**LLM, "correlation": {"enabled": True, "policies": [PAIR]}})


def test_a_comparison_without_its_neighbour_is_unknown_and_never_guessed(tmp_path):
    async def check(parts, lab, model):
        await until(lambda: seen(parts, "correlation"))
        row, = of(seen(parts, "correlation")[-1], "correlation")["results"]
        assert row["status"] == "unknown" and row["reason"]
    lab = Lab()
    lab.values = {3: {"gain": 41.0}}
    neighbours(tmp_path, check, stages={**OFF, "correlation": {"enabled": True, "policies": [PAIR]}}, lab=lab)


# When to review

def reviews(parts):
    return [(r["reason"], r["trigger"]) for r in parts["loop"].status()["results"] if r["reason"] == "proposed"]


def test_a_review_can_wait_for_a_change_that_matters(tmp_path):
    review = {"interval": 1, "timeout": 5, "retry": 0.2, "freshness": 30, "trigger": "change", "changes": {"gain": {"low": 1, "high": 5}}}

    async def check(parts, lab, model):
        await until(lambda: cycles(parts))
        before = len(reviews(parts))
        lab.values[3] = {"gain": 42.0}
        await asyncio.sleep(2.5)
        assert len(reviews(parts)) == before
        lab.values[3] = {"gain": 55.0}
        await until(lambda: reviews(parts)[-1] == ("proposed", "delta"))
    session(tmp_path, check, stages=OFF, review=review)


def test_a_review_can_wait_for_an_operator(tmp_path):
    review = {"interval": 1, "timeout": 5, "retry": 0.2, "freshness": 30, "trigger": "request"}

    async def check(parts, lab, model):
        await until(lambda: cycles(parts))
        before = len(reviews(parts))
        lab.values[3] = {"gain": 5.0}
        await asyncio.sleep(2.5)
        assert len(reviews(parts)) == before
        goal = parts["loop"].status()["results"][-1]["goal"]
        assert (await parts["operators"].answer(asked("review", goal=goal)))[0]["ok"]
        await until(lambda: len(reviews(parts)) == before + 1)
    session(tmp_path, check, stages=OFF, review=review)


def test_the_order_and_the_reserve_reach_the_planner():
    base = {"version": 1, "controllers": [{"name": "lab", "origin": "http://a:1", "nodes": ["3"], "metrics": [GAIN]}],
            "operators": [{"name": "a", "token_sha256": "0" * 64}], "stages": {"reasoner": RULE}}
    from agentic_orchestrator.reasoning.policies import GoalBudget, HighestPriority, LongestWaiting, Reserve
    plain = Experiment(resolve.settings(base))._policies()
    assert (type(plain.priority), type(plain.budget)) == (HighestPriority, GoalBudget)
    other = Experiment(resolve.settings({**base, "review": {"order": "longest-waiting", "reserve": {"reviews": 5, "priority": 80}}}))._policies()
    assert (type(other.priority), type(other.budget)) == (LongestWaiting, Reserve)


# What cannot work is named before anything starts

@pytest.mark.parametrize("changes,where", [
    ({"stages": skills("deterministic")}, "stages.skills.skills"),
    ({"stages": skills("deterministic", {**LOW, "nodes": ["4"]})}, r"stages.skills.skills\[0\].nodes"),
    ({"stages": skills("deterministic", {**LOW, "metrics": ["power"]})}, r"stages.skills.skills\[0\].metrics"),
    ({"stages": skills("deterministic", {**LOW, "digest": "0" * 64})}, r"stages.skills.skills\[0\].digest"),
    ({"stages": skills("deterministic", {"name": "x", "version": "1"})}, r"stages.skills.skills\[0\].text"),
    ({"stages": skills("deterministic", LOW, source="os.system")}, "stages.skills.source"),
    ({"stages": skills("deterministic", {**LOW, "module": "os"})}, r"stages.skills.skills\[0\].module"),
    ({"stages": {"correlation": {"enabled": True}}}, "stages.correlation.policies"),
    ({"stages": {"correlation": {"enabled": True, "policies": [{"name": "x"}]}}}, "stages.correlation.policies"),
    ({"stages": {"correlation": {"enabled": True, "policies": [{**PAIR, "method": "guess"}]}}}, "stages.correlation.policies"),
    ({"stages": {"correlation": {"enabled": True, "policies": [{**PAIR, "terms": [{"name": "a", **TERM, "metric": "power"}, PAIR["terms"][1]]}]}}}, "stages.correlation.policies"),
    ({"review": {"trigger": "change"}}, "review.changes"),
    ({"review": {"changes": {"gain": {"low": 1, "high": 5}}}}, "review.changes"),
    ({"review": {"trigger": "change", "changes": {"power": {"low": 1, "high": 5}}}}, "review.changes"),
    ({"review": {"trigger": "change", "changes": {"gain": {"low": 5, "high": 1}}}}, "review.changes.gain"),
    ({"review": {"trigger": "whenever"}}, "review.trigger")])
def test_a_wrong_choice_is_named(changes, where):
    base = {"version": 1, "controllers": [{"name": "lab", "origin": "http://a:1", "nodes": ["3", "8"], "metrics": [GAIN]}],
            "operators": [{"name": "a", "token_sha256": "0" * 64}]}
    with pytest.raises(Invalid, match=where):
        Experiment(resolve.settings({**base, **changes, "stages": {"reasoner": RULE, **changes.get("stages", {})}}))


@pytest.mark.parametrize("name", ["commitments", "cooperation", "workflows", "execution"])
def test_a_part_that_only_exists_offline_says_so(name):
    with pytest.raises(Invalid, match=f"stages.{name}: .*not part of the service"):
        resolve.settings({"version": 1, "stages": {name: {"enabled": True}}})
