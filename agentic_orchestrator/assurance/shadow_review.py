"""Independent shadow review of decision candidates. A verdict never authorizes anything.

This runs as its own process with its own rules and clock. It shares no code with the
planner and has no route to a controller, a node or the goals. It answers one JSON line
per connection on a Unix socket. Without a rules file it does not start.
"""

from dataclasses import asdict, dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import sys
import time

REQUEST = "assurance-request/1"
VERDICT = "assurance-verdict/1"
CANDIDATE = "decision-candidate/1"
MAX_REQUEST = 1 << 20
MAX_RULES = 65536
MAX_ITEMS = 128
MAX_SEEN = 4096
DECISIONS = "review", "observe", "draft"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")

_CANDIDATE = {"schema", "id", "goal", "revision", "goal_sha256", "environment_type",
              "environment_id", "resource", "policy", "decision", "draft_sha256", "evidence",
              "created_at", "valid_until"}
_GOAL = {"goal", "revision", "source", "state", "preferred", "environment", "resource",
         "objective", "constraints", "priority", "freshness_seconds", "policy", "created_at",
         "expires_at"}
_READING = {"observation_id", "environment_type", "environment_id", "resource", "metric", "unit",
            "value", "measured_at", "valid_until"}
_RULE = {"policy", "revision", "environment_type", "environment_id", "resources", "decisions",
         "limits", "expires_at"}
_LIMIT = {"metric", "unit", "low", "high", "max_age"}


def _require(condition):
    if not condition:
        raise ValueError("invalid document")


def _name(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _digest(value):
    return type(value) is str and _DIGEST.fullmatch(value) is not None


def _unique(pairs):
    found = dict(pairs)
    _require(len(found) == len(pairs))
    return found


def load(raw):
    try:
        return json.loads(raw, object_pairs_hook=_unique)
    except RecursionError:
        raise ValueError("invalid document") from None


def digest(value):
    """Name a document by its content."""
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Verdict:
    """admit means only that these rules found no objection. No caller can set authorized."""

    verdict: str
    reason: str
    candidate: str | None = None
    policy: str | None = None
    rule: str | None = None      # the revision of the rule that was used
    rules: str | None = None     # digest of the whole rules file
    schema: str = VERDICT
    authorized: bool = field(default=False, init=False)


class _End(Exception):
    """The verdict and its reason."""


def _deny(reason):
    raise _End("deny", reason)


def _abstain(reason):
    raise _End("abstain", reason)


def _rules(document):
    """Check the rules and return them by policy and environment."""
    _require(type(document) is dict and document.keys() == {"version", "rules"}
             and type(document["version"]) is int and document["version"] == 1)
    items = document["rules"]
    _require(type(items) is list and 0 < len(items) <= MAX_ITEMS)
    found = {}
    for rule in items:
        _require(type(rule) is dict and rule.keys() == _RULE)
        _require(all(_name(rule[k]) for k in ("policy", "revision", "environment_type",
                                              "environment_id")))
        for key in ("resources", "decisions", "limits"):
            _require(type(rule[key]) is list and 0 < len(rule[key]) <= MAX_ITEMS)
        _require(all(map(_name, rule["resources"])) and _number(rule["expires_at"]))
        _require(all(type(d) is str and d in DECISIONS for d in rule["decisions"]))
        for limit in rule["limits"]:
            _require(type(limit) is dict and limit.keys() == _LIMIT
                     and _name(limit["metric"]) and _name(limit["unit"])
                     and all(_number(limit[k]) for k in ("low", "high", "max_age"))
                     and limit["low"] <= limit["high"] and limit["max_age"] > 0)
        _require(len({limit["metric"] for limit in rule["limits"]}) == len(rule["limits"]))
        key = rule["policy"], rule["environment_type"], rule["environment_id"]
        _require(key not in found)
        found[key] = rule
    return found


class Reviewer:
    """Judges each candidate once against facts and its own rules."""

    def __init__(self, document, clock=time.time, *, capacity=MAX_SEEN):
        self._rules = _rules(document)
        self._version = digest(document)
        self._clock, self._capacity = clock, capacity
        self._seen = {}  # candidate: valid until
        self._last = 0

    def review(self, request) -> Verdict:
        """Return a verdict for a decoded request. Anything unexpected is not admitted."""
        about = {"rules": self._version}
        try:
            candidate, facts = self._shape(request)
            about |= {"candidate": candidate["id"], "policy": candidate["policy"]}
            now = self._time()
            self._once(candidate, now)
            self._goal(candidate, facts["goal"], now)
            rule = self._rule(candidate, now)
            about["rule"] = rule["revision"]
            readings = self._evidence(candidate, facts["readings"], now)
            self._limits(rule, facts["goal"], readings, now)
        except _End as end:
            return Verdict(*end.args, **about)
        return Verdict("admit", "shadow-only", **about)

    @staticmethod
    def _shape(request):
        if not (type(request) is dict and request.keys() == {"schema", "candidate", "facts"}
                and request["schema"] == REQUEST):
            _deny("schema")
        c, facts = request["candidate"], request["facts"]
        if not (type(c) is dict and c.keys() == _CANDIDATE and c["schema"] == CANDIDATE
                and all(_name(c[k]) for k in ("goal", "environment_type", "environment_id",
                                              "resource", "policy", "decision"))
                and _digest(c["id"]) and _digest(c["goal_sha256"])
                and (c["draft_sha256"] is None or _digest(c["draft_sha256"]))
                and type(c["revision"]) is int
                and _number(c["created_at"]) and _number(c["valid_until"])
                and type(c["evidence"]) is list and 0 < len(c["evidence"]) <= MAX_ITEMS
                and all(type(e) is list and len(e) == 2 and _name(e[0]) and _digest(e[1])
                        for e in c["evidence"])
                and len({ref for ref, _ in c["evidence"]}) == len(c["evidence"])):
            _deny("schema")
        if not (type(facts) is dict and facts.keys() == {"goal", "readings"}
                and (facts["goal"] is None or type(facts["goal"]) is dict)
                and type(facts["readings"]) is list
                and all(type(r) is dict and r.keys() >= _READING for r in facts["readings"])):
            _deny("schema")
        return c, facts

    def _time(self):
        now = self._clock()
        if not _number(now) or now < self._last:
            _abstain("clock")
        self._last = now
        return now

    def _once(self, c, now):
        """Accept a candidate only unaltered, in time and for the first time."""
        if c["id"] != digest({k: v for k, v in c.items() if k != "id"}):
            _deny("altered")
        if not c["created_at"] <= now < c["valid_until"]:
            _deny("expired")
        if c["id"] in self._seen:
            _deny("replay")
        if len(self._seen) >= self._capacity:
            self._seen = {k: end for k, end in self._seen.items() if now < end}
            if len(self._seen) >= self._capacity:
                _abstain("full")
        self._seen[c["id"]] = c["valid_until"]

    @staticmethod
    def _goal(c, goal, now):
        if goal is None:
            _abstain("goal-unavailable")
        if goal.keys() != _GOAL or not (_number(goal["created_at"])
                                        and _number(goal["expires_at"])
                                        and _number(goal["freshness_seconds"])):
            _deny("schema")
        if (goal["goal"], goal["environment"], goal["resource"]) != (
                c["goal"], c["environment_id"], c["resource"]):
            _deny("scope")
        if goal["policy"] != c["policy"]:
            _deny("policy")
        if goal["state"] != "active" or goal["preferred"] is not True:
            _deny("goal-inactive")
        if goal["source"] != "operator":
            _deny("authority")
        if not goal["created_at"] <= now < goal["expires_at"]:
            _deny("goal-expired")
        if goal["revision"] != c["revision"] or digest(goal) != c["goal_sha256"]:
            _deny("goal-changed")
        if c["valid_until"] > goal["expires_at"]:
            _deny("lifetime")

    def _rule(self, c, now):
        rule = self._rules.get((c["policy"], c["environment_type"], c["environment_id"]))
        if rule is None:
            _deny("scope" if any(c["policy"] == key[0] for key in self._rules)
                  else "unknown-policy")
        if now >= rule["expires_at"]:
            _deny("expired-policy")
        if c["resource"] not in rule["resources"]:
            _deny("scope")
        if c["decision"] not in rule["decisions"]:
            _deny("decision")
        if (c["decision"] == "draft") != (c["draft_sha256"] is not None):
            _deny("schema")
        return rule

    @staticmethod
    def _evidence(c, readings, now):
        """Return the cited readings if each one is current, unchanged and in scope."""
        known = {}
        for reading in readings:
            ref = reading["observation_id"]
            if not _name(ref) or ref in known:
                _deny("schema")
            known[ref] = reading
        if known.keys() - {ref for ref, _ in c["evidence"]}:
            _deny("schema")
        for ref, expected in c["evidence"]:
            reading = known.get(ref)
            if reading is None:
                _abstain("evidence")
            if digest(reading) != expected:
                _deny("lineage")
            if any(reading[k] != c[k] for k in ("environment_type", "environment_id",
                                                "resource")):
                _deny("scope")
            if not (_number(reading["measured_at"]) and _number(reading["valid_until"])):
                _deny("schema")
            if not reading["measured_at"] <= now < reading["valid_until"]:
                _abstain("evidence")
            if c["valid_until"] > reading["valid_until"]:
                _deny("lifetime")
        return list(known.values())

    @staticmethod
    def _limits(rule, goal, readings, now):
        for limit in rule["limits"]:
            found = [r for r in readings if r["metric"] == limit["metric"]]
            if not found:
                _abstain("insufficient")
            for reading in found:
                if reading["unit"] != limit["unit"] or not _number(reading["value"]):
                    _abstain("unsuitable")
                if now - reading["measured_at"] > min(limit["max_age"],
                                                      goal["freshness_seconds"]):
                    _abstain("old-evidence")
                if not limit["low"] <= reading["value"] <= limit["high"]:
                    _deny("outside-limits")


# Process

def answer(reviewer, line):
    """Return the reply to one line, or None if it is not a JSON document."""
    try:
        request = load(line)
    except ValueError:
        return None
    try:
        verdict = reviewer.review(request)
    except Exception:  # noqa: BLE001 - fail closed on anything not foreseen
        verdict = Verdict("abstain", "failed")
    return json.dumps(asdict(verdict)).encode() + b"\n"


def serve(reviewer, path):
    Path(path).unlink(missing_ok=True)  # left behind by a crash
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        os.chmod(path, 0o600)
        server.listen(4)
        print("Shadow assurance ready", flush=True)
        while True:
            link, _ = server.accept()
            with link:
                link.settimeout(2)
                try:
                    with link.makefile("rb") as stream:
                        line = stream.readline(MAX_REQUEST + 1)
                    reply = answer(reviewer, line) if line.endswith(b"\n") else None
                    if reply:
                        link.sendall(reply)
                except OSError:
                    pass


def main(args):
    offline = "--any-network" in args or {
        p.name for p in Path("/sys/class/net").iterdir()} == {"lo"}
    if len(args) < 2 or not offline:
        return "expected a rules file, a socket path and no network"
    try:
        with open(args[0], "rb") as stream:
            raw = stream.read(MAX_RULES + 1)
        _require(len(raw) <= MAX_RULES)
        reviewer = Reviewer(load(raw))
    except (OSError, ValueError):
        return "invalid rules file"
    serve(reviewer, args[1])


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    sys.exit(main(sys.argv[1:]))
