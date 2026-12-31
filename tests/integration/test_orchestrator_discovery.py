"""What a configured controller offers is found, not listed by hand. What it means is stated, not guessed."""

import asyncio
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from orchestrator_lab import FakeModel, Lab, lab_settings, observed, until  # noqa: E402

from agentic_orchestrator.config import resolve  # noqa: E402
from agentic_orchestrator.config.reader import read  # noqa: E402
from agentic_orchestrator.runtime.experiment import Experiment  # noqa: E402
from test_orchestrator_experiment import activate, results, running  # noqa: E402

GAIN = {"field": "gain", "unit": "dB", "time": "sent"}


def controllers(*labs, metrics=(), **more):
    return [{"name": lab.name, "origin": lab.origin, "nodes": [3, 8], "metrics": list(metrics), **more} for lab in labs]


def view(message):
    return json.loads(message["messages"][1]["content"])["network"]


def reviewed(tmp_path, *, lab=None, metrics=(GAIN,), check=None, answer=None, others=(), **more):
    """Run until the model has seen the network. Return (what it saw first, parts, lab, model)."""
    async def go():
        async with lab or Lab() as found, FakeModel(**({"answer": answer} if answer else {})) as model:
            for other in others:
                await other.__aenter__()
            doc = lab_settings(found, tmp_path, controllers=controllers(found, *others, metrics=metrics, **more), stages={"reasoner": {"enabled": True}},
                               models={"default": {"endpoint": model.endpoint, "model": "dummy", "timeout": 2}})
            parts = Experiment(resolve.settings(doc)).build()

            async def until_seen():
                await observed(parts, found, *others)
                activate(parts)
                await until(lambda: results(parts))
                if check:
                    await check(parts, found, model)
            try:
                await asyncio.wait_for(parts.run(until_seen), 20)
            finally:
                for other in others:
                    await other.__aexit__()
            return view(model.seen[-1]), parts, found, model
    return asyncio.run(go())


def values(seen):
    return {i["value"] for i in items(seen, "evidence") if i["metric"] != "inventory.listed"}


def items(seen, kind):
    return [i for i in seen["items"] if i["kind"] == kind]


# Without a word about the metrics

def test_apps_tools_and_metrics_are_found_and_an_undescribed_metric_stays_unknown(tmp_path):
    lab = Lab({"Demo": (3, 8), "Other": (3,)})
    lab.values = {3: {"gain": 41.0}}
    seen, parts, lab, _ = reviewed(tmp_path, lab=lab, metrics=())
    assert len(items(seen, "application")) == 2 and len(items(seen, "measurement")) == 2
    assert not any("unit" in i for i in items(seen, "measurement"))
    assert not values(seen) and not lab.calls    # a value without a stated meaning is no evidence
    assert {r["metric"] for r in items(seen, "evidence")} == {"inventory.listed"}


# With a stated meaning

def test_a_described_metric_becomes_evidence_wherever_it_is_found(tmp_path):
    lab = Lab()
    lab.values = {3: {"gain": 41.0}, 8: {"gain": 7.0}}

    async def check(parts, lab, model):
        assert parts["reasoner"].status()["bound"] == 2 and parts["reasoner"].status()["unbound"] == []
    seen, parts, lab, _ = reviewed(tmp_path, lab=lab, check=check)
    found = {i["metric"]: i for i in items(seen, "evidence")}
    assert found["gain"]["value"] == 41.0 and found["gain"]["unit"] == "dB"
    assert all(i["unit"] == "dB" for i in items(seen, "measurement"))
    assert values(seen) == {41.0}    # another node
    assert not lab.calls and {g.split("?")[0].split("/")[1] for g in lab.gets} == {"mcp", "apps", "observations"}
    assert not any(g.endswith("/measurements") for g in lab.gets)    # no queue of an app is read


def test_a_metric_without_a_known_time_is_described_but_never_evidence(tmp_path):
    lab = Lab()
    lab.values = {3: {"gain": 41.0}}
    seen, parts, *_ = reviewed(tmp_path, lab=lab, metrics=[{"field": "gain", "unit": "dB"}])
    assert {i["metric"] for i in items(seen, "evidence")} == {"inventory.listed"}
    assert all(i["unit"] == "dB" for i in items(seen, "measurement"))
    assert ["gain", "unqualified"] in seen["unknown"]


def test_the_node_can_name_its_own_time_and_sample(tmp_path):
    import time
    lab = Lab()
    lab.fields = ["gain", "measured_at", "sample"]
    lab.values = {3: {"gain": 41.0, "measured_at": time.time() + 0.5, "sample": "s-1"}}

    async def later(parts, lab, model):
        lab.values = {3: {"gain": 42.0, "measured_at": time.time(), "sample": "s-2"}}
        await until(lambda: any(i.get("value") == 42.0 for m in model.seen for i in items(view(m), "evidence")))
    reviewed(tmp_path, lab=lab, check=later, metrics=[{"field": "gain", "unit": "dB", "time": "node", "time_field": "measured_at", "identity_field": "sample"}])


def test_a_field_with_an_unusual_name_gets_a_plain_one(tmp_path):
    lab = Lab()
    lab.fields, lab.values = ["Rate (kbps)"], {3: {"Rate (kbps)": 12}}
    seen, *_ = reviewed(tmp_path, lab=lab, metrics=[{"field": "Rate (kbps)", "name": "rate", "unit": "kbps", "time": "sent"}])
    assert {i["metric"]: i["value"] for i in items(seen, "evidence")}["rate"] == 12


def test_a_model_can_ask_for_a_newer_value_but_only_of_a_described_metric(tmp_path):
    def curious(message):
        from orchestrator_lab import advice
        network = view(message)
        asked = len([i for i in network["items"] if i["kind"] == "evidence"]) > 2
        wanted = [i["id"] for i in network["items"] if i["kind"] == "measurement"]
        return advice(message) if asked or not wanted else advice(message, decision="observe", observations=wanted[:1])
    lab = Lab()
    lab.values = {3: {"gain": 41.0}}
    _, parts, _, model = reviewed(tmp_path, lab=lab, answer=curious)
    rounds = results(parts)[0]["context"]["rounds"]
    assert rounds[0]["requests"][0][0] == "observation" and rounds[0]["requests"][0][-1] in ("found", "nothing-new")


# Descriptions of the network

def test_stated_relations_are_shown_and_only_between_nodes_that_exist(tmp_path):
    lab = Lab({"Demo": (3, 8)})
    seen, parts, *_ = reviewed(tmp_path, lab=lab, relations=[{"source": 3, "kind": "neighbour", "target": 8}])
    assert [i["relation"] if "relation" in i else i for i in items(seen, "relation")]
    seen, parts, *_ = reviewed(tmp_path, lab=Lab({"Demo": (3,)}), relations=[{"source": 3, "kind": "neighbour", "target": 8}])
    assert not items(seen, "relation")
    seen, *_ = reviewed(tmp_path, lab=Lab())
    assert not items(seen, "relation")    # never drawn from names


# Changes

def test_an_app_that_comes_and_goes_changes_the_context(tmp_path):
    lab = Lab()
    lab.values = {3: {"gain": 41.0}}

    async def check(parts, lab, model):
        lab.apps = {"Demo": (3, 8), "Late": (3,)}
        await until(lambda: len(items(view(model.seen[-1]), "application")) == 2)
        lab.apps = {"Late": (3,)}
        await until(lambda: len(items(view(model.seen[-1]), "application")) == 1)
        await until(lambda: parts["reasoner"].status()["bound"] == 1)
        lab.fields = ["loss"]    # the metric is gone although the node still sends it
        await until(lambda: parts["reasoner"].status()["bound"] == 0)
        assert parts["reasoner"].status()["unbound"] == [{"source": "readings-lab", "metric": "gain", "node": None, "reason": "not-advertised"}]
        await until(lambda: {i["metric"] for i in items(view(model.seen[-1]), "evidence")} == {"inventory.listed"})
    reviewed(tmp_path, lab=lab, check=check)


def test_a_restarted_controller_is_a_new_one_for_the_context(tmp_path):
    async def check(parts, lab):
        await until(lambda: parts["context"].snapshot(True))
        first = parts["context"].snapshot(True)
        lab.instance = "6f6a7a52-7f5e-4f0c-9d5e-000000000002"
        await until(lambda: parts["context"].snapshot(True).controllers[0].instance == lab.instance)
        assert parts["context"].snapshot(True).generation > first.generation
    running(tmp_path, check)


def test_one_controller_that_fails_leaves_the_other_one_usable(tmp_path):
    first, second = Lab(), Lab({"Far": (3, 8)}, name="far", instance="6f6a7a52-7f5e-4f0c-9d5e-000000000009")
    first.values = second.values = {3: {"gain": 41.0}}

    async def check(parts, lab, model):
        activate(parts, "g2", "node:far:3")
        await until(lambda: any(r["goal"] == "g2" for r in results(parts)))
        second.down = True
        before = len(model.seen)
        await until(lambda: len(model.seen) > before + 2)
        network = view(model.seen[-1])
        assert "Demo" in json.dumps(network) and "Far" not in json.dumps(network)
        second.down = False
        ended = len([r for r in results(parts) if r["goal"] == "g2"])
        await until(lambda: len([r for r in results(parts) if r["goal"] == "g2"]) > ended)
    reviewed(tmp_path, lab=first, others=(second,), check=check)
    assert not first.calls and not second.calls


def test_a_node_outside_the_scope_is_not_shown_and_not_read_into_evidence(tmp_path):
    lab = Lab({"Demo": (3, 8, 94)})
    lab.values = {3: {"gain": 41.0}, 94: {"gain": 99.0}}
    seen, parts, *_ = reviewed(tmp_path, lab=lab)
    assert values(seen) == {41.0}
    # A tool's own schema can still name other nodes. That is what the tool says, and no permission.
    assert '"94"' not in json.dumps([i for i in seen["items"] if i["kind"] != "operation"])


# The file

@pytest.mark.parametrize("metric, where", [
    ({"field": "gain"}, "controllers[0].metrics[0].unit"), ({"field": "a b", "unit": "dB"}, "controllers[0].metrics[0].name"),
    ({"field": "gain", "unit": "dB", "time": "node"}, "controllers[0].metrics[0].time_field"),
    ({"field": "gain", "unit": "dB", "time": "sent", "time_field": "t", "identity_field": "i"}, "controllers[0].metrics[0].time_field"),
    ({"field": "gain", "unit": "dB", "type": "state"}, "controllers[0].metrics[0].states"),
    ({"field": "gain", "unit": "dB", "minimum": 2, "maximum": 1}, "controllers[0].metrics[0].maximum"),
    ({"field": "gain", "unit": "dB", "name": "inventory.listed"}, "controllers[0].metrics[0].name")])
def test_a_wrong_description_is_named(metric, where):
    with pytest.raises(resolve.Invalid) as caught:
        resolve.settings({"version": 1, "controllers": [{"name": "lab", "origin": "http://a:1", "nodes": [3], "metrics": [metric]}]})
    assert str(caught.value).startswith(where + ":")


def test_a_relation_needs_two_nodes_of_the_scope():
    base = {"name": "lab", "origin": "http://a:1", "nodes": [3, 8]}
    for relation in ({"source": 3, "kind": "near", "target": 9}, {"source": 3, "kind": "near", "target": 3}):
        with pytest.raises(resolve.Invalid, match=r"controllers\[0\]\.relations\[0\]"):
            resolve.settings({"version": 1, "controllers": [base | {"relations": [relation]}]})


def test_the_description_is_easy_to_write():
    text = """version: 1
controllers:
  - name: lab
    origin: "http://a:1"
    nodes: [3, 8]
    metrics:
      - {field: gain, unit: dB, time: sent}
    relations:
      - {source: 3, kind: neighbour, target: 8}
"""
    one, = resolve.settings(read(text)).controllers
    assert one.metrics[0].label == "gain" and one.metrics[0].max_age == 30 and one.relations[0].directed is False
