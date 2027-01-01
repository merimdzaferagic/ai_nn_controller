"""Every setting of the service, with its default. defaults.yaml shows the same as a file.

All optional stages are off. A stage says how its decision is made: "llm" asks a model from
`models`, "deterministic" uses fixed rules and "manual" waits for an operator.
"""

from dataclasses import dataclass, fields
from datetime import datetime, timezone
import json
from typing import ClassVar

from .fields import (count, Data, data, exactly, flag, Invalid, items, matching, name, node, number, one_of,
                     option, optional, part, path, table, text)

VERSION = 1
MODES = "llm", "deterministic", "manual"
ENVIRONMENTS = "physical", "simulated", "twin", "synthetic"
_HOST = r"https?://[A-Za-z0-9][A-Za-z0-9._-]{0,252}(:[0-9]{1,5})?"
_ADDRESS = matching(_HOST, "http(s)://host:port without user, path or query")
_ENDPOINT = matching(_HOST + r"(/[A-Za-z0-9._~-]+)+", "http(s)://host:port/path without user or query")
_VARIABLE = matching(r"[A-Za-z_][A-Za-z0-9_]{0,127}", "the name of an environment variable")
_DIGEST = matching(r"[0-9a-f]{64}", "a SHA-256 in lower case")
_MODEL = matching(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}", "the name of a model")
_TOOLS = "read", "inspection"
_NAME = name    # for classes that have a field with this name
_MOMENT = matching(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", 'a time such as "2030-01-31T12:00:00Z"')


def _sources(place, *values, needed):
    """Refuse more than one place for a secret, and none if it is needed."""
    given = sum(value is not None for value in values)
    if given > 1 or needed and not given:
        raise Invalid(place, "give exactly one place for the secret")


@dataclass(frozen=True, slots=True)
class Environment:
    """What the measured network is. Every reading carries this label."""

    type: str = option(one_of(*ENVIRONMENTS), "synthetic")
    name: str = option(name, "experiment")


_NAMES = items(name, unique="", most=32)    # inside Described, name is a field


@dataclass(frozen=True, slots=True)
class Described:
    """What one field of the nodes means. Without a known time it is described, but never evidence."""

    field: str = option(text(256))    # exactly as the controller names it
    unit: str = option(name)
    name: str | None = option(optional(name), None)    # in goals and answers. null uses the field
    type: str = option(one_of("number", "integer", "boolean", "state"), "number")
    minimum: float | None = option(optional(number(-1e15, 1e15)), None)
    maximum: float | None = option(optional(number(-1e15, 1e15)), None)
    states: tuple[str, ...] = option(_NAMES, ())
    max_age: float = option(number(0.1, 3600), 30)
    time: str = option(one_of("unknown", "sent", "node"), "unknown")    # sent: measured anew for every message
    time_field: str | None = option(optional(text(256)), None)    # node: the fields with its own time and sample
    identity_field: str | None = option(optional(text(256)), None)
    purpose: str | None = option(optional(text(512)), None)

    def __post_init__(self):
        name(self.label, "name")
        if self.label == "inventory.listed":
            raise Invalid("name", "this name is taken")
        if self.type == "state" and not self.states or self.states and self.type != "state":
            raise Invalid("states", "needed for the type state, and only for it")
        if None not in (self.minimum, self.maximum) and self.minimum > self.maximum:
            raise Invalid("maximum", "is below the minimum")
        if (self.minimum, self.maximum) != (None, None) and self.type not in ("number", "integer"):
            raise Invalid("minimum", "needs a number")
        for key in ("time_field", "identity_field"):
            if (getattr(self, key) is None) is (self.time == "node"):
                raise Invalid(key, "needed for time: node, and only for it")

    @property
    def label(self):
        return self.name or self.field


@dataclass(frozen=True, slots=True)
class Link:
    """A relation between two nodes that a person states. None is ever drawn from a name."""

    source: str = option(node)
    kind: str = option(name)
    target: str = option(node)
    directed: bool = option(flag, False)


@dataclass(frozen=True, slots=True)
class Controller:
    """One controller and the nodes that this experiment may read. Other nodes stay out of scope."""

    name: str = option(name)
    origin: str = option(_ADDRESS)
    nodes: tuple[str, ...] = option(items(node, unique="", most=64))
    enabled: bool = option(flag, True)
    metrics: tuple[Described, ...] = option(items(part(Described), unique="label", most=16), ())
    relations: tuple[Link, ...] = option(items(part(Link), unique="", most=128), ())

    def __post_init__(self):
        for at, one in enumerate(self.relations):
            if one.source == one.target or not {one.source, one.target} <= set(self.nodes):
                raise Invalid(f"relations[{at}]", "needs two different nodes of this controller")
        if len({m.field for m in self.metrics}) != len(self.metrics):
            raise Invalid("metrics", "repeated field")


@dataclass(frozen=True, slots=True)
class Operator:
    """A person who may use the local goal intake for the nodes above."""

    name: str = option(name)
    token_file: str | None = option(optional(path), None, secret=True)
    token_env: str | None = option(optional(_VARIABLE), None, secret=True)
    token_sha256: str | None = option(optional(_DIGEST), None, secret=True)

    def __post_init__(self):
        _sources("", self.token_file, self.token_env, self.token_sha256, needed=True)


@dataclass(frozen=True, slots=True)
class Goals:
    """What a goal gets if the operator does not say it."""

    lifetime: float = option(number(1, 30 * 86400), 3600)
    priority: int = option(count(0, 100), 50)
    budget: int = option(count(1, 1024), 20)


@dataclass(frozen=True, slots=True)
class Model:
    """One model at one address. Prices are per million tokens."""

    name: str = option(name, key=True)
    model: str = option(_MODEL)
    endpoint: str = option(_ENDPOINT)
    provider: str = option(one_of("chat-completions"), "chat-completions")
    api_key_file: str | None = option(optional(path), None, secret=True)
    api_key_env: str | None = option(optional(_VARIABLE), None, secret=True)
    proxy_env: str | None = option(optional(_VARIABLE), None, secret=True)
    input_price: float = option(number(0, 10**6), 0)
    output_price: float = option(number(0, 10**6), 0)
    output: str = option(one_of("json_schema", "json_object", "text"), "json_schema")
    effort: str | None = option(optional(one_of("low", "medium", "high")), None)
    concurrency: int = option(count(1, 8), 1)
    retries: int = option(count(0, 3), 1)
    tool_calls: bool = option(flag, True)    # whether the endpoint understands them
    goal_text: bool = option(flag, True)    # whether the words of a goal may be sent to it
    timeout: float = option(number(0.1, 60), 30)
    input_tokens: int = option(count(1, 10**6), 32_000)    # the most for one answer
    output_tokens: int = option(count(1, 10**6), 2_000)

    def __post_init__(self):
        _sources("", self.api_key_file, self.api_key_env, needed=False)


@dataclass(frozen=True, slots=True)
class Context:
    """Discovery of nodes, apps, tools and metrics at the controllers."""

    every: float = option(number(0.05, 3600), 20)
    wait: float = option(number(0.05, 120), 30)
    attempts: int = option(count(1, 100), 20)
    freshness: float = option(number(1, 86400), 900)    # how long an unreachable part stays known
    history: int = option(count(0, 64), 0)    # how many earlier states of the network are kept. 0: none
    keep: float = option(number(1, 366 * 86400), 30 * 86400)


@dataclass(frozen=True, slots=True)
class Change:
    """A metric that is worth a review when it moves by high. It must come back within low before it can be so again."""

    name: str = option(name, key=True)
    low: float = option(number(0, 1e15))
    high: float = option(number(0, 1e15))

    def __post_init__(self):
        if self.low >= self.high:
            raise Invalid("", "low must be below high")


@dataclass(frozen=True, slots=True)
class Reserve:
    """The last reviews of a session are kept for goals of at least this priority. 0 keeps none."""

    reviews: int = option(count(0, 1024), 0)
    priority: int = option(count(0, 100), 50)


@dataclass(frozen=True, slots=True)
class Review:
    """When a goal is looked at again, and how long one look may take."""

    trigger: str = option(one_of("period", "change", "request"), "period")
    interval: float = option(number(1, 86400), 60)
    changes: tuple[Change, ...] = option(table(Change, most=16), ())
    order: str = option(one_of("highest-priority", "longest-waiting"), "highest-priority")
    reserve: Reserve = option(part(Reserve), Reserve())
    timeout: float = option(number(0.1, 60), 45)
    retry: float = option(number(0.05, 3600), 5)
    retries: int = option(count(0, 100), 3)
    freshness: float = option(number(0.1, 3600), 120)    # the oldest reading that still counts
    achieved: str = option(one_of("stop", "watch"), "stop")    # once every limit of a goal is measurable and holds
    steady: int = option(count(1, 100), 2)    # reviews in a row that must see it
    repeats: int = option(count(0, 1024), 5)    # of the same suggestion while nothing changes. 0: no limit

    def __post_init__(self):
        if bool(self.changes) is not (self.trigger == "change"):
            raise Invalid("changes", "needed for trigger: change, and only for it")


@dataclass(frozen=True, slots=True)
class StageBudget:
    """The most that one stage may use. null means only the total counts."""

    name: str = option(name, key=True)
    input_tokens: int | None = option(optional(count(0, 10**9)), None)
    output_tokens: int | None = option(optional(count(0, 10**9)), None)
    cost_micros: int | None = option(optional(count(0, 10**9)), None)


@dataclass(frozen=True, slots=True)
class Budgets:
    """The most that all model calls of one session may use together."""

    input_tokens: int = option(count(0, 10**9), 1_000_000)
    output_tokens: int = option(count(0, 10**9), 100_000)
    cost_micros: int = option(count(0, 10**9), 0)    # 0 allows only models without a price
    reviews: int = option(count(1, 1024), 256)
    stages: tuple[StageBudget, ...] = option(table(StageBudget), ())


@dataclass(frozen=True, slots=True)
class Persistence:
    """Directories that survive a restart. Without one, the part keeps its state in memory only."""

    goals: str | None = option(optional(path), None)
    context: str | None = option(optional(path), None)
    journal: str | None = option(optional(path), None)
    memory: str | None = option(optional(path), None)
    outcomes: str | None = option(optional(path), None)
    execution: str | None = option(optional(path), None)


# Stages

@dataclass(frozen=True, slots=True)
class Intent:
    """Turns an operator's plain request into a goal."""

    enabled: bool = option(flag, False)
    mode: str = option(one_of(*MODES), "llm")
    model: str = option(name, "default")
    activation: str = option(one_of("manual", "automatic"), "manual")


@dataclass(frozen=True, slots=True)
class Tools:
    """Read-only controller tools that a reasoner may use. The lists can only remove tools."""

    enabled: bool = option(flag, False)
    mode: str = option(one_of(*MODES), "llm")
    kinds: tuple[str, ...] = option(items(one_of(*_TOOLS), unique=""), _TOOLS)
    apps: tuple[str, ...] = option(items(name, unique=""), ())    # empty means every app in scope
    exclude: tuple[str, ...] = option(items(text(256), unique=""), ())    # names of single tools
    rounds: int = option(count(1, 16), 4)
    calls: int = option(count(1, 64), 8)
    seconds: float = option(number(0.1, 30), 5)    # for one call
    result_bytes: int = option(count(256, 65536), 8192)


@dataclass(frozen=True, slots=True)
class Reasoner:
    """Judges the evidence of one goal. It advises and has no way to act."""

    enabled: bool = option(flag, False)
    mode: str = option(one_of(*MODES), "llm")
    model: str = option(name, "default")
    fallback: str = option(one_of("none", "deterministic"), "none")


@dataclass(frozen=True, slots=True)
class Limit:
    """The values of one input that may be suggested."""

    name: str = option(name, key=True)
    low: float | None = option(optional(number(-1e15, 1e15)), None)
    high: float | None = option(optional(number(-1e15, 1e15)), None)
    choices: tuple[str, ...] = option(items(text(256), unique=""), ())

    def __post_init__(self):
        if bool(self.choices) is (self.low is not None and self.high is not None) or self.choices and (self.low, self.high) != (None, None):
            raise Invalid("", "needs low and high, or choices")
        if not self.choices and self.low > self.high:
            raise Invalid("", "low is above high")

    def allows(self, value):
        if self.choices:
            return value in self.choices
        return type(value) in (int, float) and self.low <= value <= self.high


@dataclass(frozen=True, slots=True)
class When:
    """A condition on a described metric, for the choice by a fixed rule."""

    metric: str = option(name)
    above: float | None = option(optional(number(-1e15, 1e15)), None)
    below: float | None = option(optional(number(-1e15, 1e15)), None)

    def __post_init__(self):
        if self.above is self.below is None:
            raise Invalid("", "needs above or below")

    def holds(self, value):
        return (type(value) in (int, float) and (self.above is None or value > self.above)
                and (self.below is None or value < self.below))


@dataclass(frozen=True, slots=True)
class Expect:
    """What a described metric should show after an operation."""

    metric: str = option(name)
    low: float = option(number(-1e15, 1e15))
    high: float = option(number(-1e15, 1e15))

    def __post_init__(self):
        if self.low > self.high:
            raise Invalid("", "low is above high")


@dataclass(frozen=True, slots=True)
class Operation:
    """One operation of an app that may be suggested. Only stages.execution can have it carried out."""

    app: str = option(text(128))
    operation: str = option(name)    # without the name of the app
    purpose: str = option(text(512))
    controller: str | None = option(optional(name), None)    # null: any one that has the app
    nodes: tuple[str, ...] = option(items(node, unique="", most=64), ())    # empty: every node in scope
    limits: tuple[Limit, ...] = option(table(Limit, most=32), ())
    values: Data = option(data(dict), Data())    # for the choice by a fixed rule
    when: tuple[When, ...] = option(items(part(When), most=16), ())
    expect: tuple[Expect, ...] = option(items(part(Expect), unique="metric", most=16), ())
    lifetime: float = option(number(1, 3600), 300)    # seconds that a suggestion stays open


@dataclass(frozen=True, slots=True)
class Planning:
    """Suggests one of the reviewed operations below. It never carries one out."""

    enabled: bool = option(flag, False)
    mode: str = option(one_of(*MODES), "llm")
    model: str = option(name, "default")
    operations: tuple[Operation, ...] = option(items(part(Operation)), ())


@dataclass(frozen=True, slots=True)
class TwinModel:
    """One separate simulation. from_suggestion maps its inputs to those of the operation. Its other inputs are metrics."""

    name: str = option(name)
    adapter: str = option(_NAME, "mock")    # mock, socket, or one that trusted code has added
    socket: str | None = option(optional(path), None)
    operations: tuple[str, ...] = option(items(_NAME, unique="", most=64), ())    # App_operation. empty: all
    from_suggestion: Data = option(data(dict), Data())
    profile: Data = option(data(dict), Data())    # what it models, until when, how well, and its reference cases


@dataclass(frozen=True, slots=True)
class Twin:
    """Asks a separate, isolated simulation about a suggestion."""

    enabled: bool = option(flag, False)
    mode: str = option(one_of(*MODES), "deterministic")
    model: str = option(name, "default")
    timeout: float = option(number(0.05, 60), 5)
    needed: bool = option(flag, False)    # only a supported suggestion goes further
    twins: tuple[TwinModel, ...] = option(items(part(TwinModel), unique="name", most=16), ())


@dataclass(frozen=True, slots=True)
class ReviewRule:
    """What a fixed reviewer admits, if every named metric is within its limits."""

    name: str = option(name)
    decisions: tuple[str, ...] = option(items(one_of("review", "observe", "draft"), unique=""), ("review", "observe", "draft"))    # draft: a suggestion
    operations: tuple[str, ...] = option(items(_NAME, unique="", most=64), ())    # App_operation. empty: all
    nodes: tuple[str, ...] = option(items(node, unique="", most=64), ())
    limits: tuple[Limit, ...] = option(table(Limit, most=32), ())


@dataclass(frozen=True, slots=True)
class Assurance:
    """An independent second opinion on a decision. Off never means approved."""

    enabled: bool = option(flag, False)
    mode: str = option(one_of(*MODES), "deterministic")
    model: str = option(name, "default")
    timeout: float = option(number(0.05, 60), 2)
    refusal: str = option(one_of("stop", "mark"), "stop")    # what happens to a suggestion that is not admitted
    socket: str | None = option(optional(path), None)    # deterministic: a reviewer in its own process
    rules: tuple[ReviewRule, ...] = option(items(part(ReviewRule), unique="name", most=64), ())    # deterministic: a reviewer in this one


@dataclass(frozen=True, slots=True)
class Policy:
    """When a suggestion may be put to a person. The first one that names the operation and node decides."""

    name: str = option(name)
    operations: tuple[str, ...] = option(items(_NAME, unique="", most=64), ())
    nodes: tuple[str, ...] = option(items(node, unique="", most=64), ())
    needs: tuple[str, ...] = option(items(one_of("twin", "assurance"), unique=""), ())    # must have spoken for it
    uncertainty: float | None = option(optional(number(0, 1)), None)    # the most that the planner may state
    per_hour: int | None = option(optional(count(1, 1000)), None)


@dataclass(frozen=True, slots=True)
class Governance:
    """Policies for what may be asked of a person. The existing guard keeps its own checks."""

    enabled: bool = option(flag, False)
    mode: str = option(one_of("deterministic", "manual"), "manual")
    policies: tuple[Policy, ...] = option(items(part(Policy), unique="name", most=64), ())


@dataclass(frozen=True, slots=True)
class GuardedAction:
    """What the file of the guard calls one operation at one node."""

    name: str = option(name)
    operation: str = option(_NAME)    # App_operation
    node: str = option(node)


@dataclass(frozen=True, slots=True)
class Execution:
    """Who carries out a suggestion. Off: a person. guard: the separate guard. direct: the Orchestrator itself."""

    enabled: bool = option(flag, False)
    mode: str = option(one_of("direct", "guard"), "guard")    # nothing becomes direct unless the file says so
    per_hour: int = option(count(1, 1000), 4)
    stop_after_failures: int = option(count(1, 100), 1)
    timeout: float = option(number(0.1, 60), 30)    # for one answer
    commands: bool = option(flag, False)    # direct: also the listed commands, which pass by the app's own logic
    socket: str | None = option(optional(path), None)    # guard: where it asks whether a request still stands
    actions: tuple[GuardedAction, ...] = option(items(part(GuardedAction), unique="name", most=64), ())


@dataclass(frozen=True, slots=True)
class Note:
    """Something that a person knows. A higher version takes the place of an earlier one."""

    name: str = option(name)
    text: str = option(text(1024))
    origin: str = option(_NAME)    # who or what says so
    version: int = option(count(1, 10**6), 1)
    nodes: tuple[str, ...] = option(items(node, unique="", most=64), ())    # empty: about everything
    expires: str | None = option(optional(_MOMENT), None)    # null: after the lifetime below

    @property
    def until(self):
        return self.expires and datetime.strptime(self.expires, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()

    def __post_init__(self):
        try:
            self.until
        except ValueError:
            raise Invalid("expires", "is no real time") from None


@dataclass(frozen=True, slots=True)
class Memory:
    """Earlier results for the next review. They are history and never evidence."""

    enabled: bool = option(flag, False)
    backend: str = option(name, "memory")    # memory, file, or one that trusted code has added
    entries: int = option(count(1, 1024), 64)
    lifetime: float = option(number(1, 366 * 86400), 30 * 86400)
    notes: tuple[Note, ...] = option(items(part(Note)), ())


@dataclass(frozen=True, slots=True)
class SkillEntry:
    """One reviewed skill. Its text is here, or it comes from trusted code and has the digest of what was reviewed."""

    name: str = option(name)
    version: str = option(_NAME)
    nodes: tuple[str, ...] = option(items(node, unique="", most=64), ())    # empty: every node in scope
    metrics: tuple[str, ...] = option(items(_NAME, unique="", most=16), ())    # that must have been read
    text: str | None = option(optional(text(8192)), None)
    digest: str | None = option(optional(_DIGEST), None)


@dataclass(frozen=True, slots=True)
class Skills:
    """Reviewed guides for the reasoner and the planner. They inform and permit nothing."""

    enabled: bool = option(flag, False)
    mode: str = option(one_of(*MODES), "llm")
    model: str = option(name, "default")
    source: str = option(name, "file")
    most: int = option(count(1, 8), 2)    # for one review
    skills: tuple[SkillEntry, ...] = option(items(part(SkillEntry), unique="name", most=16), ())


@dataclass(frozen=True, slots=True)
class Correlation:
    """Compares measurements of related nodes."""

    enabled: bool = option(flag, False)
    units: Data = option(data(list), Data("[]"))
    policies: Data = option(data(list), Data("[]"))

    @property
    def document(self):
        """The form that the module reads."""
        return json.dumps({"version": 1, "units": self.units.value, "policies": self.policies.value})


@dataclass(frozen=True, slots=True)
class Evaluation:
    """Judges by later readings what came of an operation that somebody reports as done."""

    enabled: bool = option(flag, False)
    mode: str = option(one_of(*MODES), "deterministic")
    model: str = option(name, "default")
    window: float = option(number(1, 82800), 60)    # seconds of observation after an operation


@dataclass(frozen=True, slots=True)
class Learning:
    """Writes lessons from outcomes to the memory. It changes no model, rule, simulation or setting."""

    enabled: bool = option(flag, False)
    strategy: str = option(name, "lessons")


@dataclass(frozen=True, slots=True)
class Stages:
    intent: Intent = option(part(Intent), Intent())
    tools: Tools = option(part(Tools), Tools())
    reasoner: Reasoner = option(part(Reasoner), Reasoner())
    planning: Planning = option(part(Planning), Planning())
    twin: Twin = option(part(Twin), Twin())
    assurance: Assurance = option(part(Assurance), Assurance())
    governance: Governance = option(part(Governance), Governance())
    execution: Execution = option(part(Execution), Execution())
    memory: Memory = option(part(Memory), Memory())
    skills: Skills = option(part(Skills), Skills())
    correlation: Correlation = option(part(Correlation), Correlation())
    evaluation: Evaluation = option(part(Evaluation), Evaluation())
    learning: Learning = option(part(Learning), Learning())

    # Parts of the project that this file cannot switch on, and why.
    ELSEWHERE: ClassVar[dict] = {
        "commitments": "coordination/ is a library with local examples, and not part of the service",
        "cooperation": "coordination/ is a library with local examples, and not part of the service",
        "workflows": "workflows/ holds local examples, and is not part of the service that this file describes"}

    @property
    def enabled(self):
        return tuple(f.name for f in fields(self) if getattr(self, f.name).enabled)


# What a profile switches on. The file can still change every setting. No profile enables the service.
PROFILES = {
    "none": {},
    # An operator's words become a goal at once, because nothing in this profile can act.
    "minimal": {"stages": {"intent": {"enabled": True, "activation": "automatic"},
                           "tools": {"enabled": True}, "reasoner": {"enabled": True}}},
}


@dataclass(frozen=True, slots=True)
class Settings:
    version: int = option(exactly(VERSION), VERSION)
    enabled: bool = option(flag, False)
    profile: str = option(one_of(*PROFILES), "none")
    description: str | None = option(optional(text(500)), None)
    inspection: bool = option(flag, False)
    environment: Environment = option(part(Environment), Environment())
    controllers: tuple[Controller, ...] = option(items(part(Controller), unique="name", most=16), ())
    operators: tuple[Operator, ...] = option(items(part(Operator), unique="name"), ())
    goals: Goals = option(part(Goals), Goals())
    models: tuple[Model, ...] = option(table(Model, most=8), ())
    context: Context = option(part(Context), Context())
    review: Review = option(part(Review), Review())
    budgets: Budgets = option(part(Budgets), Budgets())
    persistence: Persistence = option(part(Persistence), Persistence())
    stages: Stages = option(part(Stages), Stages())

    def __post_init__(self):
        for share in self.budgets.stages:
            if not hasattr(getattr(self.stages, share.name, None), "model"):
                raise Invalid(f"budgets.stages.{share.name}", "this is no stage with a model")
        for stage in self.stages.enabled:
            chosen = getattr(self.stages, stage)
            if getattr(chosen, "mode", None) == "llm" and hasattr(chosen, "model") and not self.model(chosen.model):
                raise Invalid(f"stages.{stage}.model", "no such entry in models")

    def model(self, label):
        """Return the model with this name, or None."""
        return next((m for m in self.models if m.name == label), None)
