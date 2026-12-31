"""Runs one experiment file in this process and prints what was built, loaded, contacted and written.

Usage: profile_probe.py ROOT FILE FOLDER [CHANGES as JSON [again|withheld]]. "again" only looks at what
a restart finds, and "withheld" at why nothing is suggested. Only the addresses, the times and the
directories of the file are replaced. An audit hook sees every connection, process and written file.
"""

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import yaml

root, file, folder = map(Path, sys.argv[1:4])
changes = json.loads(sys.argv[4]) if len(sys.argv) > 4 else {}
sys.path[:0] = [str(root), str(root / "tests")]

from orchestrator_lab import FakeModel, McpLab, advice, answers, call, calls, observed, offered, until  # noqa: E402

TOKEN = "t" * 40
connects, writes, started = set(), set(), []


def watch(event, args):
    if event == "socket.connect" and type(args[1]) is tuple:
        connects.add(args[1][1])
    elif event == "open" and type(args[1]) is str and set(args[1]) & set("wax+"):
        writes.add(str(args[0]))
    elif event in ("subprocess.Popen", "os.fork", "os.system", "os.posix_spawn"):
        started.append(event)


def answer(message):
    """A DUMMY model that knows every question of the service by what it asks about."""
    if message["model"] not in asked:
        asked[message["model"]] = set()
    data, seen = json.loads(message["messages"][1]["content"]), asked[message["model"]].add
    if "request" in data:
        seen("intent")
        return {"target": "n1", "objective": "Raise the gain of node 3", "constraints": [], "lifetime_seconds": None, "question": None}
    if "network" in data:
        seen("reasoner")
        if message.get("tools") and not answers(message):
            return calls(call(offered(message, "get_measurements"), {}))
        return advice(message)
    if "operations" in data:
        seen("planning")
        return {"operation": data["operations"][0]["id"], "inputs": [50], "purpose": "DUMMY", "uncertainty": 0.3}
    if "simulation" in data:
        seen("twin")
        return {"verdict": "supports", "reason": "DUMMY", "uncertainty": 0.2}
    if "guides" in data:
        seen("skills")
        return {"guides": [data["guides"][0]["name"]]}
    if "check" in data:
        seen("evaluation")
        return {"outcome": data["check"], "reason": "DUMMY", "uncertainty": 0.1}
    seen("assurance")
    return {"verdict": "admit", "reason": "sound", "uncertainty": 0.2}


asked = {}


def merged(base, change):
    if type(base) is dict and type(change) is dict:
        return base | {k: merged(base.get(k), v) for k, v in change.items()}
    return change


def document(lab, model):
    doc = merged(yaml.safe_load(file.read_text()), changes)
    token = folder / "alice.token"
    token.write_text(TOKEN)
    token.chmod(0o600)
    doc["controllers"][0]["origin"] = lab.origin
    doc["operators"] = [{"name": "alice", "token_file": str(token)}]
    doc["context"] = doc.get("context", {}) | {"every": 0.2, "wait": 2}
    doc["review"] = {"interval": 1, "timeout": 8, "retry": 0.2, "freshness": 30}
    for one in doc.get("models", {}).values():
        one |= {"endpoint": model.endpoint, "timeout": 2, "retries": 0}
    for name in doc.get("persistence", {}):
        place = folder / name
        place.mkdir(mode=0o700, exist_ok=True)
        doc["persistence"][name] = str(place)
    if doc.get("stages", {}).get("evaluation", {}).get("enabled"):
        doc["stages"]["evaluation"]["window"] = 1.5
    path = folder / "experiment.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    path.chmod(0o600)
    return path


def acts(lab):
    """Let the DUMMY operation change the node at once."""
    def result(name, arguments, found):
        if not name.endswith("_tune_once"):
            return found
        lab.values[arguments["node_id"]] = {"gain": float(arguments["gain"])}
        return {"success": True, "result": {"result": {"status": "queued"}, "request_id": "r-1"}}
    return result


async def go():
    async with McpLab() as lab, FakeModel(answer) as model:
        path = document(lab, model)
        lab.result = acts(lab)
        names = {int(one.origin.rsplit(":", 1)[1]): name for one, name in ((lab, "controller"), (model, "model"))}
        sys.addaudithook(watch)
        from agentic_orchestrator.config.resolve import load
        from agentic_orchestrator.runtime.experiment import Experiment
        parts = Experiment(load(str(path))).build()
        found = {}

        async def ask(action, **more):
            line = json.dumps({"version": 1, "token": TOKEN, "request": {"action": action, **more}}).encode()
            return (await parts["operators"].answer(line))[0]

        def cycles():
            return [r["cycle"] for r in parts["loop"].status()["results"] if "cycle" in r]

        def shown():
            return next((c["candidate"] for c in cycles() if c.get("candidate")), None)

        async def ready():
            await until(lambda: parts["context"].snapshot(True))
            await observed(parts, lab)
            if sys.argv[5:] == ["again"]:
                await until(cycles)
                found["outcomes"] = [[o["state"], o["outcome"]] for o in (await ask("outcomes"))["outcomes"]]
                found["notes"] = [[n["kind"], n["version"]] for n in (await ask("notes"))["notes"]]
                found["execution"] = sorted({c["execution"] for c in cycles()})
                return
            stages = yaml.safe_load(path.read_text()).get("stages", {})
            on = {name: stage.get("mode") for name, stage in stages.items() if stage.get("enabled")}
            if "intent" in on or "profile" in yaml.safe_load(path.read_text()):
                said = await ask("intent", text="Raise the gain of node 3", request_id="r1")
                found["intent"], goal, revision = said["state"], said["goal"], said["revision"]
            else:
                goal, revision = "g1", 1
                assert (await ask("draft", goal=goal, request_id="r1", text="Raise the gain", constraints=[], priority=50, budget=20,
                                  freshness_seconds=30, environment="experiment", resource="node:lab:3",
                                  expires_at=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(timespec="seconds")))["ok"]
                found["intent"] = "draft"
            if found["intent"] == "draft":
                assert (await ask("activate", goal=goal, revision=revision, request_id="r2"))["ok"]
            await until(cycles)
            if on.get("tools") == "manual":
                found["looked"] = (await ask("tools"))["ok"]
            if sys.argv[5:] == ["withheld"]:
                one = await until(lambda: next((c for c in cycles() if c.get("withheld")), None))
                row = next(s for s in one["stages"] if s["stage"] == one["withheld"]["stage"])
                found.update(withheld={name: row[name] for name in ("stage", "reason")}, shown=shown() is not None)
                return
            if "planning" in on:
                if on.get("assurance") == "manual":
                    await until(lambda: [c for c in cycles() if c.get("withheld")])
                    waiting = (await ask("suggestions"))["suggestions"][0]["id"]
                    found["withheld"] = shown() is None
                    assert (await ask("verdict", candidate=waiting, verdict="admit"))["ok"]
                    await until(lambda: [c for c in cycles() if c.get("withheld", {}).get("stage") == "governance"])
                    assert (await ask("approve", candidate=waiting))["ok"]
                one = await until(shown)
                found["candidate"] = {"operation": one["operation"], "authorized": one["authorized"]}
                await asyncio.sleep(0.1)
                direct = on.get("execution") == "direct"
                if "evaluation" in on:
                    if not direct:
                        assert (await ask("applied", candidate=one["id"]))["ok"]
                    lab.values[3] = {"gain": 50.0}    # somebody did it at the node
                    if on["evaluation"] == "manual":
                        while (await ask("outcomes"))["outcomes"][0]["state"] != "waiting":
                            await asyncio.sleep(0.05)
                        assert (await ask("evaluate", candidate=one["id"], outcome="success"))["ok"]
                    while (row := (await ask("outcomes"))["outcomes"][0])["state"] != "judged":
                        await asyncio.sleep(0.05)
                    found["outcome"] = [row["outcome"], row["check"], row["by"]]
                    await until(lambda: any(s.get("results") for s in cycles()[-1]["stages"]))
                    if "learning" in on:
                        found["lessons"] = len([n for n in (await ask("notes"))["notes"] if n["kind"] == "lesson"])
            else:
                await until(lambda: len(cycles()) >= 2)
            found["stages"] = [[s["stage"], s["mode"]] for s in cycles()[-1]["stages"]]
            found["execution"] = sorted({c["execution"] for c in cycles()})
        await asyncio.wait_for(parts.run(ready), 40)
        used = {name.removeprefix("agentic_orchestrator.") for name in sys.modules if name.startswith("agentic_orchestrator.")}
        left = [t.get_name() for t in asyncio.all_tasks() if t is not asyncio.current_task() and "_serve" not in str(t.get_coro())]
        print(json.dumps(found | {
            "parts": list(parts.names), "modules": sorted(used), "connects": sorted(names.get(port, str(port)) for port in connects),
            "writes": sorted({str(Path(w).relative_to(folder)) if Path(w).is_relative_to(folder) else w for w in writes}), "started": started,
            "tools": sorted({name for name, _ in lab.used}), "acted": sum(name.endswith("_tune_once") for name, _ in lab.used), "posts": sorted({p for _, p, _ in lab.calls}),
            "asked": {name: sorted(kinds) for name, kinds in asked.items()}, "tasks": left}))


asyncio.run(go())
