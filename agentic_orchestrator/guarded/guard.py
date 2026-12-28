"""Runs one approved action through one operation of a normal control app, at most once.

This is its own process with its own configuration and ledger. It shares no code with the
planner. An operator approves the exact request. The guard then asks the Orchestrator
whether it still stands and the independent reviewer whether it objects. It writes that the
action is submitted before it calls the app, and never calls twice. It builds no commands.
A reading that arrives later decides the outcome. An acknowledgement does not.
"""

from contextlib import suppress
import fcntl
import hashlib
import hmac
import http.client
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import stat
import sys
import threading
import time
from urllib.parse import urlsplit

REQUEST = "action-request/1"
ADDRESS = "\0agentic_guard.%d"
MAX_LINE = 65536
MAX_REPLY = 1 << 20
MAX_ACTIONS = 1024
MAX_ITEMS = 32
MAX_WINDOW = 600
MAX_PAGES = 32
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[\x21-\x7e]{32,256}")
_APP = re.compile(r"[A-Za-z0-9_]{1,64}")

_REQUEST = {"schema", "id", "goal", "revision", "decision", "evidence", "environment_type",
            "environment_id", "resource", "action", "parameters", "expect", "created_at",
            "expires_at"}
_ENTRY = {"target", "request", "by", "approved_at", "expires_at", "state", "reason", "submitted_at",
          "delivery", "command", "receipt", "readings", "outcome"}


class Refused(Exception):
    """Nothing was sent. The text is the reason."""


def _require(condition):
    if not condition:
        raise ValueError("invalid document")


def _name(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _unique(pairs):
    found = dict(pairs)
    _require(len(found) == len(pairs))
    return found


def load(raw):
    try:
        return json.loads(raw, object_pairs_hook=_unique)
    except RecursionError:
        raise ValueError("invalid document") from None


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(_encode(value)).hexdigest()


# Configuration

class Action:
    """One operation of one app, with every value it may be called with."""

    def __init__(self, item):
        _require(item.keys() == {"name", "app", "operation", "node", "resource", "parameters",
                                 "readings"})
        self.name, self.node, self.resource = item["name"], item["node"], item["resource"]
        _require(_name(self.name) and _name(self.resource) and type(self.node) is int
                 and all(type(item[k]) is str and _APP.fullmatch(item[k])
                         for k in ("app", "operation")))
        self.app, self.operation = item["app"], item["operation"]
        self._parameters, self._readings = item["parameters"], item["readings"]
        _require(type(self._parameters) is dict and len(self._parameters) <= MAX_ITEMS
                 and not self._parameters.keys() & {"action", "expires_at", "node_id"})
        for key, allowed in self._parameters.items():
            _require(_name(key) and type(allowed) is dict)
            if allowed.keys() == {"choices"}:
                _require(type(allowed["choices"]) is list and allowed["choices"]
                         and all(type(c) is str for c in allowed["choices"]))
            else:
                _require(allowed.keys() == {"low", "high"} and all(map(_number, allowed.values()))
                         and allowed["low"] <= allowed["high"])
        # Without a reading nobody could say what an action did.
        _require(type(self._readings) is dict and 0 < len(self._readings) <= MAX_ITEMS)
        for metric, where in self._readings.items():
            _require(_name(metric) and type(where) is dict and where.keys() == {"field", "unit"}
                     and all(type(v) is str and v for v in where.values()))

    @property
    def tool(self):
        return f"{self.app}_{self.operation}"

    def description(self):
        return {"name": self.name, "app": self.app, "operation": self.operation,
                "node": self.node, "resource": self.resource,
                "parameters": self._parameters, "readings": self._readings}

    def check(self, parameters, expect):
        """Raise unless these values and expectations are allowed."""
        if type(parameters) is not dict or parameters.keys() != self._parameters.keys():
            raise Refused("parameters")
        for key, allowed in self._parameters.items():
            value = parameters[key]
            if not (type(value) is str and value in allowed["choices"] if "choices" in allowed
                    else _number(value) and allowed["low"] <= value <= allowed["high"]):
                raise Refused("parameters")
        if type(expect) is not list or not 0 < len(expect) <= MAX_ITEMS:
            raise Refused("expectation")
        for item in expect:
            if not (type(item) is dict and item.keys() == {"metric", "unit", "low", "high"}
                    and type(item["metric"]) is str and item["metric"] in self._readings
                    and item["unit"] == self._readings[item["metric"]]["unit"]
                    and _number(item["low"]) and _number(item["high"])
                    and item["low"] <= item["high"]):
                raise Refused("expectation")
        if len({item["metric"] for item in expect}) != len(expect):
            raise Refused("expectation")

    def field(self, metric):
        return self._readings[metric]["field"]


class Config:
    def __init__(self, doc):
        _require(type(doc) is dict and doc.keys() == {
            "version", "environment", "controller", "orchestrator", "assurance", "window",
            "approvers", "actions"} and type(doc["version"]) is int and doc["version"] == 1)
        environment = doc["environment"]
        _require(type(environment) is dict and environment.keys() == {"type", "id"}
                 and all(map(_name, environment.values())) and environment["type"] != "twin")
        self.environment = environment["type"], environment["id"]
        url = urlsplit(doc["controller"])
        _require(url.scheme == "http" and url.hostname and not url.username and not url.query
                 and not url.fragment and url.path in ("", "/"))
        self.host, self.port = url.hostname, url.port or 80
        for key in ("orchestrator", "assurance"):
            _require(type(doc[key]) is str and os.path.isabs(doc[key])
                     and len(os.fsencode(doc[key])) <= 100)
        self.orchestrator, self.assurance = doc["orchestrator"], doc["assurance"]
        _require(_number(doc["window"]) and 0 < doc["window"] <= MAX_WINDOW)
        self.window = doc["window"]
        for key in ("approvers", "actions"):
            _require(type(doc[key]) is list and 0 < len(doc[key]) <= MAX_ITEMS
                     and all(type(item) is dict for item in doc[key]))
        self.actions = {action.name: action for action in map(Action, doc["actions"])}
        _require(len(self.actions) == len(doc["actions"]))
        self.approvers = {}
        for item in doc["approvers"]:
            _require(item.keys() == {"name", "token_sha256", "actions"} and _name(item["name"])
                     and type(item["token_sha256"]) is str
                     and _DIGEST.fullmatch(item["token_sha256"])
                     and type(item["actions"]) is list
                     and all(type(a) is str and a in self.actions for a in item["actions"])
                     and item["token_sha256"] not in self.approvers)
            self.approvers[item["token_sha256"]] = item["name"], frozenset(item["actions"])
        _require(len({name for name, _ in self.approvers.values()}) == len(self.approvers))

    def target(self, name, approver):
        """Detach the complete execution mapping from the mutable configuration."""
        action = self.actions.get(name)
        if action is None:
            raise Refused("unknown-action")
        return load(_encode({
            "schema": "guard-target/1", "approver": approver,
            "environment": {"type": self.environment[0], "id": self.environment[1]},
            "controller": {"host": self.host, "port": self.port},
            "orchestrator": self.orchestrator, "assurance": self.assurance,
            "window": self.window, "action": action.description()}))


def read_config(path):
    with open(path, "rb") as stream:
        _require(not stat.S_IMODE(os.fstat(stream.fileno()).st_mode) & 0o022)
        raw = stream.read(MAX_LINE + 1)
    _require(len(raw) <= MAX_LINE)
    return Config(load(raw))


# Ledger

class Ledger:
    """One file in one directory, held by one guard. A missing or damaged one is refused."""

    def __init__(self, directory):
        self._directory = Path(directory)
        self._path = self._directory / "ledger.json"
        self._lock = os.open(self._directory, os.O_DIRECTORY)
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            doc = load(self._path.read_bytes())
            _require(type(doc) is dict and doc.keys() == {"version", "ledger", "sha256"}
                     and type(doc["version"]) is int and doc["version"] == 1
                     and doc["sha256"] == digest(doc["ledger"]))
            self._check(doc["ledger"])
        except BaseException:
            os.close(self._lock)
            raise
        self.stopped = doc["ledger"]["stopped"]
        self.last = doc["ledger"]["last"]
        self.actions = doc["ledger"]["actions"]

    @staticmethod
    def _check(found):
        _require(type(found) is dict and found.keys() == {"stopped", "last", "actions"}
                 and type(found["stopped"]) is bool and _number(found["last"])
                 and type(found["actions"]) is dict)
        for key, entry in found["actions"].items():
            # Keep replay history, but never infer a target for a legacy approval.
            if type(entry) is dict and entry.keys() == _ENTRY - {"target"}:
                entry["target"] = None
                if entry["state"] == "approved":
                    entry |= {"state": "cancelled", "reason": "unbound"}
            _require(type(entry) is dict and entry.keys() == _ENTRY
                     and entry["request"]["id"] == key
                     and entry["state"] in ("approved", "submitted", "cancelled", "expired"))

    def save(self):
        self.write(self._directory, {"stopped": self.stopped, "last": self.last,
                                     "actions": self.actions})

    @staticmethod
    def write(directory, found):
        pending = Path(directory, ".pending")
        pending.unlink(missing_ok=True)
        with pending.open("xb") as stream:
            stream.write(_encode({"version": 1, "ledger": found, "sha256": digest(found)}))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, Path(directory, "ledger.json"))
        folder = os.open(directory, os.O_DIRECTORY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)

    @classmethod
    def create(cls, directory):
        """Start an empty ledger. An existing one is never replaced."""
        _require(not os.listdir(directory))
        cls.write(directory, {"stopped": False, "last": 0, "actions": {}})

    def close(self):
        os.close(self._lock)


# The other parts

def ask(path, request, timeout=2):
    """Send one JSON line to a local socket and return the reply."""
    with socket.socket(socket.AF_UNIX) as link:
        link.settimeout(timeout)
        link.connect(path)
        link.sendall(json.dumps(request).encode() + b"\n")
        with link.makefile("rb") as stream:
            line = stream.readline(MAX_REPLY + 1)
    _require(line.endswith(b"\n") and len(line) <= MAX_REPLY)
    return load(line)


class Controller:
    """The existing REST interface. Only submit() can cause anything."""

    def __init__(self, host, port, timeout=5):
        self._address, self._timeout = (host, port), timeout

    def _call(self, method, path, body=None, timeout=None):
        link = http.client.HTTPConnection(*self._address, timeout=timeout or self._timeout)
        try:
            link.request(method, path, body, {"Content-Type": "application/json"} if body else {})
            reply = link.getresponse()
            raw = reply.read(MAX_REPLY + 1)
        finally:
            link.close()
        _require(reply.status == 200 and len(raw) <= MAX_REPLY)
        return load(raw)

    def observations(self, app, node, after=0):
        """Return everything kept since a position, with the position to go on from."""
        rows, instance = [], None
        for _ in range(MAX_PAGES):
            found = self._call(
                "GET", f"/observations?app={app}&node={node}&after={after}&limit=100")
            _require(type(found) is dict and type(found.get("observations")) is list
                     and type(found.get("next")) is int and _number(found.get("now"))
                     and type(found.get("instance")) is str
                     and instance in (None, found["instance"]))
            rows += found["observations"]
            instance, before, after = found["instance"], after, found["next"]
            if not found["observations"] or after == before:
                break
        return {"instance": instance, "now": found["now"], "next": after, "rows": rows}

    def operation(self, app, tool, parameters):
        """Say whether this tool is an operation that checks an action itself.

        A command of the app has a tool too. That one would skip the checks in the app, and it
        replaces an operation with the same name.
        """
        for item in self._call("GET", f"/mcp/tools/{app}")["tools"]:
            if item["name"] == tool:
                schema = item["inputSchema"]
                needed = {"action", "expires_at", "node_id", *parameters}
                return needed == schema["properties"].keys() and needed == set(schema["required"])
        return False

    def receipt(self, app, command):
        return self._call("GET", f"/apps/{app}/commands/{command}")

    def submit(self, tool, arguments):
        """Call the operation. One request on one connection, never repeated."""
        return self._call("POST", "/mcp/tools/call",
                          json.dumps({"name": tool, "arguments": arguments}), timeout=60)


# The guard

class Guard:
    def __init__(self, config, ledger, controller=None, *, clock=time.time, log=print, poll=0.5,
                 asking=ask):
        self._config, self._ledger, self._clock, self._log = config, ledger, clock, log
        self._controller = controller or Controller(config.host, config.port)
        self._poll, self._ask = poll, asking
        self._lock = threading.RLock()  # for the ledger, and never held while others are asked
        self._running = threading.Lock()  # for the one action that is being checked
        self._closing = threading.Event()
        self._stops = 0
        for entry in ledger.actions.values():
            if entry["state"] == "submitted" and entry["outcome"] is None:
                entry |= {"outcome": "unknown", "reason": "interrupted"}
        ledger.save()

    def close(self):
        self._closing.set()

    def tick(self):
        """Note the time, so that approvals also end while nobody asks for anything."""
        with self._lock, suppress(Refused, OSError):
            now, ended = self._now(), False
            for entry in self._ledger.actions.values():
                if entry["state"] == "approved" and now >= entry["expires_at"]:
                    entry["state"], ended = "expired", True
            if ended:
                self._ledger.save()

    # Requests from operators

    def handle(self, raw):
        """Answer one line. Returns the reply and whether the token was accepted."""
        about = dict.fromkeys(("by", "action", "id"))
        try:
            doc = load(raw)
            _require(type(doc) is dict)
            name, allowed = self._approver(doc.get("token"))
            about["by"] = name
            _require(doc.keys() == {"version", "token", "request"} and doc["version"] == 1
                     and type(doc["request"]) is dict)
            reply = dict(self._act(name, allowed, doc["request"], about), ok=True)
            result = "ok"
        except Refused as exc:
            result = str(exc)
        except OSError:
            result = "unavailable"
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            result = "invalid"
        if result != "ok":
            reply = {"ok": False, "error": result}
        self._log(json.dumps(dict(about, audit="action-guard", at=self._clock(), result=result),
                             sort_keys=True))
        return reply, about["by"] is not None

    def _approver(self, token):
        found = None
        given = hashlib.sha256(token.encode()).hexdigest() if (
            type(token) is str and _TOKEN.fullmatch(token)) else ""
        for known, approver in self._config.approvers.items():  # compare with every entry
            if hmac.compare_digest(known, given):
                found = approver
        if found is None:
            raise Refused("unauthorized")
        return found

    def _act(self, name, allowed, request, about):
        action = request.get("action")
        if action in ("stop", "resume", "list"):
            _require(request.keys() == {"action"})
            about["action"] = action
            return getattr(self, f"_{action}")()
        if action == "resolve":
            _require(request.keys() == {"action", "name"} and _name(request["name"]))
            about["action"] = action
            if request["name"] not in allowed:
                raise Refused("forbidden")
            return {"target": self._config.target(request["name"], name)}
        _require(action in ("approve", "run", "cancel", "show"))
        about["action"] = action
        if action == "approve":
            _require(request.keys() == {"action", "request", "expires_at", "target"})
            return self._approve(name, allowed, request["request"], request["expires_at"],
                                 request["target"], about)
        _require(request.keys() == {"action", "id"} and type(request["id"]) is str
                 and _DIGEST.fullmatch(request["id"]))
        about["id"] = key = request["id"]
        with self._lock:
            entry = self._ledger.actions.get(key)
            if entry is None:
                raise Refused("not-found")
            if action != "show" and entry["request"]["action"] not in allowed:
                raise Refused("forbidden")
            if action == "cancel":
                if entry["state"] not in ("approved", "cancelled"):
                    raise Refused(entry["state"])
                entry["state"] = "cancelled"  # also if this cannot be written, until a restart
                self._ledger.save()
        if action == "run":
            self._run(entry)
        with self._lock:
            return self._show(entry)

    @staticmethod
    def _show(entry):
        return load(_encode(entry))

    def _list(self):
        with self._lock:
            return {"stopped": self._ledger.stopped, "actions": [
                {"id": key, "action": e["request"]["action"], "state": e["state"],
                 "outcome": e["outcome"]} for key, e in self._ledger.actions.items()]}

    def _stop(self):
        """Send nothing more, also after a restart. What was sent cannot be called back."""
        with self._lock:
            self._stops += 1
            self._ledger.stopped = True
            for entry in self._ledger.actions.values():
                if entry["state"] == "approved":
                    entry |= {"state": "cancelled", "reason": "stopped"}
            self._ledger.save()
            return {"stopped": True}

    def _resume(self):
        with self._lock:
            before, self._ledger.stopped = self._ledger.stopped, False
            try:
                self._ledger.save()
            except OSError:
                self._ledger.stopped = before
                raise
            return {"stopped": False}

    # Approval

    def _approve(self, name, allowed, request, expires_at, target, about):
        _require(type(request) is dict and request.keys() == _REQUEST
                 and request["schema"] == REQUEST and type(request["id"]) is str
                 and all(_name(request[k]) for k in (
                     "goal", "environment_type", "environment_id", "resource", "action"))
                 and type(request["revision"]) is int
                 and type(request["decision"]) is str and _DIGEST.fullmatch(request["decision"])
                 and type(request["evidence"]) is list and len(request["evidence"]) <= 64
                 and all(type(pair) is list and len(pair) == 2
                         and all(type(v) is str and len(v) <= 256 for v in pair)
                         for pair in request["evidence"])
                 and all(_number(request[k]) for k in ("created_at", "expires_at"))
                 and _number(expires_at))
        about["id"] = request["id"] if _DIGEST.fullmatch(request["id"]) else None
        if request["id"] != digest({k: v for k, v in request.items() if k != "id"}):
            raise Refused("altered")
        if (request["environment_type"], request["environment_id"]) != self._config.environment:
            raise Refused("environment")
        action = self._config.actions.get(request["action"])
        if action is None:
            raise Refused("unknown-action")
        if action.name not in allowed:
            raise Refused("forbidden")
        if request["resource"] != action.resource:
            raise Refused("resource")
        action.check(request["parameters"], request["expect"])
        resolved = self._config.target(action.name, name)
        if _encode(target) != _encode(resolved):
            raise Refused("target-changed")
        with self._lock:
            now = self._now()
            if not request["created_at"] <= now < min(expires_at, request["expires_at"]):
                raise Refused("expired")
            if self._ledger.stopped:
                raise Refused("stopped")
            if request["id"] in self._ledger.actions:
                raise Refused("repeated")
            self._room(now)
            entry = dict.fromkeys(_ENTRY) | {
                "request": request, "target": resolved, "by": name, "approved_at": now, "state": "approved",
                "expires_at": min(expires_at, request["expires_at"]), "readings": []}
            self._ledger.actions[request["id"]] = entry
            try:
                self._ledger.save()
            except OSError:
                del self._ledger.actions[request["id"]]
                raise
            return self._show(entry)

    def _room(self, now):
        """Forget the oldest request that could not be approved again anyway."""
        known = self._ledger.actions
        if len(known) >= MAX_ACTIONS:
            old = next((k for k, e in known.items() if e["request"]["expires_at"] <= now
                        and (e["state"] != "submitted" or e["outcome"])), None)
            if old is None:
                raise Refused("full")
            del known[old]

    def _now(self):
        """The time, which must not run backwards. Otherwise an expired approval could return."""
        now = self._clock()
        if not _number(now) or now < self._ledger.last:
            raise Refused("clock")
        self._ledger.last = now
        return now

    # Execution

    def _ready(self, entry):
        if self._ledger.stopped or self._closing.is_set():
            raise Refused("stopped")
        if entry["state"] != "approved":
            raise Refused(entry["state"])
        now = self._now()
        if now >= entry["expires_at"]:
            entry["state"] = "expired"  # for good, also if the clock is set back later
            self._ledger.save()
            raise Refused("expired")
        return now

    def _run(self, entry):
        if not self._running.acquire(blocking=False):
            raise Refused("busy")
        try:
            self._check_and_send(entry)
        finally:
            self._running.release()

    def _bound(self, entry):
        current = self._config.target(entry["request"]["action"], entry["by"])
        return _encode(current) == _encode(entry["target"])

    def _check_and_send(self, entry):
        request = entry["request"]
        with self._lock:
            self._ready(entry)
            # The configuration may have changed since the approval.
            if not any(name == entry["by"] and request["action"] in actions
                       for name, actions in self._config.approvers.values()):
                raise Refused("approver")
            if (request["environment_type"], request["environment_id"]) != self._config.environment:
                raise Refused("environment")
            action = self._config.actions.get(request["action"])
            if action is None or action.resource != request["resource"]:
                raise Refused("unknown-action")
            action.check(request["parameters"], request["expect"])
            if not self._bound(entry):
                raise Refused("target-changed")
            # Dispatch and read back from the approved snapshot, never a live alias.
            action = Action(entry["target"]["action"])
            if any(e["state"] == "submitted" and e["outcome"] is None
                   for e in self._ledger.actions.values()):
                raise Refused("busy")
        # Stop and cancel work while the others are asked.
        try:
            if not self._controller.operation(action.app, action.tool, request["parameters"]):
                raise Refused("not-an-operation")
            before = self._controller.observations(action.app, action.node)
            state, _ = self._judge(action, request, before["rows"])
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            raise Refused("no-reading") from None
        if None in state.values():
            raise Refused("no-reading")
        if all(state.values()):
            raise Refused("already-met")  # then no reading could show an effect
        until = self._stands(request)  # last, because a goal can be withdrawn at any time
        with self._lock:
            now = self._ready(entry)
            if not self._bound(entry):
                raise Refused("target-changed")
            if now >= until:
                raise Refused("old-evidence")
            stops = self._stops
            # From here on the action counts as sent, whatever happens.
            entry |= {"state": "submitted", "submitted_at": now}
            try:
                self._ledger.save()
            except OSError:  # not sent, and it will not be
                entry |= {"state": "cancelled", "reason": "ledger"}
                raise
        threading.Thread(target=self._finish, args=(entry, action, before, stops),
                         daemon=True).start()

    def _stands(self, request):
        """Have the Orchestrator state the facts again, and the reviewer judge them."""
        try:
            found = self._ask(self._config.orchestrator,
                              {"schema": "action-confirm/1", "id": request["id"]})
        except (OSError, ValueError):
            raise Refused("unconfirmed") from None
        if not (type(found) is dict and found.keys() == {"schema", "request", "candidate", "facts"}
                and found["schema"] == "action-facts/1" and found["request"] == request
                and type(found["candidate"]) is dict):
            raise Refused("unconfirmed")
        candidate = found["candidate"]
        if (any(candidate.get(k) != request[k] for k in (
                "goal", "revision", "environment_type", "environment_id", "resource"))
                or not _number(candidate.get("valid_until"))):
            raise Refused("unconfirmed")
        try:
            verdict = self._ask(self._config.assurance, {
                "schema": "assurance-request/1", "candidate": candidate, "facts": found["facts"]})
        except (OSError, ValueError):
            raise Refused("no-verdict") from None
        if not (type(verdict) is dict and verdict.get("schema") == "assurance-verdict/1"
                and verdict.get("candidate") == candidate.get("id")
                and verdict.get("candidate") is not None):
            raise Refused("no-verdict")
        if verdict.get("verdict") != "admit":
            raise Refused("abstain" if verdict.get("verdict") == "abstain" else "deny")
        return candidate["valid_until"]

    def _finish(self, entry, action, before, stops):
        try:
            self._send(entry, action, stops)
            if entry["delivery"] == "refused":
                self._update(entry, outcome="not-sent")
            else:
                self._observe(entry, action, before)
        except Exception as exc:  # noqa: BLE001 - whatever happened, the outcome is not known
            self._update(entry, reason=type(exc).__name__)
        self._update(entry, outcome=entry["outcome"] or "unknown")
        self._log(json.dumps({"audit": "action-guard", "at": self._clock(), "action": "outcome",
                              "id": entry["request"]["id"], "delivery": entry["delivery"],
                              "result": entry["outcome"]}, sort_keys=True))

    def _update(self, entry, **changes):
        with self._lock:
            if all(entry[k] == v for k, v in changes.items()):
                return
            entry |= changes
            with suppress(OSError):  # the entry on disk stays "submitted", so it is not sent again
                self._ledger.save()

    def _send(self, entry, action, stops):
        request = entry["request"]
        arguments = {**request["parameters"], "node_id": action.node, "action": request["id"],
                     "expires_at": entry["expires_at"]}
        delivery, command, reason = "unknown", None, None
        with self._lock:
            if not self._bound(entry):
                self._update(entry, delivery="refused", reason="target-changed")
                return
            stopped = self._stops != stops  # also if it was lifted since
        if stopped:
            self._update(entry, delivery="refused", reason="stopped")
            return
        try:
            found = self._controller.submit(action.tool, arguments)["result"]["result"]
            if found["status"] == "refused":
                delivery, reason = "refused", str(found["reason"])[:128]
            elif found["status"] == "queued" and _name(found["command"]):
                delivery, command = "queued", found["command"]
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            pass  # it may still have been carried out
        self._update(entry, delivery=delivery, command=command, reason=reason)

    def _observe(self, entry, action, before):
        """Follow the receipt and the readings until the outcome is clear or time is up.

        Only a full window that ends with recent readings can show that the effect is missing.
        """
        request, end = entry["request"], time.monotonic() + self._config.window
        after, rows, state, arrived, complete = before["next"], [], {}, {}, False
        while not self._closing.is_set():
            with suppress(OSError, ValueError, http.client.HTTPException):
                if entry["command"]:
                    receipt = self._controller.receipt(action.app, entry["command"])
                    if type(receipt) is dict and receipt.get("receipt_id") == entry["command"]:
                        self._update(entry, receipt={k: receipt.get(k) for k in (
                            "status", "reason", "updated_at")})
            with suppress(OSError, ValueError, http.client.HTTPException):
                found = self._controller.observations(action.app, action.node, after)
                if found["instance"] != before["instance"]:
                    break  # the controller restarted, so its numbering began again
                after = found["next"]
                # When the controller got them, which can be long before this reply.
                arrived |= {r["seq"]: time.monotonic() - (found["now"] - r["received_at"])
                            for r in found["rows"]}
                state, rows = self._judge(action, request, rows + [
                    r for r in found["rows"]
                    if _number(r["sent_at"]) and r["sent_at"] > entry["submitted_at"]])
                self._update(entry, readings=self._readings(action, request, state, rows))
            pending = entry["receipt"] is None or entry["receipt"]["status"] == "pending"
            if state and all(state.values()) and not (entry["command"] and pending):
                break
            if time.monotonic() >= end:
                complete = True
                break
            self._closing.wait(self._poll)
        recent = all(time.monotonic() - arrived[row["seq"]] <= self._config.window / 2
                     for row in rows)
        if state and all(state.values()):
            outcome = "satisfied"
        elif not complete or not recent or not rows or entry["delivery"] == "unknown":
            outcome = "unknown"  # an effect may still come, or was not seen
        else:
            outcome = "partial" if None in state.values() or any(state.values()) else "failed"
        self._update(entry, outcome=outcome)

    @staticmethod
    def _judge(action, request, rows):
        """Say for each expected metric whether its latest reading is in range, or None.

        Also returns the rows that these readings came from.
        """
        state, used = {}, []
        for item in request["expect"]:
            field = action.field(item["metric"])
            found = [row for row in rows if row["node"] == action.node and field in row["values"]
                     and not row["stale"] and _number(row["sent_at"])]
            latest = max(found, key=lambda row: row["seq"], default=None)
            value = latest["values"][field] if latest else None
            state[item["metric"]] = (item["low"] <= value <= item["high"]
                                     if _number(value) else None)
            if latest:
                used.append(latest)
        return state, used

    @staticmethod
    def _readings(action, request, state, rows):
        found = []
        for item in request["expect"]:
            field = action.field(item["metric"])
            row = max((r for r in rows if field in r["values"]), key=lambda r: r["seq"],
                      default=None)
            if row:
                found.append({"metric": item["metric"], "unit": item["unit"],
                              "value": row["values"][field], "sent_at": row["sent_at"],
                              "message": row["message_id"], "met": state[item["metric"]]})
        return found


# Process

def serve(guard, address):
    slots = threading.Semaphore(8)

    def answer(link):
        with link, slots:
            link.settimeout(5)
            with suppress(OSError):
                with link.makefile("rb") as stream:
                    line = stream.readline(MAX_LINE + 1)
                if line.endswith(b"\n"):
                    reply, known = guard.handle(line)
                    if not known:  # so guessing stays slow
                        time.sleep(1)
                    link.sendall(json.dumps(reply).encode() + b"\n")

    with socket.socket(socket.AF_UNIX) as server:
        server.bind(address)
        server.listen(8)
        server.settimeout(5)
        print("Action guard ready", flush=True)
        while True:
            guard.tick()
            try:
                link, _ = server.accept()
            except TimeoutError:
                continue
            threading.Thread(target=answer, args=(link,), daemon=True).start()


def main(args):
    if len(args) == 2 and args[0] == "init":
        try:
            Ledger.create(args[1])
        except (OSError, ValueError):
            return "expected an empty directory"
        print("Empty ledger created")
        return 0
    if len(args) != 2:
        return "expected a configuration file and a ledger directory, or init and a directory"
    try:
        config = read_config(args[0])
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "invalid guard configuration"
    try:
        ledger = Ledger(args[1])
        guard = Guard(config, ledger, log=lambda line: print(line, flush=True))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "invalid, missing or busy ledger"
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        serve(guard, ADDRESS % os.getpid())
    finally:
        guard.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
