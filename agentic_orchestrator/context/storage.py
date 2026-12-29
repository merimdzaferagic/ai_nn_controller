"""Where the history of the context is kept: in memory, or in one local directory if configured."""

import os
from typing import ContextManager, Protocol, runtime_checkable

from ..goal_lifecycle.storage import FileStore
from ..observation.metrics import _require
from ..retrieval.journal import MemoryStore
from ..retrieval.memory import _absolute

NAMESPACE = "agentic_orchestrator.context"
FEEDBACK = "agentic_orchestrator.context-feedback"
MAX_FILE = 17 << 20

__all__ = ["FEEDBACK", "ContextStore", "FileContextStore", "MemoryStore", "NAMESPACE", "open_feedback", "open_store"]


@runtime_checkable
class ContextStore(Protocol):
    """Holds one JSON value. A write replaces it as a whole or not at all."""

    def transaction(self) -> ContextManager: ...
    def read(self, query: str) -> list: ...
    def write(self, key: str, value, tags: dict = None) -> None: ...


class FileContextStore(FileStore):
    """The goal store's atomic format in a directory of its own. It is never shared."""

    def __init__(self, directory, *, name="context.json", namespace=NAMESPACE):
        super().__init__(directory, name=name, namespace=namespace)

    def read(self, query):
        try:
            _require(os.lstat(self.path).st_size <= MAX_FILE, "oversized store")
        except FileNotFoundError:
            pass
        return super().read(query)


def open_store(path):
    """Use an existing directory, named by its absolute path. Nothing is created here."""
    return FileContextStore(_absolute(path))


def open_feedback(path):
    """The same for what came of the turns. It needs another directory."""
    return FileContextStore(_absolute(path), name="feedback.json", namespace=FEEDBACK)
