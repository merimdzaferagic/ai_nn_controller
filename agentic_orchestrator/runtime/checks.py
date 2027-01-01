"""Checks that the parts of a configuration fit together, before anything is built.

The settings check every value alone. Here a mistake is what cannot work with the rest of the file.
"""

import hashlib

from ..config.fields import Invalid
from ..config.model import MODES

WAIT = 2    # seconds for a newer network context before a question
# A stage works only with these other ones.
_NEEDS = {name: ("reasoner",) for name in (
    "planning", "twin", "assurance", "governance", "memory", "skills", "correlation", "evaluation")}
_NEEDS |= {"learning": ("evaluation", "memory"), "execution": ("reasoner", "planning")}
# With one of these a goal can become part of a decision about an action.
_MORE_THAN_WATCHING = "planning", "twin", "assurance", "governance", "execution"
# The ways that exist for each stage. An empty one has no choice.
_READY = {
    "intent": MODES, "tools": MODES, "reasoner": ("deterministic", "llm"), "planning": MODES, "twin": MODES, "assurance": MODES,
    "governance": ("deterministic", "manual"), "execution": ("direct", "guard"), "skills": MODES, "correlation": (), "memory": (), "evaluation": MODES, "learning": ()}


def uses_model(stages, name):
    """Say whether this stage is on and asks a model of its own."""
    chosen = getattr(stages, name)
    return chosen.enabled and getattr(chosen, "mode", None) == "llm" and hasattr(chosen, "model")


def time_to_choose(settings):
    """Return the seconds of a review that are left for the skills, so that its own question still has its time."""
    asked = uses_model(settings.stages, "reasoner")
    return settings.review.timeout - WAIT - (settings.model(settings.stages.reasoner.model).timeout if asked else 0)


class Checks:
    """run() raises Invalid for the first thing that cannot work."""

    def __init__(self, settings, controllers, extensions):
        self._settings, self._stages, self._extensions = settings, settings.stages, extensions
        self._controllers = controllers    # the enabled ones
        self._metrics = {m.label for c in controllers for m in c.metrics}
        self._nodes = {node for c in controllers for node in c.nodes}

    def _uses_model(self, name):
        return uses_model(self._stages, name)

    def run(self):
        settings, on = self._settings, self._stages.enabled
        if self._stages.intent.enabled:
            self._check_intent()
        if self._stages.tools.enabled:
            self._check_tools()
        if self._stages.planning.enabled:
            self._check_planning()
        for stage in on:
            for need in _NEEDS.get(stage, ()):
                if need not in on:
                    raise Invalid(f"stages.{stage}.enabled", f"needs stages.{need}")
        if self._stages.twin.enabled:
            self._check_twin()
        if self._stages.assurance.enabled:
            self._check_assurance()
        if self._stages.governance.enabled:
            self._check_governance()
        if self._stages.execution.enabled:
            self._check_execution()
        if self._stages.skills.enabled:
            self._check_skills()
        if self._stages.correlation.enabled:
            self._check_correlation()
        if self._stages.evaluation.enabled:
            self._check_evaluation()
        if self._stages.learning.enabled and self._stages.learning.strategy not in ("lessons", *self._extensions.learning):
            raise Invalid("stages.learning.strategy", "no such strategy")
        if not {c.name for c in settings.review.changes} <= self._metrics:
            raise Invalid("review.changes", "names a metric that no controller describes")
        for stage in on:
            for given, what in ((self._controllers, "at least one enabled controller"),
                                (settings.operators, "at least one operator")):
                if not given:
                    raise Invalid(f"stages.{stage}.enabled", f"needs {what}")
            mode = getattr(getattr(self._stages, stage), "mode", None)
            if stage not in _READY or mode is not None and mode not in _READY[stage]:
                raise Invalid(f"stages.{stage}.{'enabled' if mode is None else 'mode'}", "this way is not available")
        self._check_stores()
        if settings.operators and not self._controllers:
            raise Invalid("operators", "need at least one enabled controller")
        if self._stages.reasoner.enabled and settings.review.freshness <= settings.context.every:
            raise Invalid("review.freshness", "must be longer than context.every")
        if self._uses_model("reasoner"):
            least = settings.model(self._stages.reasoner.model).timeout + WAIT
            if settings.review.timeout <= least:
                raise Invalid("review.timeout", f"must be longer than {least:g}, the time for one answer of the model")
        if self._uses_model("skills") and time_to_choose(settings) < 1:
            raise Invalid("review.timeout", "leaves less than a second to choose skills. Make it longer, or the timeout of the model shorter")

    def _check_tools(self):
        """An operator can use tools without a reasoner. The other ways are part of its answer."""
        mode, reasoner = self._stages.tools.mode, self._stages.reasoner
        if mode == "manual":
            return
        if not reasoner.enabled:
            raise Invalid("stages.tools.enabled", "needs stages.reasoner")
        if not self._uses_model("reasoner"):
            raise Invalid("stages.tools.mode", "needs stages.reasoner.mode: llm")
        if mode == "llm" and not self._settings.model(reasoner.model).tool_calls:
            raise Invalid("stages.tools.mode", "llm needs a model with tool_calls: true")

    def _check_stores(self):
        """A directory that nothing would use is a mistake, and so is a missing one."""
        kept, memory = self._settings.persistence, self._stages.memory
        if kept.context and not (self._controllers and self._settings.context.history):
            raise Invalid("persistence.context", "needs a controller and context.history above 0")
        if kept.journal and not self._stages.reasoner.enabled:
            raise Invalid("persistence.journal", "needs stages.reasoner")
        if kept.outcomes and not self._stages.evaluation.enabled:
            raise Invalid("persistence.outcomes", "needs stages.evaluation")
        if kept.execution and not (self._stages.execution.enabled and self._stages.execution.mode == "direct"):
            raise Invalid("persistence.execution", "needs stages.execution with mode: direct")
        if memory.enabled and memory.backend not in ("memory", "file", *self._extensions.memory):
            raise Invalid("stages.memory.backend", "no such backend")
        if bool(kept.memory) is not (memory.enabled and memory.backend == "file"):
            raise Invalid("persistence.memory", "needed for stages.memory with backend: file, and only for it")
        for at, note in enumerate(memory.notes if memory.enabled else ()):
            if not set(note.nodes) <= self._nodes:
                raise Invalid(f"stages.memory.notes[{at}].nodes", "names a node that is not in scope")

    def _check_planning(self):
        """Every entry must be about something in scope that is described."""
        planning = self._stages.planning
        if not planning.operations:
            raise Invalid("stages.planning.operations", "needs at least one operation")
        for at, entry in enumerate(planning.operations):
            where = f"stages.planning.operations[{at}]"
            rows = [c for c in self._controllers if entry.controller in (None, c.name)]
            if not rows:
                raise Invalid(f"{where}.controller", "no such enabled controller")
            if not set(entry.nodes) <= {node for c in rows for node in c.nodes}:
                raise Invalid(f"{where}.nodes", "names a node that is not in scope")
            known = {m.label for c in rows for m in c.metrics}
            words = {m.label for c in rows for m in c.metrics if m.type not in ("number", "integer")}
            for name in ("when", "expect"):
                named = {item.metric for item in getattr(entry, name)}
                if not named <= known:
                    raise Invalid(f"{where}.{name}", "names a metric that no controller describes")
                if named & words:
                    raise Invalid(f"{where}.{name}", "names a metric without numbers")

    def _check_twin(self):
        chosen = self._stages.twin
        if not self._stages.planning.enabled:
            raise Invalid("stages.twin.enabled", "needs stages.planning")
        if not chosen.twins:
            raise Invalid("stages.twin.twins", "needs at least one twin")
        for at, one in enumerate(chosen.twins):
            where = f"stages.twin.twins[{at}]"
            if one.adapter not in ("mock", "socket", *self._extensions.twin):
                raise Invalid(f"{where}.adapter", "no such adapter")
            if (one.socket is not None) is not (one.adapter == "socket"):
                raise Invalid(f"{where}.socket", "needed for adapter: socket, and only for it")
            from ..twin_adapter.simulation import read_profile
            try:
                profile = read_profile(one.profile.value)
            except ValueError:
                raise Invalid(f"{where}.profile", "is not a complete profile of a twin") from None
            given = one.from_suggestion.value
            if not given or not given.keys() <= profile.inputs.keys() or not all(type(v) is str for v in given.values()):
                raise Invalid(f"{where}.from_suggestion", "must map at least one input of the profile to an input of the operation")

    def _check_assurance(self):
        chosen = self._stages.assurance
        if chosen.mode != "deterministic":
            for name in ("socket", "rules"):
                if getattr(chosen, name):
                    raise Invalid(f"stages.assurance.{name}", "is only for mode: deterministic")
        elif bool(chosen.socket) is bool(chosen.rules):
            raise Invalid("stages.assurance.rules", "mode: deterministic needs either rules or a socket")
        if chosen.mode == "manual" and not self._stages.planning.enabled:
            raise Invalid("stages.assurance.mode", "manual needs stages.planning, because a person reviews suggestions")
        for at, rule in enumerate(chosen.rules):
            if not {limit.name for limit in rule.limits} <= self._metrics:
                raise Invalid(f"stages.assurance.rules[{at}].limits", "names a metric that no controller describes")

    def _check_governance(self):
        chosen = self._stages.governance
        if not self._stages.planning.enabled:
            raise Invalid("stages.governance.enabled", "needs stages.planning")
        if chosen.mode == "manual" and chosen.policies:
            raise Invalid("stages.governance.policies", "is only for mode: deterministic")

    def _check_execution(self):
        """Without later readings or a record that survives a restart, the service must not act."""
        chosen, kept, where = self._stages.execution, self._settings.persistence, "stages.execution"
        if chosen.mode == "direct":
            if not self._stages.evaluation.enabled:
                raise Invalid(f"{where}.mode", "direct needs stages.evaluation, because later readings say whether it may go on")
            for name in ("execution", "outcomes"):
                if getattr(kept, name) is None:
                    raise Invalid(f"persistence.{name}", "needed for stages.execution with mode: direct, so that a restart repeats nothing")
            for name in ("socket", "actions"):
                if getattr(chosen, name):
                    raise Invalid(f"{where}.{name}", "is only for mode: guard")
            return
        if chosen.commands:
            raise Invalid(f"{where}.commands", "is only for mode: direct")
        if chosen.socket is None or len(chosen.socket.encode()) > 100:
            raise Invalid(f"{where}.socket", "needed for mode: guard, with at most 100 bytes")
        if not chosen.actions:
            raise Invalid(f"{where}.actions", "needs the name of at least one action of the guard")
        listed = {f"{o.app}_{o.operation}": o for o in self._stages.planning.operations}
        for at, one in enumerate(chosen.actions):
            if one.operation not in listed:
                raise Invalid(f"{where}.actions[{at}].operation", "is not in stages.planning.operations")
            if one.node not in (listed[one.operation].nodes or self._nodes):
                raise Invalid(f"{where}.actions[{at}].node", "is not a node of this operation")
            if not listed[one.operation].expect:
                raise Invalid(f"{where}.actions[{at}].operation", "needs expect, because the guard looks at a reading afterwards")

    def _check_evaluation(self):
        planning = self._stages.planning
        if not planning.enabled:
            raise Invalid("stages.evaluation.enabled", "needs stages.planning")
        for at, entry in enumerate(planning.operations if self._stages.evaluation.mode != "manual" else ()):
            if not entry.expect:
                raise Invalid(f"stages.planning.operations[{at}].expect", "needed for stages.evaluation, unless a person judges")

    def _check_skills(self):
        chosen = self._stages.skills
        if chosen.source != "file" and chosen.source not in self._extensions.skills:
            raise Invalid("stages.skills.source", "no such source")
        if not chosen.skills:
            raise Invalid("stages.skills.skills", "needs at least one skill")
        for at, one in enumerate(chosen.skills):
            where = f"stages.skills.skills[{at}]"
            if not set(one.nodes) <= self._nodes:
                raise Invalid(f"{where}.nodes", "names a node that is not in scope")
            if not set(one.metrics) <= self._metrics:
                raise Invalid(f"{where}.metrics", "names a metric that no controller describes")
            if (one.text is not None) is not (chosen.source == "file"):
                raise Invalid(f"{where}.text", "needed for source: file, and only for it")
            if one.digest is None and one.text is None:
                raise Invalid(f"{where}.digest", "needed for this source")
            if None not in (one.text, one.digest) and hashlib.sha256(one.text.encode()).hexdigest() != one.digest:
                raise Invalid(f"{where}.digest", "belongs to another text")

    def _check_correlation(self):
        from ..context.correlation import Correlator
        chosen, where = self._stages.correlation, "stages.correlation.policies"
        rows = chosen.policies.value
        if not rows:
            raise Invalid(where, "needs at least one policy")
        try:
            Correlator.read(chosen.document)
        except ValueError:
            raise Invalid(where, "are not complete policies with known units") from None
        if not {term["metric"] for row in rows for term in row["terms"]} <= self._metrics:
            raise Invalid(where, "names a metric that no controller describes")
        kinds = {r.kind for c in self._controllers for r in c.relations}
        if not {term.get("relation") for row in rows for term in row["terms"]} - {None} <= kinds:
            raise Invalid(where, "names a relation that no controller has")

    def _check_intent(self):
        intent = self._stages.intent
        if intent.activation == "automatic":
            for name in _MORE_THAN_WATCHING:
                if getattr(self._stages, name).enabled:
                    raise Invalid("stages.intent.activation", f"automatic is only for observation, without stages.{name}")
        if self._uses_model("intent") and not self._settings.model(intent.model).goal_text:
            raise Invalid("stages.intent.model", "this model has goal_text: false, so it cannot read a request")
