"""Small, single-directory advisory checkpoints for the standalone service."""

import fcntl
import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import ContextManager, Protocol

from .goals import GoalBook, Proposal, _identifier, _positive

NAMESPACE = "agentic_orchestrator.goals"
VERSION = 1


class Store(Protocol):
    """StoragePlugin read/write shape plus exclusive, atomic replacement."""

    def transaction(self) -> ContextManager: ...
    def read(self, query: str) -> list: ...
    def write(self, key: str, value, tags: dict = None) -> None: ...


def _encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


class FileStore:
    """One local POSIX directory per book. All users must take the same lock."""

    def __init__(self, directory, *, name="goals.json", namespace=NAMESPACE):
        self.directory = Path(directory)
        self.path = self.directory / name
        self._namespace = namespace

    @contextmanager
    def transaction(self):
        fd = os.open(self.directory, os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def read(self, query):
        if query != self._namespace:
            raise ValueError("unknown namespace")
        entries = set(os.listdir(self.directory))
        if not entries <= {self.path.name, ".pending"} or self.path.is_symlink():
            raise ValueError("unexpected store contents")
        if self.path.name not in entries:
            return []
        if not self.path.is_file():
            raise ValueError("invalid store file")
        raw = self.path.read_bytes()
        doc = json.loads(raw)
        if (type(doc) is not dict or set(doc) != {"namespace", "version", "payload", "sha256"}
                or doc["namespace"] != query or type(doc["version"]) is not int
                or doc["version"] != VERSION or raw != _encode(doc)
                or hashlib.sha256(_encode(doc["payload"])).hexdigest() != doc["sha256"]):
            raise ValueError("invalid checkpoint")
        return [doc["payload"]]

    def write(self, key, value, tags=None):
        if key != self._namespace or tags:
            raise ValueError("unknown namespace or tags")
        data = _encode(dict(namespace=key, version=VERSION, payload=value,
                            sha256=hashlib.sha256(_encode(value)).hexdigest()))
        pending = self.directory / ".pending"
        # A killed writer can leave an uncommitted file. Never read it.
        pending.unlink(missing_ok=True)
        with pending.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, self.path)
        fd = os.open(self.directory, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _parse_timestamp(text):
    # fromisoformat drops offsets smaller than one second on Python 3.11.
    # Version 1 uses isoformat with optional local microseconds and a fixed offset.
    fraction = ".%f" if text[19:20] == "." else ""
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S" + fraction + "%z")


def _format_timestamp(value):
    text = value.isoformat()
    if _parse_timestamp(text).isoformat() != text:
        raise ValueError("timestamp cannot round-trip")
    return text


def _proposal(data):
    if type(data["constraints"]) is not list:
        raise ValueError("invalid constraints")
    goal = Proposal(**dict(data, constraints=tuple(data["constraints"]),
                           created_at=_parse_timestamp(data["created_at"]),
                           expires_at=_parse_timestamp(data["expires_at"])))
    goal.validate()
    if goal.source not in ("operator", "generated"):
        raise ValueError("invalid source")
    return goal


class PersistentGoalBook(GoalBook):
    """Rebuild revisions from accepted requests. Only expiry lacks a retry ID."""

    def __init__(self, clock, assignments, store: Store):
        super().__init__(clock, assignments)
        self._store = store
        with self._transaction():
            pass  # Validate and persist elapsed deadlines before reporting readiness.

    def _restore(self, payload):
        for retry, actor, key, operation, expected, data in payload["requests"]:
            for value in (retry, actor, key):
                _identifier(value)
            if retry in self._retries or operation not in ("create", "update", "cancelled", "revoked"):
                raise ValueError("invalid request")
            if operation == "create":
                if expected is not None:
                    raise ValueError("invalid initial revision")
            else:
                _positive(expected)
            goal = None if data is None else _proposal(data)
            if (goal is not None) != (operation in ("create", "update")):
                raise ValueError("invalid request payload")
            if goal and (goal.owner != actor or goal.record_id != key):
                raise ValueError("invalid identity")
            self._apply(retry, (actor, key, operation, expected, goal))
        for key in payload["expired"]:
            record = self._records[key]
            if record.terminal_reason:
                raise ValueError("already withdrawn")
            self._records[key] = self._withdraw(record, "expired")
        if _encode(payload) != _encode(self._checkpoint()):
            raise ValueError("invalid checkpoint structure")

    def _checkpoint(self):
        requests = []
        for retry, (actor, key, operation, expected, goal) in self._retries.items():
            data = None
            if goal:
                data = dict(asdict(goal), constraints=list(goal.constraints),
                            created_at=_format_timestamp(goal.created_at),
                            expires_at=_format_timestamp(goal.expires_at))
            requests.append([retry, actor, key, operation, expected, data])
        expired = [key for key, r in self._records.items() if r.terminal_reason == "expired"]
        return dict(requests=requests, expired=expired)

    @contextmanager
    def _transaction(self):
        with self._lock, self._store.transaction():
            self._records, self._retries = {}, {}
            try:
                rows = self._store.read(NAMESPACE)
                if rows:
                    payload, = rows
                    self._restore(payload)
            except (KeyError, TypeError, ValueError, PermissionError, RecursionError, OverflowError) as exc:
                raise ValueError("invalid goal store") from exc
            now = self._refresh()
            try:
                yield now
            finally:
                # A rejected request may still have observed expiry.
                current = self._checkpoint()
                if rows != [current]:
                    self._store.write(NAMESPACE, current)
