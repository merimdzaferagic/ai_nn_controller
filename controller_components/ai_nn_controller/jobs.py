# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Small, bounded background-job support for AIC applications."""

from __future__ import annotations

from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
import json
import threading
import time
import uuid
from typing import Any, Callable, Deque, Dict, List, Optional


def _json_safe(value: Any) -> Any:
    """Create an MCP-safe value without changing the raw result seen by app code."""
    try:
        return json.loads(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return str(value)


@dataclass
class Job:
    """A background job returned by a method decorated with ``@background_job``."""

    id: str
    name: str
    state: str
    submitted_at: float
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    result: Any = None
    error: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        """Return a serializable snapshot suitable for REST or MCP responses."""
        return {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "submitted_at": self.submitted_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "result": _json_safe(self.result),
            "error": self.error,
        }


class AppJobRunner:
    """Owns one bounded worker pool and job history for one application.

    This class is framework plumbing. Application authors interact only with the
    ``@background_job`` decorator and, optionally, ``on_job_completed``.
    """

    def __init__(self):
        self.workers = 2
        self.queue_size = 16
        self.history_size = 100
        self._executor = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="aic-job")
        self._capacity = threading.BoundedSemaphore(self.workers + self.queue_size)
        self._lock = threading.RLock()
        self._jobs: "OrderedDict[str, Job]" = OrderedDict()
        self._futures: Dict[str, Future] = {}
        self._completed: Deque[str] = deque()
        self._accepting = False
        self._shutdown = False

    def resume(self) -> None:
        with self._lock:
            if self._shutdown:
                raise RuntimeError("Job runner has been shut down")
            self._accepting = True

    def submit(self, name: str, function: Callable[[], Any]) -> Job:
        with self._lock:
            if not self._accepting:
                raise RuntimeError("Background jobs can only be submitted while the app is running")
            if not self._capacity.acquire(blocking=False):
                raise RuntimeError(
                    f"Background job capacity reached (workers={self.workers}, queue={self.queue_size})"
                )
            job = Job(id=str(uuid.uuid4()), name=name, state="queued", submitted_at=time.time())
            self._jobs[job.id] = job
            try:
                future = self._executor.submit(self._run, job.id, function)
            except Exception:
                self._jobs.pop(job.id, None)
                self._capacity.release()
                raise
            self._futures[job.id] = future
            future.add_done_callback(lambda _: self._release_capacity())
            return job

    def _release_capacity(self) -> None:
        self._capacity.release()

    def _run(self, job_id: str, function: Callable[[], Any]) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state == "cancelled":
                return
            job.state = "running"
            job.started_at = time.time()

        try:
            result = function()
        except Exception as exc:
            self._finish(job_id, error=f"{type(exc).__name__}: {exc}")
        else:
            self._finish(job_id, result=result)

    def _finish(self, job_id: str, result: Any = None, error: Optional[str] = None) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            # A stopped app may not publish a late result or call its hook.
            if job is None or job.state == "cancelled":
                return
            job.state = "failed" if error is not None else "succeeded"
            job.result = result
            job.error = error
            job.finished_at = time.time()
            self._completed.append(job_id)
            self._trim_history()

    def cancel_all(self) -> int:
        """Cancel outstanding work and discard undelivered completions."""
        with self._lock:
            self._accepting = False
            # A stopped app must not receive a completion from its previous
            # lifecycle after it is started again.
            self._completed.clear()
            cancelled = 0
            now = time.time()
            for job_id, job in self._jobs.items():
                if job.state not in {"queued", "running"}:
                    continue
                job.state = "cancelled"
                job.finished_at = now
                future = self._futures.get(job_id)
                if future is not None:
                    future.cancel()
                cancelled += 1
            self._trim_history()
            return cancelled

    def drain_completed(self) -> List[Job]:
        """Return success/failure completions exactly once for the control loop."""
        with self._lock:
            completed = []
            while self._completed:
                job = self._jobs.get(self._completed.popleft())
                if job is not None and job.state in {"succeeded", "failed"}:
                    completed.append(job)
            self._trim_history()
            return completed

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            job = self._jobs.get(job_id)
            return job.as_dict() if job else None

    def _trim_history(self) -> None:
        # Do not evict a completion before the control loop has had one chance
        # to call the application's completion hook for it.
        pending_callbacks = set(self._completed)
        terminal_ids = [job_id for job_id, job in self._jobs.items()
                        if job.state in {"succeeded", "failed", "cancelled"}
                        and job_id not in pending_callbacks]
        while len(terminal_ids) > self.history_size:
            oldest = terminal_ids.pop(0)
            self._jobs.pop(oldest, None)
            self._futures.pop(oldest, None)

    def shutdown(self) -> None:
        self.cancel_all()
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
        self._executor.shutdown(wait=False)
