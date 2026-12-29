"""Asks for advice with a view of the network, by version 2 of the messages.

The spending, limits, fallback and checks are those of the earlier session. Each provider gets a
view of its own, by the policy for inside or outside. An answer counts only if everything that its
view rests on still stands. It is advice and permits nothing.
"""

from abc import abstractmethod
from dataclasses import dataclass
from functools import partial
from uuid import uuid4

from ..context.builder import Refused
from ..observation.metrics import _require
from .context import Prepared, TurnContext
from .context_contract import (REQUEST, ContextRequest, ContextResponse, decode_response,
                               encode_request, encode_response, objection)
from .planner import Review
from .reasoner import FINAL, Advice, Provider, ProviderRegistry, Reasoner, Reply, standing

# Another provider may have a smaller view or one with another policy.
ONLY_HERE = "not-shared", "oversized"


class ContextProvider(Provider):
    """One way to answer a version 2 request. external says whether the view leaves this process."""

    speaks = REQUEST
    external = True

    @abstractmethod
    async def complete(self, request: ContextRequest) -> Reply: ...


class ContextRule(ContextProvider):
    """Answers by a fixed rule: observe while a needed metric is missing, otherwise review."""

    measured = external = False
    rationale = "Rule: observe while a needed metric is missing, otherwise review"

    async def complete(self, request):
        view = request.view
        seen = {item.id for item in view.items if item.kind == "evidence"}
        names = {name for name, _ in view.unknown}
        wanted = tuple(name for name in request.metrics if name in names)
        return Reply(encode_response(ContextResponse(
            request.request_id, view.goal, view.revision, view.generation,
            "observe" if wanted else "review", tuple(sorted(seen)), self.rationale, 0, wanted,
            tuple(item.id for item in view.items if item.kind == "skill"))))


@dataclass(frozen=True, slots=True)
class ContextAdvice(Advice):
    """prepared.view.refs says what the IDs of the response stand for."""

    prepared: Prepared | None = None


class ContextReasoner(Reasoner):
    """One session over a TurnContext. providers maps names in order, with at most one fallback."""

    speaks = REQUEST

    def __init__(self, book, providers, turns, **options):
        super().__init__(book, providers, **options)
        _require(type(turns) is TurnContext and options.get("memory") is None, "expected turns")
        _require(all(type(p.external) is bool for p in self._providers.values()),
                 "invalid provider")
        self._turns, self._open = turns, {}

    @property
    def turns(self):
        return self._turns

    @property
    def longest(self):
        return len(self._providers) * (self._timeout + self._turns.wait)

    async def adapter(self, request):
        """Refuse. The earlier scheduler cannot carry what this session says."""
        raise TypeError("a session with context cannot serve the earlier scheduler")

    async def __call__(self, review: Review, *, guidance=(), absent=()) -> ContextAdvice:
        """Answer an open review. guidance and absent are what earlier turns brought."""
        _require(type(review) is Review, "expected review")
        tried = []
        for name, provider in self._providers.items():
            prepared = response = None
            try:
                prepared = await self._turns.prepare(
                    review, external=provider.external, guidance=guidance, absent=absent)
                request = self._question(review, prepared)
            except Refused as no:
                reason, last = no.reason, no.reason not in ONLY_HERE
            except Exception:  # noqa: BLE001 - fail closed when a store or the data fails
                reason, last = "unavailable", True
            else:
                self._open[request.request_id] = prepared
                try:
                    reason, response = await self._ask(name, provider, request)
                finally:
                    del self._open[request.request_id]
                last = reason in FINAL
            tried.append((name, reason))
            if response or last:
                break
        return ContextAdvice(reason, response, name, tuple(tried), prepared if response else None)

    def _question(self, review, prepared):
        now, view = self._now(), prepared.view
        resource, = {r.resource for r in review.readings}
        goal = standing(self._book, review.goal, review.revision, review.environment_id, resource)
        if goal is None:
            raise Refused("goal")
        deadline = min(now + self.longest, view.valid_until, goal.expires_at.timestamp())
        if deadline <= now:
            raise Refused("expired")
        metrics = {r.metric for r in review.readings} | dict(review.missing).keys()
        request = ContextRequest(uuid4().hex, goal.objective, goal.constraints, view,
                                 tuple(sorted(metrics)), now, deadline, self._allowance)
        encode_request(request)
        return request

    def _stands(self, request):
        return (self._now() < request.deadline
                and self._turns.objection(self._open[request.request_id]) is None)

    @staticmethod
    def _judge(request, text):
        response = decode_response(text)
        return objection(request, response), response


class ContextRegistry(ProviderRegistry):
    """The providers that a configuration may name for version 2."""

    def __init__(self, turns):
        self._factories = {"deterministic": ContextRule}
        self.session = partial(ContextReasoner, turns=turns)
