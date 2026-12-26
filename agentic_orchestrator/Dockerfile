FROM python:3.11-slim

COPY --chmod=0444 main.py /main.py
COPY --chmod=0444 goals.py storage.py inspection.py mcp.py evidence.py memory.py scheduler.py skills.py dummy_skill.py twin.py /agentic_orchestrator/
# Keep the original in-image import path and initialize empty named volumes.
RUN chmod 0555 /agentic_orchestrator \
    && printf 'from agentic_orchestrator.goals import GoalBook, Proposal, Snapshot, Scope\n' > /goals.py \
    && mkdir /state && chown 10001:10001 /state && chmod 0700 /state
USER 10001:10001
ENTRYPOINT ["python", "-I", "-S", "/main.py"]
