# The images of the DUMMY context example. Build them from the agentic_orchestrator directory.
# Every file gets its own mode, so the modes of your checkout do not matter.
FROM python:3.11-slim AS model
COPY --chmod=0444 context_example/model.py /model.py
USER 10001:10001
ENTRYPOINT ["python", "-I", "-S", "/model.py"]

# From here to the next comment about the example this is ../Dockerfile, line by line. A test
# compares them. Building on the finished image instead needs a newer Compose than the guide asks for.
FROM python:3.11-slim

COPY --chmod=0444 main.py /main.py
COPY --chmod=0444 goal_lifecycle/__init__.py goal_lifecycle/goals.py goal_lifecycle/intent.py goal_lifecycle/conditions.py goal_lifecycle/storage.py goal_lifecycle/operator_intake.py goal_lifecycle/goal_client.py /agentic_orchestrator/goal_lifecycle/
COPY --chmod=0444 observation/__init__.py observation/evidence.py observation/intake.py observation/inspection.py observation/mcp.py observation/metrics.py observation/metric_ledger.py observation/sources.py observation/rest.py observation/mcp_source.py observation/transport.py observation/collector.py /agentic_orchestrator/observation/
COPY --chmod=0444 retrieval/__init__.py retrieval/memory.py retrieval/journal.py retrieval/experience.py retrieval/outcomes.py retrieval/learning.py /agentic_orchestrator/retrieval/
COPY --chmod=0444 reasoning/__init__.py reasoning/scheduler.py reasoning/policies.py reasoning/planner.py reasoning/context.py reasoning/context_contract.py reasoning/context_reasoner.py reasoning/contract.py reasoning/intent.py reasoning/candidates.py reasoning/planning.py reasoning/reasoner.py reasoning/consult.py reasoning/guidance.py /agentic_orchestrator/reasoning/
COPY --chmod=0444 reasoning/providers/__init__.py reasoning/providers/configuration.py reasoning/providers/chat_completions.py reasoning/providers/context_provider.py reasoning/providers/router.py reasoning/providers/tunnel.py reasoning/providers/tool_provider.py /agentic_orchestrator/reasoning/providers/
COPY --chmod=0444 workflows/__init__.py workflows/skills.py workflows/dummy_skill.py /agentic_orchestrator/workflows/
COPY --chmod=0444 twin_adapter/__init__.py twin_adapter/twin.py twin_adapter/simulation.py twin_adapter/evaluation.py /agentic_orchestrator/twin_adapter/
COPY --chmod=0444 context/__init__.py context/action_handoff.py context/action_planning.py context/bindings.py context/comparisons.py context/builder.py context/consultation.py context/contracts.py context/correlation.py context/discovery.py context/feedback.py context/graph.py context/inventory.py context/memory.py context/normalization.py context/readings.py context/refresh.py context/registry.py context/scope.py context/semantics.py context/service.py context/skill_selection.py context/storage.py context/tools.py context/overview.py context/tool_executor.py /agentic_orchestrator/context/
COPY --chmod=0444 config/__init__.py config/defaults.yaml config/fields.py config/legacy.py config/minimal.yaml config/model.py config/reader.py config/resolve.py config/secrets.py /agentic_orchestrator/config/
COPY --chmod=0444 runtime/__init__.py runtime/actions.py runtime/assembly.py runtime/checks.py runtime/command.py runtime/cycle.py runtime/extensions.py runtime/signatures.py runtime/reviewers.py runtime/governance.py runtime/composition.py runtime/context_reviews.py runtime/coordinator.py runtime/decisions.py runtime/experiment.py runtime/feedback.py runtime/evaluation.py runtime/execution.py runtime/handover.py runtime/service.py /agentic_orchestrator/runtime/
# Earlier import paths for the modules above.
COPY --chmod=0444 goals.py storage.py inspection.py mcp.py evidence.py memory.py scheduler.py skills.py dummy_skill.py twin.py /agentic_orchestrator/
# Keep the original in-image import path and initialize empty named volumes.
RUN chmod 0555 /agentic_orchestrator /agentic_orchestrator/*/ /agentic_orchestrator/*/*/ \
    && printf 'from agentic_orchestrator.goals import GoalBook, Proposal, Snapshot, Scope\n' > /goals.py \
    && mkdir /state /journal /context /memory /outcomes /execution /context-feedback /run/actions \
    && chown 10001:10001 /state /journal /context /memory /outcomes /execution /context-feedback /run/actions \
    && chmod 0700 /state /journal /context /memory /outcomes /execution /context-feedback /run/actions
# Trusted code of the example that the service image does not contain.
COPY --chmod=0444 catalogue/__init__.py catalogue/consultant.py catalogue/skill_catalogue.py /agentic_orchestrator/catalogue/
COPY --chmod=0444 shadow_example/feedback.py /agentic_orchestrator/shadow_example/
COPY --chmod=0444 context_example/main.py context_example/report.py /agentic_orchestrator/context_example/
COPY --chmod=0444 context_example/skills/dummy-gain-check/SKILL.md /agentic_orchestrator/context_example/skills/dummy-gain-check/
# COPY gives new directories the mode of the files, so let the user enter them.
RUN cd /agentic_orchestrator && chmod 0555 catalogue shadow_example context_example context_example/skills context_example/skills/dummy-gain-check
USER 10001:10001
ENTRYPOINT ["python", "-I", "-S", "/agentic_orchestrator/context_example/main.py"]
