"""One router for all model calls, against local DUMMY endpoints only."""

import asyncio
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator_lab import FakeModel, Lab, advice, lab_settings, until  # noqa: E402

from agentic_orchestrator.config import resolve  # noqa: E402
from agentic_orchestrator.reasoning.providers.router import ModelRouter, SCHEMAS  # noqa: E402
from agentic_orchestrator.reasoning.reasoner import NoReply  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402
from test_orchestrator_experiment import activate, results  # noqa: E402

ANSWER = SCHEMAS["object"](word={"type": "string"})


def settings(endpoint="http://127.0.0.1:1/v1/chat/completions", models=None, stages=None, **more):
    models = {"default": {"endpoint": endpoint, "model": "dummy"}} if models is None else models
    return resolve.settings({"version": 1, "models": models, "stages": stages or {}, **more})


def ask(router, stage="intent", name="default", answer=ANSWER):
    return router.stage(stage, name).ask("Say a word.", {"n": 1}, answer)


def run(check, *models, **options):
    async def go():
        async with asyncio.TaskGroup():
            for model in models:
                await model.__aenter__()
            try:
                return await asyncio.wait_for(check(*models), 15)
            finally:
                for model in models:
                    await model.__aexit__()
    return asyncio.run(go())


# One instance

def test_every_stage_shares_the_default_model_unless_it_names_another_one():
    other = {"default": {"endpoint": "http://127.0.0.1:1/v1/x", "model": "a"}, "small": {"endpoint": "http://127.0.0.1:1/v1/x", "model": "b"}}
    router = ModelRouter(settings(models=other))
    assert router.stage("intent", "default").client is router.stage("reasoner", "default").client
    assert router.stage("evaluation", "small").client is not router.stage("reasoner", "default").client
    assert {k: v["stages"] for k, v in router.status()["models"].items()} == {"default": ["intent", "reasoner"], "small": ["evaluation"]}


def test_an_unused_model_needs_no_key_and_no_network():
    models = {"default": {"endpoint": "http://127.0.0.1:1/v1/x", "model": "a"},
              "paid": {"endpoint": "https://nowhere.invalid/v1/x", "model": "b", "api_key_file": "/missing"}}
    router = ModelRouter(settings(models=models))
    router.stage("reasoner", "default")
    with pytest.raises(resolve.Invalid, match="models.paid: the secret cannot be read"):
        router.stage("intent", "paid")


@pytest.mark.parametrize("changes, where", [
    ({"api_key_env": "KEY", "endpoint": "http://model:80/v1/x"}, "models.default.endpoint"),
    ({"input_price": 1}, "budgets.cost_micros")])
def test_a_key_in_clear_text_and_a_price_without_a_budget_are_refused(changes, where):
    with pytest.raises(resolve.Invalid) as caught:
        ModelRouter(settings(models={"default": {"endpoint": "http://127.0.0.1:1/v1/x", "model": "a"} | changes}),
                    env={"KEY": "hidden"}).stage("intent", "default")
    assert str(caught.value).startswith(where) and "hidden" not in str(caught.value)


# Questions of a stage

def test_a_stage_gets_a_checked_object_and_the_model_gets_only_what_it_needs():
    async def check(model):
        router = ModelRouter(settings(model.endpoint))
        assert await ask(router) == {"word": "yes"}
        sent, = model.seen
        assert sent["model"] == "dummy" and sent["response_format"]["json_schema"]["schema"] == ANSWER and "tools" not in sent
        assert json.loads(sent["messages"][1]["content"]) == {"n": 1}
        spent = router.status()
        assert spent["budget"]["input_tokens"] == {"spent": 100, "limit": 1_000_000}
        assert spent["stages"]["intent"]["output_tokens"]["spent"] == 20
    run(check, FakeModel(lambda m: {"word": "yes"}))


@pytest.mark.parametrize("answer, reason", [
    ({"word": "yes", "more": 1}, "malformed"), ("no json", "malformed"), ({}, "malformed"), (500, "status"), (403, "refused"), (429, "rate-limited"),
    ({"message": {"content": None, "tool_calls": [{"id": "x"}]}, "finish_reason": "tool_calls"}, "tool-call"),
    ({"message": {"content": "{\"wo"}, "finish_reason": "length"}, "truncated"),
    ({"message": {"content": "", "refusal": "no"}, "finish_reason": "stop"}, "declined")])
def test_a_failure_has_a_fixed_reason_and_no_answer_is_made_up(answer, reason):
    async def check(model):
        router = ModelRouter(settings(models={"default": {"endpoint": model.endpoint, "model": "dummy", "retries": 0}}))
        with pytest.raises(NoReply) as caught:
            await ask(router)
        assert caught.value.reason == reason and len(model.seen) == 1
    run(check, FakeModel(lambda m: answer))


def test_a_model_that_does_not_answer_ends_in_time():
    async def check(model):
        router = ModelRouter(settings(models={"default": {"endpoint": model.endpoint, "model": "dummy", "timeout": 0.2}}))
        with pytest.raises(NoReply, match="timeout"):
            await ask(router)
        assert router.status()["budget"]["input_tokens"]["spent"] > 100    # unknown use keeps the full charge
    run(check, FakeModel(lambda m: asyncio.sleep(5)))


def test_stages_wait_for_a_shared_model_instead_of_failing():
    async def slow(message):
        await asyncio.sleep(0.05)
        return {"word": "yes"}

    async def check(model):
        router = ModelRouter(settings(model.endpoint))
        assert await asyncio.gather(*(ask(router, stage) for stage in ("intent", "evaluation", "intent"))) == [{"word": "yes"}] * 3
        assert model.most == 1
    run(check, FakeModel(slow))


# Budgets

def test_the_total_and_the_share_of_a_stage_both_limit_a_call():
    limits = {"input_tokens": 100_000, "output_tokens": 10_000, "stages": {"intent": {"input_tokens": 1_000, "output_tokens": 2_050}}}

    async def check(model):
        models = {"default": {"endpoint": model.endpoint, "model": "dummy", "input_tokens": 1000, "output_tokens": 2000}}
        router = ModelRouter(settings(models=models, budgets=limits))
        await ask(router)
        with pytest.raises(NoReply, match="budget"):
            await ask(router)    # 100 of 1000 input tokens are spent, and one call may need 1000
        assert await ask(router, "evaluation") == {"word": "yes"}
        assert len(model.seen) == 2 and router.status()["budget"]["input_tokens"]["spent"] == 200
        router = ModelRouter(settings(models=models, budgets={"input_tokens": 1_100, "output_tokens": 10_000}))
        await ask(router)
        await ask(router, "evaluation")
        with pytest.raises(NoReply, match="budget"):
            await ask(router, "skills")
        assert len(model.seen) == 4
    run(check, FakeModel(lambda m: {"word": "yes"}))


def test_a_price_is_counted_and_limited():
    async def check(model):
        models = {"default": {"endpoint": model.endpoint, "model": "dummy", "input_price": 10, "output_price": 100, "input_tokens": 1000, "output_tokens": 100}}
        router = ModelRouter(settings(models=models, budgets={"cost_micros": 20_500}))
        await ask(router)
        assert router.status()["budget"]["cost_micros"] == {"spent": 3000, "limit": 20_500}
        with pytest.raises(NoReply, match="budget"):
            await ask(router)
    run(check, FakeModel(lambda m: {"word": "yes"}))


def test_an_unknown_stage_has_no_budget_of_its_own():
    with pytest.raises(resolve.Invalid, match="budgets.stages.nothing"):
        settings(budgets={"stages": {"nothing": {"input_tokens": 1}}})


# Keys

def test_the_key_is_sent_only_to_its_model_and_read_again_when_it_changes(tmp_path):
    key = tmp_path / "key"
    key.write_text("hidden-1")
    key.chmod(0o600)

    async def check(paid, free):
        models = {"default": {"endpoint": paid.endpoint, "model": "a", "api_key_file": str(key)}, "free": {"endpoint": free.endpoint, "model": "b"}}
        found = settings(models=models)
        router = ModelRouter(found)
        await ask(router)
        key.write_text("hidden-2")
        await ask(router)
        await ask(router, "evaluation", "free")
        assert ["hidden-1" in h for h in paid.heads] == [True, False] and "hidden-2" in paid.heads[1]
        assert "authorization" not in free.heads[0].lower()
        assert "hidden" not in json.dumps([router.status(), resolve.describe(found), repr(found)])
    run(check, FakeModel(lambda m: {"word": "yes"}), FakeModel(lambda m: {"word": "yes"}))


# In the loop

def experiment(tmp_path, check, model, *, models=None, stage=None, log=None, **changes):
    async def go():
        async with Lab() as lab, model:
            doc = lab_settings(lab, tmp_path, **changes)
            doc["models"] = models(model) if models else {"default": {"endpoint": model.endpoint, "model": "dummy", "timeout": 2}}
            doc["stages"] = {"reasoner": {"enabled": True, **(stage or {})}}
            parts = Experiment(resolve.settings(doc), log=log).build()
            await asyncio.wait_for(parts.run(lambda: check(parts)), 20)
            return parts, lab
    return asyncio.run(go())


def test_the_model_reviews_a_goal_with_what_the_controller_said(tmp_path):
    lines = []

    async def check(parts):
        activate(parts)
        await until(lambda: len(results(parts)) >= 2)
    model = FakeModel()
    parts, lab = experiment(tmp_path, check, model, log=lines.append)
    answer = results(parts)[0]["context"]["answer"]
    assert answer["decision"] == "review" and answer["rationale"] == "DUMMY rule." and answer["tried"] == [["model-default", "answered"]]
    sent = json.loads(model.seen[0]["messages"][1]["content"])
    kinds = {i["kind"] for i in sent["network"]["items"]}
    assert {"node", "evidence", "application", "operation"} <= kinds and sent["goal"]["objective"] == "Watch the gain"
    assert "DUMMY rule" not in "".join(lines) and not lab.calls
    assert parts["models"].status()["stages"]["reasoner"]["input_tokens"]["spent"] >= 200


def test_a_swap_of_the_model_is_only_a_change_of_the_configuration(tmp_path):
    async def check(parts):
        activate(parts)
        await until(lambda: results(parts))
    parts, _ = experiment(tmp_path, check, FakeModel(), stage={"model": "other"}, models=lambda m: {"other": {"endpoint": m.endpoint, "model": "swapped", "timeout": 2}})
    assert results(parts)[0]["context"]["answer"]["tried"] == [["model-other", "answered"]]


@pytest.mark.parametrize("fallback, reason", [("none", "failed"), ("deterministic", "proposed")])
def test_a_failed_model_gives_no_advice_or_the_named_fallback(tmp_path, fallback, reason):
    async def check(parts):
        activate(parts)
        await until(lambda: results(parts, reason))
    parts, _ = experiment(tmp_path, check, FakeModel(lambda m: 500), stage={"fallback": fallback})
    found = results(parts, reason)[0]
    if fallback == "none":
        assert not results(parts) and "answer" not in found["context"]
    else:
        assert [name for name, _ in found["context"]["answer"]["tried"]] == ["model-default", "deterministic"]
        assert found["context"]["answer"]["rationale"].startswith("Rule:")


def test_a_cancelled_goal_uses_no_late_answer(tmp_path):
    from test_orchestrator_experiment import request
    started = asyncio.Event()

    async def slow(message):
        started.set()
        await asyncio.sleep(0.5)
        return advice(message)

    async def check(parts):
        activate(parts)
        await started.wait()
        assert parts["operators"].handle(request("cancel", revision=2))[0]["ok"]
        await until(lambda: parts["loop"].status()["results"])
        await asyncio.sleep(0.2)
    parts, _ = experiment(tmp_path, check, FakeModel(slow))
    assert not results(parts)


def test_the_model_must_be_able_to_answer_within_a_review(tmp_path):
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    doc = lab_settings(lab, tmp_path, stages={"reasoner": {"enabled": True}}, models={"default": {"endpoint": "http://127.0.0.1:1/v1/x", "model": "a"}})
    with pytest.raises(resolve.Invalid, match="review.timeout: must be longer"):
        Experiment(resolve.settings(doc))


def test_a_file_without_a_model_loads_no_provider(tmp_path):
    lab = Lab()
    lab.origin = "http://127.0.0.1:1"
    unused = {"default": {"endpoint": "https://nowhere.invalid/v1/x", "model": "a", "api_key_file": "/missing"}}
    parts = Experiment(resolve.settings(lab_settings(lab, tmp_path, models=unused))).build()
    assert "models" not in parts.names
