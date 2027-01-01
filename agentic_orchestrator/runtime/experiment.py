"""Composes the service from one configuration file.

It chooses the parts, checks that they fit together and hands each one what it needs. The parts
themselves are the ones that the earlier settings use too. Only the execution stage can act, and
only if the file asks for it.
"""

from dataclasses import asdict
from datetime import datetime, timezone
from functools import partial
import hashlib
from math import ceil
import re
import time

from ..config.fields import Invalid
from ..config.secrets import secret
from .assembly import Assembly, Part
from .checks import WAIT, Checks, time_to_choose, uses_model
from .extensions import Extensions

DOMAIN = "experiment"    # what every node in scope belongs to, so a model may be told about it
MAX_VIEW = 16384
NEVER = 9e14    # a change that no reading can show
_TOKEN = re.compile(r"[!-~]{32,256}")
_WORDS = {"approve": "approved", "reject": "rejected"}


class Experiment:
    """Plans the parts at once, builds them with build(), and gives a running Assembly."""

    def __init__(self, settings, *, env=None, clock=time.time, log=None, extensions=Extensions()):
        self._settings, self._env, self._clock = settings, env, clock
        self._log, self._extensions = log or (lambda line: None), extensions
        self._controllers = tuple(c for c in settings.controllers if c.enabled)
        self._stages = settings.stages
        Checks(settings, self._controllers, extensions).run()
        self._assembly = Assembly(self._parts())

    @property
    def names(self):
        """The parts that will be built, in this order."""
        return self._assembly.names

    def build(self):
        return self._assembly.build()

    def verify(self):
        """Read every secret and check every address that the parts will need, and start nothing."""
        self._operators()
        if "models" in self.names:
            self._models()
        if self._stages.assurance.socket and self._stages.assurance.enabled:
            self._assurance()

    def plan(self):
        """Describe what would be built, without secrets."""
        models = {getattr(self._stages, name).model for name in self._stages.enabled if self._uses_model(name)}
        found = {
            "profile": self._settings.profile, "parts": [[name, list(needs)] for name, needs in self._assembly.needs.items()],
            "stages": self._chosen(),
            "models": {name: {"model": self._settings.model(name).model, "endpoint": self._settings.model(name).endpoint}
                       for name in sorted(models)},
            "controllers": {c.name: {"origin": c.origin, "nodes": list(c.nodes)} for c in self._controllers}}
        return found | ({"execution": self._acting()} if self._stages.execution.enabled else {})

    def _acting(self):
        """Say what may be carried out, and by whom."""
        chosen, listed = self._stages.execution, self._stages.planning.operations
        if chosen.mode == "guard":
            return {"mode": "guard", "socket": chosen.socket, "actions": {one.name: [one.operation, one.node] for one in chosen.actions}}
        nodes = {c.name: list(c.nodes) for c in self._controllers}
        return {"mode": "direct", "per_hour": chosen.per_hour, "stop_after_failures": chosen.stop_after_failures, "commands": chosen.commands, "operations": [
            {"operation": f"{o.app}_{o.operation}", "nodes": list(o.nodes) or sorted({n for c, own in nodes.items() if o.controller in (None, c) for n in own}, key=int),
             "limits": {limit.name: list(limit.choices) or [limit.low, limit.high] for limit in o.limits}} for o in listed]}

    def about(self, parts):
        """Describe the running service. It is ready once it knows what the controllers offer."""
        state = parts["context"].status()["state"] if "context" in parts else "ready"
        doc = {"ready": state in ("ready", "partial"), "profile": self._settings.profile, "parts": list(parts.names),
               "stages": self._chosen()}
        if "tools" in parts:
            doc["tools"] = parts["tools"].catalogue.status()
        if self._direct:
            doc["execution"] = parts["execution"].status()
        return doc | ({"models": parts["models"].status()} if "models" in parts else {})

    def _chosen(self):
        """Return how each enabled stage works, and with which model."""
        found = {}
        for name in self._stages.enabled:
            stage = getattr(self._stages, name)
            found[name] = {"mode": stage.mode} if hasattr(stage, "mode") else {}
            if self._uses_model(name):
                found[name]["model"] = stage.model
        return found

    @property
    def _direct(self):
        return self._stages.execution.enabled and self._stages.execution.mode == "direct"

    def _uses_model(self, stage):
        return uses_model(self._stages, stage)

    # The parts

    def _parts(self):
        settings, stages = self._settings, self._stages
        parts = [Part("goals", self._goals)]
        if self._controllers:
            parts.append(Part("context", self._context, run=lambda context: context.run()))
        if stages.reasoner.enabled:
            parts.append(Part("readings", self._readings, ("context",)))
            parts.append(Part("evidence", self._evidence, ("context", "readings")))
        models = ("models",) if any(self._uses_model(name) for name in stages.enabled) else ()
        if models:
            parts.append(Part("models", self._models))
        tools = ("tools",) if stages.tools.enabled else ()
        manual = tools if stages.tools.mode == "manual" else ()
        if tools:
            parts.append(Part("tools", self._tools, ("context",)))
        memory = ("memory",) if stages.memory.enabled else ()
        if memory:
            parts.append(Part("memory", self._memory))
        before = tuple(name for name in ("skills", "correlation") if getattr(stages, name).enabled)
        if stages.skills.enabled:
            parts.append(Part("skills", self._skills, ("goals", *(models if self._uses_model("skills") else ()))))
        if stages.correlation.enabled:
            parts.append(Part("correlation", self._correlation, ("goals", "context", "evidence")))
        twin = ("predictions",) if stages.twin.enabled else ()
        if twin:
            parts.append(Part("predictions", self._predictions, ("goals",)))
        if settings.operators:
            asks = ("models",) if self._uses_model("intent") else ()
            parts.append(Part("operators", self._intake, ("goals", "context", *asks, *manual, *memory), listen=lambda intake: intake.listen()))
        if stages.evaluation.enabled:
            before += ("evaluation",)
            needs = ("goals", "context", "evidence", *(models if self._uses_model("evaluation") else ()), *(memory if stages.learning.enabled else ()))
            parts.append(Part("evaluation", self._evaluation, needs, run=lambda evaluation: evaluation.run()))
        if stages.reasoner.enabled:
            own = (*(models if self._uses_model("reasoner") else ()), *(() if manual else tools), *memory, *twin, *before)
            parts.append(Part("reasoner", self._reasoner, ("goals", "context", "readings", "evidence", *own),
                              run=lambda reasoner: reasoner.run()))
        reviewer = ("assurance",) if stages.assurance.enabled and stages.assurance.mode != "manual" else ()
        if reviewer:
            parts.append(Part("assurance", self._assurance, models if self._uses_model("assurance") else ()))
        if stages.reasoner.enabled:
            more = reviewer
            asks = (*(models if self._uses_model("planning") or self._uses_model("twin") else ()), *memory, *twin, *before)
            if settings.persistence.journal:
                parts.append(Part("journal", self._journal))
                more += ("journal",)
            if self._direct:
                parts.append(Part("execution", self._execution, ("evaluation",)))
                more += ("execution",)
            elif stages.execution.enabled:
                parts.append(Part("execution", self._handover, ("goals", "evidence"), listen=lambda desk: desk.listen()))
                more += ("execution",)
            parts.append(Part("loop", self._loop, ("goals", "context", "evidence", "operators", "reasoner", *asks, *more),
                              run=lambda loop: loop.run()))
        return parts

    @property
    def _place(self):
        return self._settings.environment.type, self._settings.environment.name

    def _nodes(self):
        """Return (controller, node, resource) for everything in scope."""
        from ..context.contracts import ref
        return tuple((c.name, node, ref("node", c.name, node)) for c in self._controllers for node in c.nodes)

    def _now(self):
        return datetime.fromtimestamp(self._clock(), timezone.utc)

    def _operators(self):
        from ..goal_lifecycle.operator_intake import Operator
        scopes = frozenset((self._settings.environment.name, resource) for _, _, resource in self._nodes())
        found = []
        for at, one in enumerate(self._settings.operators):
            digest = one.token_sha256
            if digest is None:
                token = secret(f"operators[{at}]", file=one.token_file, variable=one.token_env, env=self._env)
                if not _TOKEN.fullmatch(token):
                    raise Invalid(f"operators[{at}]", "a token needs 32 to 256 characters")
                digest = hashlib.sha256(token.encode()).hexdigest()
            found.append(Operator(one.name, digest, scopes))
        if len({o.token_sha256 for o in found}) != len(found):
            raise Invalid("operators", "two operators have the same token")
        return tuple(found)

    def _goals(self):
        from ..goal_lifecycle.goals import GoalBook
        assigned = {}
        if self._settings.operators:
            from ..goal_lifecycle.operator_intake import assignments
            self._found = self._operators()
            assigned = assignments(self._found)
        directory = self._settings.persistence.goals
        if directory is None:
            return GoalBook(self._now, assigned)
        from ..goal_lifecycle.storage import FileStore, PersistentGoalBook
        return PersistentGoalBook(self._now, assigned, FileStore(directory))

    def _tools(self, context):
        from ..context.tool_executor import McpToolExecutor
        from ..context.tools import ToolCatalogue
        chosen = self._stages.tools
        return McpToolExecutor(ToolCatalogue(context, self._controllers, chosen), chosen, clock=self._clock)

    def _intake(self, goals, context, models=None, tools=None, memory=None):
        from ..context.overview import ContextOverview
        from ..goal_lifecycle.operator_intake import OperatorIntake
        desk = self._desk(context, models) if self._stages.intent.enabled else None
        intake = OperatorIntake(goals, self._found, self._now, log=self._log, intent=desk, tools=tools)
        intake.offer("context", ContextOverview(context).answer)
        if memory:
            from ..retrieval.experience import MemoryDesk
            desk = MemoryDesk(memory.experience)
            for action in ("note", "notes", "forget"):
                intake.offer(action, getattr(desk, action))
        return intake

    def _memory(self):
        """Open what is remembered, and add the notes of the file."""
        from ..retrieval.experience import NAMESPACE, ExperienceMemory, Recollection, Refused
        chosen, directory, store = self._stages.memory, self._settings.persistence.memory, None
        if directory:
            from ..context.storage import FileContextStore
            store = FileContextStore(directory, name="memory.json", namespace=NAMESPACE)
        elif chosen.backend in self._extensions.memory:
            store = self._extensions.memory[chosen.backend](chosen)
        memory = ExperienceMemory(self._place, store, clock=self._clock, entries=chosen.entries, lifetime=chosen.lifetime)
        places = {node: resource for _, node, resource in self._nodes()}
        for at, note in enumerate(chosen.notes):
            for resource in [places[node] for node in note.nodes] or [None]:
                try:
                    memory.put(note.name, note.version, "note", note.text, note.origin, resource=resource, until=note.until)
                except Refused:
                    raise Invalid(f"stages.memory.notes[{at}].version", "was stored with another text, so it needs a new version") from None
        return Recollection(memory, log=self._log, clock=self._clock)

    def _journal(self):
        from ..goal_lifecycle.storage import FileStore
        from ..retrieval.journal import NAMESPACE, Journal
        from .feedback import Feedback
        directory = self._settings.persistence.journal
        return Feedback(Journal(FileStore(directory, name="journal.json", namespace=NAMESPACE), clock=self._clock), clock=self._clock)

    def _desk(self, context, models):
        from ..goal_lifecycle.intent import Defaults, DeterministicIntent, IntentDesk, ManualIntent
        intent, goals = self._stages.intent, self._settings.goals
        if intent.mode == "llm":
            from ..reasoning.intent import ModelIntent
            translator = ModelIntent(models.stage("intent", intent.model))
        else:
            translator = {"deterministic": DeterministicIntent, "manual": ManualIntent}[intent.mode]()
        return IntentDesk(
            translator, lambda operator: self._offered(context, operator),
            Defaults(goals.priority, goals.budget, ceil(self._settings.review.freshness), goals.lifetime),
            automatic=intent.activation == "automatic")

    def _offered(self, context, operator):
        """Return the nodes that this operator may name, with the apps and values that are known there now."""
        from ..goal_lifecycle.intent import Place
        found, known = context.snapshot(partial=True), {}
        for row in found.memberships if found else ():
            known.setdefault((row.controller, row.node), {})[row.app] = []
        for row in found.measurements if found else ():
            known[row.controller, row.node][row.app].append(row.name)
        return [Place(resource, controller, node, tuple(
                    (app, tuple(names)) for app, names in sorted(known.get((controller, node), {}).items())))
                for controller, node, resource in self._nodes()
                if (self._settings.environment.name, resource) in operator.scopes]

    def _context(self):
        from ..context.registry import DiscoveryRegistry, controller_discovery
        from ..context.service import Limits, NetworkContextService
        limits, (kind, name) = self._settings.context, self._place
        make = controller_discovery({c.origin for c in self._controllers})
        sources = DiscoveryRegistry({"controller": make}).configure([{"type": "controller", "options": {
            "name": c.name, "origin": c.origin, "nodes": list(c.nodes), "environment_type": kind, "environment_id": name,
            "timeout": min(limits.wait, 10), "lifetime": min(max(60, 3 * limits.every), 3600)}}
            for c in self._controllers], self._clock)
        history = None
        if limits.history:
            from ..context.memory import ContextMemory
            from ..context.storage import open_store
            directory = self._settings.persistence.context
            history = ContextMemory(self._place, directory and open_store(directory), clock=self._clock,
                                    revisions=limits.history, keep=limits.keep)
        return NetworkContextService(
            sources, self._meanings(), memory=history, environment=self._place, clock=self._clock, log=self._log,
            limits=Limits(attempts=limits.attempts, wait=limits.wait, every=limits.every,
                          retry=min(2, limits.every), most=max(300, limits.every), remember=limits.freshness))

    def _meanings(self):
        from ..context.scope import ScopeCatalogue
        return ScopeCatalogue(self._controllers, self._place, DOMAIN, int(self._clock()) - 60)

    def _readings(self, context):
        from ..context.readings import DiscoveredReadings, rules
        return DiscoveredReadings(context, [rule for c in self._controllers for rule in rules(c)], clock=self._clock)

    def _evidence(self, context, readings):
        from ..context.inventory import InventorySource
        from ..observation.collector import Collector
        listed = tuple(InventorySource(context, c.name, c.nodes, max_age=self._settings.review.freshness, clock=self._clock)
                       for c in self._controllers if c.nodes)
        if readings.rules:
            from ..observation.rest import rest_sources
            listed += readings.sources(self._controllers, rest_sources({c.origin for c in self._controllers}))
        return Collector(*self._place, listed, self._clock)

    def _policies(self):
        """Return when a goal is reviewed, and which one comes first."""
        from ..context.inventory import LISTED
        from ..reasoning.policies import MAX_AGE, AtLeast, Change, GoalBudget, HighestPriority, LongestWaiting, OnRequest, Period, Policies, Reserve
        review = self._settings.review
        if review.trigger == "period":
            trigger = Period(every=review.interval, tolerant=True)
        elif review.trigger == "request":
            trigger = OnRequest()
        else:    # a number that is not listed never triggers, and any change of a state does
            trigger = Change(low=NEVER / 2, high=NEVER, tolerant=True, debounce=min(review.interval, MAX_AGE),
                                   metrics={c.name: {"low": c.low, "high": c.high} for c in review.changes})
        return Policies(
            AtLeast(count=1, required=(LISTED,)), trigger,
            LongestWaiting() if review.order == "longest-waiting" else HighestPriority(),
            Reserve(**asdict(review.reserve)) if review.reserve.reviews else GoalBudget())

    def _models(self):
        from ..reasoning.providers.router import ModelRouter
        router = ModelRouter(self._settings, env=self._env)
        for name in self._stages.enabled:    # a wrong key or address must show before anything starts
            if self._uses_model(name):
                router.stage(name, getattr(self._stages, name).model)
        return router

    def _reasoning(self, goals, models, tools, memory, predictions, skills, evaluation):
        """Return the reasoning options and a function that adds the model to the known providers."""
        chosen = self._stages.reasoner
        if chosen.mode != "llm":
            return {"provider": {"name": "deterministic"}, "budget": {"symbolic": 64 * self._settings.budgets.reviews}}, None
        from ..reasoning.providers.router import GUIDES, MEMORY, OUTCOMES, SIMULATIONS
        found, name = models.stage("reasoner", chosen.model), f"model-{chosen.model}"
        if memory and found.goal_text:
            found.client.remember("memory", MEMORY, lambda request: memory.tell(goals.inspect(request.view.goal).goal))
        if predictions:
            found.client.remember("simulations", SIMULATIONS, lambda request: predictions.tell(request.view.goal))
        if skills:
            found.client.remember("guides", GUIDES, lambda request: skills.tell(request.view.goal))
        if evaluation:
            found.client.remember("outcomes", OUTCOMES, lambda request: evaluation.tell(request.view.goal))
        provider, timeout, allowance = found.client, found.model.timeout, asdict(found.allowance)
        if tools is not None:
            from ..reasoning.providers.tool_provider import ToolProvider
            limits, mode = self._stages.tools, self._stages.tools.mode
            # One review is many questions here. They share its time, and it may spend for all of them.
            timeout = min(60, max(timeout, 0.95 * self._settings.review.timeout - WAIT))
            most = ToolProvider.questions(limits, mode)
            provider = ToolProvider(found.client, tools, limits, found.allowance, mode=mode, subject=self._subject(goals),
                                    answer=found.model.timeout, seconds=timeout)
            allowance |= {key: most * allowance[key] for key in ("input_tokens", "output_tokens", "cost_micros")}

        def add(registry):
            registry.register(name, lambda: provider)
            registry.session = partial(registry.session, meter=found.meter)

        options = {"provider": {"name": name}, "timeout": timeout, "allowance": allowance}
        return options | ({"fallback": {"name": "deterministic"}} if chosen.fallback != "none" else {}), add

    def _subject(self, goals):
        """Return a function that finds the controller and node of a request while its goal stands."""
        places = {resource: (controller, node) for controller, node, resource in self._nodes()}

        def subject(request):
            now = goals.inspect(request.view.goal)
            stands = now.revision == request.view.revision and not now.terminal_reason
            return places.get(now.goal.resource_id) if stands else None
        return subject

    def _reasoner(self, goals, context, readings, evidence, models=None, tools=None, memory=None, predictions=None, skills=None, correlation=None, evaluation=None):
        from ..context.builder import ContextBuilder, ViewPolicy
        from ..context.consultation import Limits
        from .context_reviews import ContextReviews
        review = self._settings.review
        reasoning, providers = self._reasoning(goals, models, tools, memory, predictions, skills, evaluation)
        kinds = tuple(sorted({r.kind for c in self._controllers for r in c.relations}))
        size = {"max_bytes": MAX_VIEW, "names": True, "texts": True, "relations": kinds}
        parts = {
            "views": ContextBuilder(ViewPolicy(**size), ViewPolicy(domains=(DOMAIN,), **size)), "correlator": correlation and correlation.correlator,
            "policies": correlation.policies if correlation else (), "selector": None, "skills": {}, "partial": True, "request": tuple(rule.source_id for rule in readings.rules), "actions": (),
            "changed": self._policies().trigger.watch().changed,
            "reasoning": reasoning}
        return ContextReviews(
            parts, goals, context, readings, evidence, every=1,
            limits=Limits(seconds=0.95 * review.timeout), options={"wait": WAIT, "providers": providers, "prepare": skills and skills.prepare} | ({"records": tools.taken} if tools else {}),
            clock=self._clock)

    def _assurance(self, models=None):
        """Return whoever reviews: another process, or a reviewer in this one."""
        chosen = self._stages.assurance
        if chosen.socket:
            from .decisions import SocketAssurance
            return SocketAssurance(chosen.socket)
        from .reviewers import ModelReviewer, RuleReviewer
        if chosen.mode == "deterministic":
            return RuleReviewer(chosen.rules)
        model = models.stage("assurance", chosen.model)
        judged = {getattr(self._stages, name).model for name in ("reasoner", "planning") if self._uses_model(name)}
        same = {(m.endpoint, m.model) for m in map(self._settings.model, judged)}
        return ModelReviewer(model, same_model=(model.model.endpoint, model.model.model) in same)

    def _review_stage(self, goals, evidence, reviewer, signed):
        """Return the stage that has a decision record reviewed. The facts come from the stores."""
        from .decisions import AssuranceStage, DecisionDesk
        chosen = self._stages.assurance
        seconds = max(chosen.timeout, self._settings.model(chosen.model).timeout + 1) if self._uses_model("assurance") else chosen.timeout
        options = {"seconds": seconds + 1, "mark": chosen.refusal == "mark"}
        if chosen.socket:
            return AssuranceStage(DecisionDesk(goals, evidence, reviewer, clock=self._clock, timeout=seconds, tolerant=True), chosen.mode, **options)
        from .reviewers import About, ManualAssuranceStage, Nobody
        desk = DecisionDesk(goals, evidence, Nobody(), clock=self._clock, timeout=seconds, tolerant=True)
        if chosen.mode == "manual":
            return ManualAssuranceStage(desk, signed("verdict", words=("admit", "deny", "abstain")), **options)
        return AssuranceStage(desk, chosen.mode, about=lambda turn: About(reviewer, turn), details=reviewer.details, **options)

    def _governance(self, signed):
        from .governance import ManualGovernance, PolicyGovernance
        chosen = self._stages.governance
        if chosen.mode == "deterministic":
            return PolicyGovernance(chosen.policies, clock=self._clock)
        return ManualGovernance(signed("approve", "reject"))

    def _execution(self, evaluation):
        from ..goal_lifecycle.storage import FileStore
        from .execution import NAMESPACE, ExecutionBook
        chosen = self._stages.execution
        store = FileStore(self._settings.persistence.execution, name="execution.json", namespace=NAMESPACE)
        return ExecutionBook(self._place, store, evaluation.book.find, per_hour=chosen.per_hour, failures=chosen.stop_after_failures, clock=self._clock)

    def _handover(self, goals, evidence):
        from ..context.inventory import LISTED
        from ..observation.collector import Need
        from .decisions import DecisionDesk
        from .handover import GuardDesk
        from .reviewers import Nobody
        chosen = self._stages.execution
        return GuardDesk(goals, evidence, DecisionDesk(goals, evidence, Nobody(), clock=self._clock, tolerant=True), self._wanted(LISTED, Need),
                         {(one.operation, one.node): one.name for one in chosen.actions}, path=chosen.socket, clock=self._clock)

    def _executing(self, execution, desk, evaluation, units, operators, again):
        """Return the stage that carries out a suggestion, or that hands it over."""
        if not self._direct:
            from .handover import GuardStage
            execution.join(desk)
            return GuardStage(execution, units)
        from .execution import DirectExecution
        stage = DirectExecution(execution, desk, evaluation, units, {c.name: c.origin for c in self._controllers},
                                timeout=self._stages.execution.timeout, commands=self._stages.execution.commands, clock=self._clock, log=self._log, again=again)
        for action in ("stop", "resume", "executions"):
            operators.offer(action, getattr(stage, action))
        return stage

    def _wanted(self, listed, need):
        """Return what a goal at each node looks at: the listing, and every described metric."""
        metrics = {c.name: tuple(need(m.label) for m in c.metrics) for c in self._controllers}
        return {resource: (need(listed), *metrics[name]) for name, _, resource in self._nodes()}

    def _cycle(self, goals, context, evidence, operators, reasoner, models, memory, predictions, assurance, before, evaluation, execution, wake, again):
        """Return the stages that follow a judgement. Only the enabled ones are built."""
        from .cycle import Cycle, Ending
        review, stages, more, desk = self._settings.review, [], {}, None
        units = {m.label: m.unit for c in self._controllers for m in c.metrics}
        if self._stages.planning.enabled:
            desk = self._candidates(goals, context)
            stages.append(self._planning(desk, operators, models, wake))
        if predictions:
            stages.append(self._twin(desk, predictions, units, operators, models, wake))
            more["simulated"] = predictions.about

        def signed(*actions, words=()):
            """Return the answers of operators to suggestions, given with these actions."""
            from .signatures import Signatures
            found = Signatures(desk.hand_in, wake)
            for action in actions:
                operators.offer(action, found.action(None if words else _WORDS[action], words))
            return found
        if self._stages.assurance.enabled:
            stages.append(self._review_stage(goals, evidence, assurance, signed))
        if self._stages.governance.enabled:
            stages.append(self._governance(signed))
        if execution:
            stages.append(self._executing(execution, desk, evaluation, units, operators, again))
        if evaluation:
            from .evaluation import EvaluationStage
            stages.append(EvaluationStage(evaluation, units))
            more["trials"] = evaluation.about
        return Cycle(goals, stages, Ending(units, review.steady if review.achieved == "stop" else None, review.repeats),
                     mode=self._stages.reasoner.mode, answer=reasoner.answer,
                     recall=memory.tell if memory else lambda goal: [], desk=desk, before=before, **more)

    def _candidates(self, goals, context):
        from ..reasoning.candidates import CandidateDesk
        places = {resource: (controller, node) for controller, node, resource in self._nodes()}
        return CandidateDesk(goals, context, self._stages.planning.operations, places, clock=self._clock)

    def _predictions(self, goals):
        from ..twin_adapter.evaluation import Predictions
        return Predictions(goals, clock=self._clock)

    def _twin(self, desk, predictions, units, operators, models, wake):
        from ..twin_adapter.evaluation import (CandidateSimulation, Evaluator, ManualTwinStage, ModelComparison,
                                               PlainComparison, TwinDesk, TwinStage)
        from ..twin_adapter.simulation import TWINS, read_profile
        chosen, twins = self._stages.twin, []
        for one in chosen.twins:
            profile = read_profile(one.profile.value)
            reach = (self._extensions.twin[one.adapter](one) if one.adapter in self._extensions.twin
                     else TWINS[one.adapter](profile, **({"path": one.socket} if one.socket else {})))
            twins.append(CandidateSimulation(profile, reach, from_suggestion=one.from_suggestion.value, operations=one.operations))
        evaluator = Evaluator(twins, desk, units, timeout=chosen.timeout, clock=self._clock)
        if chosen.mode == "manual":
            stage = ManualTwinStage(evaluator, predictions, needed=chosen.needed)
        else:
            way = ModelComparison(models.stage("twin", chosen.model)) if chosen.mode == "llm" else PlainComparison()
            stage = TwinStage(evaluator, predictions, way, needed=chosen.needed)
        asked = TwinDesk(evaluator, predictions, stage, desk.hand_in, wake)
        for action in ("simulations", *(("simulate", "compare") if chosen.mode == "manual" else ())):
            operators.offer(action, getattr(asked, action))
        return stage

    def _planning(self, desk, operators, models, wake):
        from ..reasoning.planning import ManualPlanning, ModelPlanning, Planning, RulePlanning, Suggestions
        chosen = self._stages.planning
        strategy = (ModelPlanning(models.stage("planning", chosen.model), direct=self._direct) if chosen.mode == "llm"
                    else {"deterministic": RulePlanning, "manual": ManualPlanning}[chosen.mode]())
        asked = Suggestions(desk, wake)
        operators.offer("suggest", asked.suggest)
        operators.offer("suggestions", asked.suggestions)
        return Planning(desk, strategy)

    def _skills(self, goals, models=None):
        from asyncio import to_thread
        from ..reasoning.guidance import EverySkill, Guidance, ModelChoice, PersonChoice, TextShelf
        chosen = self._stages.skills
        shelf = TextShelf(chosen.skills) if chosen.source == "file" else self._extensions.skills[chosen.source](chosen)
        choice = (ModelChoice(models.stage("skills", chosen.model)) if chosen.mode == "llm"
                  else {"deterministic": EverySkill, "manual": PersonChoice}[chosen.mode]())
        places = {resource: (controller, node) for controller, node, resource in self._nodes()}
        return Guidance(goals, shelf, chosen.skills, choice, places=places, most=chosen.most,
                        seconds=max(1, time_to_choose(self._settings)), run=to_thread, clock=self._clock)

    def _evaluation(self, goals, context, evidence, models=None, memory=None):
        from ..retrieval.outcomes import NAMESPACE, OutcomeBook
        from .evaluation import ByModel, ByPerson, Evaluation, Measured
        chosen, directory, store, learning = self._stages.evaluation, self._settings.persistence.outcomes, None, None
        if directory:
            from ..goal_lifecycle.storage import FileStore
            store = FileStore(directory, name="outcomes.json", namespace=NAMESPACE)
        if memory:
            from ..retrieval.learning import Learning, Lessons
            name = self._stages.learning.strategy
            strategy = Lessons() if name == "lessons" else self._extensions.learning[name](self._stages.learning)
            learning = Learning(strategy, memory.experience, log=self._log, clock=self._clock)
        judge = ByModel(models.stage("evaluation", chosen.model)) if chosen.mode == "llm" else {"deterministic": Measured, "manual": ByPerson}[chosen.mode]()
        return Evaluation(OutcomeBook(self._place, store, window=chosen.window, clock=self._clock), goals, context, evidence, judge,
                          environment=self._place, setup=self._chosen(), learning=learning, log=self._log, clock=self._clock)

    def _correlation(self, goals, context, evidence):
        from ..context.comparisons import Comparisons
        from ..context.correlation import Correlator
        chosen = self._stages.correlation
        return Comparisons(Correlator.read(chosen.document), tuple(row["name"] for row in chosen.policies.value),
                           goals, context, evidence, clock=self._clock)

    def _loop(self, goals, context, evidence, operators, reasoner, models=None, assurance=None, memory=None, predictions=None, skills=None,
              correlation=None, evaluation=None, journal=None, execution=None):
        from ..context.inventory import LISTED
        from ..goal_lifecycle.operator_intake import Refused
        from ..observation.collector import Need
        from .coordinator import Coordinator, Limits
        review, loop = self._settings.review, None

        def wake(view):
            if view.goal.state != "active" or view.terminal_reason or not loop.wake(view):
                raise Refused("not-active")

        async def again(operator, request, mine):
            if request.keys() != {"action", "goal"}:
                raise ValueError("invalid request")
            wake(mine(request["goal"]))
            return {"state": "review soon"}

        operators.offer("review", again)
        if skills:
            operators.offer("skills", skills.listed)
            if skills.mode == "manual":
                operators.offer("use", skills.use(wake))
        if evaluation:
            evaluation.join(lambda view: loop.wake(view))
            for action in ("applied", "outcomes", "evaluate", *(() if self._direct else ("stop",))):    # the execution stage has a stop of its own
                operators.offer(action, getattr(evaluation, action))
            if evaluation.learning:
                operators.offer("proposals", evaluation.learning.proposals)
                operators.offer("rule", evaluation.learning.rule)
        before = tuple(one for one in (correlation, skills) if one)
        loop = Coordinator(
            goals, evidence, reasoner, self._wanted(LISTED, Need),
            policies=self._policies(), clock=self._clock, log=self._log, observer=reasoner,
            cycle=self._cycle(goals, context, evidence, operators, reasoner, models, memory, predictions, assurance, before, evaluation, execution, wake, lambda: loop.again()), journal=journal,
            limits=Limits(timeout=review.timeout, retry=review.retry, retries=review.retries,
                          reviews=self._settings.budgets.reviews))
        return loop
