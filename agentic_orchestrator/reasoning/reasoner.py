"""Asks a chosen provider for structured advice and checks everything around the answer.

The request is built from the goal book and qualified evidence, never by a provider. The
reply counts only if it is well formed, belongs to the request, stays within its limits,
and the goal, evidence and history still stand afterwards. Advice grants no authority.
"""

from abc import ABC, abstractmethod
import asyncio
from dataclasses import asdict, dataclass
import time
from uuid import uuid4

from ..goal_lifecycle.goals import _identifier
from ..observation.evidence import LIMIT, MAX_AGE, _number
from ..observation.metrics import _require
from ..retrieval.memory import Query
from .contract import (REQUEST, Allowance, Past, Reading, ReasoningRequest, ReasoningResponse, _amount,
                       decode_response, encode_request, encode_response, objection)
from .planner import Review
from .scheduler import Request

MAX_TIMEOUT = 60
FINAL = "stale", "unavailable"  # another provider could not answer either


@dataclass(frozen=True, slots=True)
class Usage:
    """What a measured provider reports for one call."""

    input_tokens: int
    output_tokens: int
    cost_micros: int

    def __post_init__(self):
        for value in (self.input_tokens, self.output_tokens, self.cost_micros):
            _amount(value)


@dataclass(frozen=True, slots=True)
class Reply:
    text: str
    usage: Usage | None = None


class NoReply(Exception):
    """A provider has no answer, for a short fixed reason. sent=False means it cost nothing."""

    def __init__(self, reason, usage=None, *, sent=True):
        super().__init__(reason)
        _identifier(reason)
        self.reason, self.usage, self.sent = reason, usage, sent


class Provider(ABC):
    """One way to answer. It sees only the request and returns only text, or raises NoReply."""

    measured = True  # uses real tokens or money, and must report them
    speaks = REQUEST  # the version of the messages

    @abstractmethod
    async def complete(self, request: ReasoningRequest) -> Reply: ...


class _Local(Provider):
    """Answers with a fixed rule, without tokens or money."""

    measured = False

    async def complete(self, request):
        await asyncio.sleep(0)
        wanted = self.wanted(request)
        return Reply(encode_response(ReasoningResponse(
            request.request_id, request.goal, request.revision,
            "observe" if wanted else "review", tuple(item.ref for item in request.evidence),
            self.rationale, 0, wanted)))


class Mock(_Local):
    rationale = "Fixed answer for tests"

    def wanted(self, request):
        return ()


class Deterministic(_Local):
    rationale = "Rule: observe while a needed metric is missing, otherwise review"

    def wanted(self, request):
        return tuple(name for name, _ in request.missing)


# Spending

@dataclass(frozen=True, slots=True)
class Budget:
    """One session's limits. Without a real budget no measured provider is ever called."""

    symbolic: int = 1024
    input_tokens: int = 0
    output_tokens: int = 0
    cost_micros: int = 0

    def __post_init__(self):
        for value in (self.symbolic, self.input_tokens, self.output_tokens, self.cost_micros):
            _amount(value)


_REAL = "input_tokens", "output_tokens", "cost_micros"


class Meter:
    """Keeps symbolic units and real use apart. Neither pays for the other."""

    def __init__(self, budget):
        _require(type(budget) is Budget, "expected budget")
        self._budget, self._spent = budget, dict.fromkeys(("symbolic", *_REAL), 0)

    def reserve(self, provider, request):
        """Charge the most that a call may use. Return the charge, or None if refused."""
        if provider.measured:
            charge = {name: getattr(request.allowance, name) for name in _REAL}
        else:  # one symbolic unit per reading, reference and reply
            charge = {"symbolic": len(request.evidence) + len(request.history) + 1}
        if any(self._spent[k] + v > getattr(self._budget, k) for k, v in charge.items()):
            return None
        for name, value in charge.items():
            self._spent[name] += value
        return charge

    def settle(self, provider, charge, usage):
        """Replace the charge by the reported use. Return an objection, or None."""
        if not provider.measured:
            return None if usage is None else "invalid-usage"
        if type(usage) is not Usage:
            return "invalid-usage"  # the full charge stays
        for name, value in charge.items():
            self._spent[name] += getattr(usage, name) - value
        over = any(getattr(usage, name) > value for name, value in charge.items())
        return "over-allowance" if over else None

    def refund(self, charge):
        for name, value in charge.items():
            self._spent[name] -= value

    def status(self):
        rows = {name: {"spent": spent, "limit": getattr(self._budget, name)}
                for name, spent in self._spent.items()}
        return {"symbolic": rows.pop("symbolic"), "measured": rows}


# What a question rests on

def standing(book, key, revision, environment, resource):
    """Return the goal while this exact revision is the active one for its resource."""
    view = book.inspect(key)
    goal = view.goal
    valid = (view.preferred_id == key and view.revision == revision
             and goal.state == "active" and goal.scope == (environment, resource))
    return goal if valid else None


def recall(memory, environment, goal):
    """Return the approved history of a goal. It is never evidence."""
    if memory is None:
        return ()
    space = memory.space
    age = min(MAX_AGE, goal.freshness_seconds)
    rows = memory.retrieve(Query(
        space.orchestrator, *environment, goal.record_id, goal.resource_id, age, 0, LIMIT))
    return tuple(Past(r.event, r.decision, r.category, r.observed_at,
                      min(r.valid_until, r.observed_at + age), r.confidence, r.provenance)
                 for r in rows)


# One session

@dataclass(frozen=True, slots=True)
class Advice:
    """The outcome of one question. tried names each provider and what came of it."""

    reason: str
    response: ReasoningResponse | None = None
    provider: str | None = None
    tried: tuple[tuple[str, str], ...] = ()


class NoAdvice(Exception):
    """A structured answer that the earlier review/observe adapter cannot express."""


class Reasoner:
    """Asks the first provider, then an explicit fallback. providers maps names in order."""

    speaks = REQUEST

    def __init__(self, book, providers, *, clock=time.time, timeout=0.4, allowance=Allowance(),
                 budget=Budget(), memory=None, meter=None):
        self._providers = dict(providers)
        _require(1 <= len(self._providers) <= 2, "expected a provider and at most one fallback")
        for name, provider in self._providers.items():
            _identifier(name)
            _require(isinstance(provider, Provider) and type(provider.measured) is bool
                     and provider.speaks == self.speaks, "expected provider")
        _require(_number(timeout) and 0 < timeout <= MAX_TIMEOUT, "invalid timeout")
        _require(type(allowance) is Allowance, "expected allowance")
        self._book, self._clock, self._memory = book, clock, memory
        self._timeout, self._allowance = timeout, allowance
        # Trusted code can pass a meter that several sessions share.
        self._meter = Meter(budget) if meter is None else meter
        self._late = {}  # calls that have not stopped yet, by provider
        self._last_time = 0

    @property
    def longest(self):
        """Seconds that one question can take."""
        return self._timeout * len(self._providers)

    def status(self):
        return {"providers": list(self._providers), "busy": sorted(self._late),
                "spending": self._meter.status()}

    def close(self):
        for task in self._late.values():
            task.cancel()

    async def __call__(self, review: Review) -> Advice:
        """Answer an open review of the planner. The planner judges the evidence again."""
        _require(type(review) is Review, "expected review")
        return await self._answer(
            review.goal, review.revision, review.trigger,
            (review.environment_type, review.environment_id),
            [(r.resource, dict(ref=r.observation_id, source=r.source_id, node=r.node,
                               metric=r.metric, unit=r.unit, value=r.value, labels=r.labels,
                               measured_at=r.measured_at, valid_until=r.valid_until))
             for r in review.readings], review.missing)

    async def adapter(self, request: Request) -> str:
        """Serve the earlier Scheduler, whose adapters answer review or observe."""
        _require(type(request) is Request, "expected request")
        e = request.measurement
        advice = await self._answer(
            request.goal, request.revision, request.trigger,
            (e.environment_type, e.environment_id),
            [(e.identity, dict(ref=e.source_ref, source=e.source_id, node=e.identity,
                               metric="gain", unit="dB", value=e.gain,
                               measured_at=e.observed_at, valid_until=e.valid_until))], ())
        if advice.response is None or advice.response.decision not in ("review", "observe"):
            raise NoAdvice(advice.reason)
        return advice.response.decision

    # Questions

    async def _answer(self, *facts):
        try:
            request = self._build(*facts)
            if request is None or not self._stands(request):
                return Advice("stale")
            encode_request(request)
        except Exception:  # noqa: BLE001 - fail closed when a store or the data fails
            return Advice("unavailable")
        tried = []
        for name, provider in self._providers.items():
            reason, response = await self._ask(name, provider, request)
            tried.append((name, reason))
            if response or reason in FINAL:
                return Advice(reason, response, name, tuple(tried))
        return Advice(reason, None, name, tuple(tried))

    def _now(self):
        now = self._clock()
        _require(_number(now) and now >= self._last_time, "invalid clock")
        self._last_time = now
        return now

    def _goal(self, key, revision, environment, resource):
        """Return the goal while this exact revision is the active one for its resource.

        The book withdraws an expired goal, and the deadline covers what happens later.
        """
        return standing(self._book, key, revision, environment, resource)

    def _build(self, key, revision, trigger, environment, readings, missing):
        now = self._now()
        places = {resource for resource, _ in readings}
        if len(places) != 1:
            return None
        resource, = places
        goal = self._goal(key, revision, environment[1], resource)
        if goal is None:
            return None
        evidence = tuple(Reading(**dict(r, valid_until=min(
            r["valid_until"], r["measured_at"] + goal.freshness_seconds))) for _, r in readings)
        history = self._history(environment, goal)
        deadline = min(now + self.longest, goal.expires_at.timestamp(),
                       *(item.valid_until for item in (*evidence, *history)))
        if deadline <= now:
            return None
        return ReasoningRequest(uuid4().hex, key, revision, *environment, resource, trigger,
                                goal.objective, goal.constraints, evidence,
                                tuple(dict(missing).items()), history, now, deadline,
                                self._allowance)

    def _history(self, environment, goal):
        return recall(self._memory, environment, goal)

    def _stands(self, request):
        """Say whether everything that the request states is still true."""
        now = self._now()
        environment = request.environment_type, request.environment_id
        goal = self._goal(request.goal, request.revision, environment[1], request.resource)
        return (goal is not None and now < request.deadline
                and self._history(environment, goal) == request.history)

    # One provider

    async def _ask(self, name, provider, request):
        """Return the reason and, only if it is acceptable, the response."""
        if name in self._late:
            return "busy", None
        try:
            if not self._stands(request):
                return "stale", None
        except Exception:  # noqa: BLE001 - fail closed when a store fails
            return "unavailable", None
        charge = self._meter.reserve(provider, request)
        if charge is None:
            return "budget", None
        reason, reply = await self._call(name, provider, request)
        if type(reply) is NoReply:
            if not reply.sent:
                self._meter.refund(charge)
            elif reply.usage is not None:
                self._meter.settle(provider, charge, reply.usage)
        if reason:
            return reason, None  # if the use is unknown, the full charge stays
        reason = self._meter.settle(provider, charge, reply.usage)
        if reason:
            return reason, None
        try:
            reason, response = self._judge(request, reply.text)
        except (TypeError, ValueError):
            return "malformed", None
        if reason:
            return reason, None
        try:
            return ("answered", response) if self._stands(request) else ("stale", None)
        except Exception:  # noqa: BLE001 - fail closed when a store fails
            return "unavailable", None

    @staticmethod
    def _judge(request, text):
        """Return an objection or None, with the response. Raise ValueError if it is malformed."""
        response = decode_response(text)
        return objection(request, response), response

    async def _call(self, name, provider, request):
        async def call():
            return await provider.complete(request)

        def ended(task):
            self._late.pop(name, None)
            if not task.cancelled():
                task.exception()

        loop = asyncio.get_running_loop()
        end = loop.time() + self._timeout
        task = self._late[name] = asyncio.create_task(call())
        task.add_done_callback(ended)
        try:
            await asyncio.wait({task}, timeout=self._timeout)
        finally:
            task.cancel()
        if not task.done() or loop.time() >= end:
            return "timeout", None
        if not task.cancelled() and type(task.exception()) is NoReply:
            return task.exception().reason, task.exception()
        if task.cancelled() or task.exception() or type(task.result()) is not Reply:
            return "failed", None
        return None, task.result()


# Selection by name

class ProviderRegistry:
    """The providers that a configuration may name. Only trusted code can add one."""

    session = Reasoner

    def __init__(self):
        self._factories = {"deterministic": Deterministic, "mock": Mock}

    def names(self):
        return tuple(sorted(self._factories))

    def register(self, name, factory):
        _identifier(name)
        _require(callable(factory), "expected factory")
        _require(name not in self._factories, "name already registered")
        self._factories[name] = factory

    def build(self, document, book, *, clock=time.time, memory=None):
        """Create a session from decoded trusted configuration. provider must be named."""
        _require(type(document) is dict and {"provider"} <= document.keys()
                 <= {"provider", "fallback", "timeout", "allowance", "budget", "history"},
                 "invalid reasoning configuration")
        history = document.get("history", False)
        _require(type(history) is bool and (memory is not None or not history),
                 "history needs a configured memory")
        chosen = [document[role] for role in ("provider", "fallback") if role in document]
        try:
            providers = dict(map(self._create, chosen))
            _require(len(providers) == len(chosen), "the fallback must be another provider")
            return self.session(book, providers, clock=clock, timeout=document.get("timeout", 0.4),
                            allowance=Allowance(**document.get("allowance", {})),
                            budget=Budget(**document.get("budget", {})),
                            memory=memory if history else None)
        except TypeError as exc:
            raise ValueError("invalid reasoning options") from exc

    def _create(self, choice):
        _require(type(choice) is dict and "name" in choice and choice.keys() <= {"name", "options"},
                 "invalid provider")
        name = choice["name"]
        _require(name in self._factories, "unknown provider")
        return name, self._factories[name](**choice.get("options", {}))


def describe(advice, *, private=False):
    """Summarize advice for a log. private adds the provider's words, for local display."""
    found = {"reason": advice.reason, "provider": advice.provider,
             "tried": [list(item) for item in advice.tried]}
    response = advice.response
    if response:
        found |= {"decision": response.decision, "uncertainty": response.uncertainty,
                  "cited": list(response.evidence), "wanted": list(response.observations)}
        if private:
            found["rationale"] = response.rationale
            if response.draft:
                found["draft"] = asdict(response.draft)
    return found
