# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Decorator for application methods that should run outside the control loop."""

from contextlib import nullcontext
from contextvars import copy_context
from functools import wraps
from typing import Any, Callable



def background_job(function: Callable[..., Any]) -> Callable[..., Any]:
    """Run a class method in the app's bounded background-job pool.

    ``@classmethod`` must remain the outer decorator, matching the framework's
    other application decorators. Calling the method returns a ``Job`` record
    immediately; its function result is delivered to ``on_job_completed`` on
    the control-loop thread.
    """
    if isinstance(function, classmethod):
        raise TypeError(
            "@classmethod must be above @background_job; use @classmethod then @background_job"
        )

    @wraps(function)
    def submit(cls, *args: Any, **kwargs: Any):
        runner = getattr(cls, "_job_runner", None)
        if runner is None:
            raise RuntimeError("Background jobs are unavailable until AicController is initialized")
        context = copy_context()

        def run():
            observer = getattr(cls, "obs", None)
            scope = observer.observe(f"job.{function.__name__}") if observer else nullcontext()
            with scope:
                return function(cls, *args, **kwargs)

        try:
            return runner.submit(function.__name__, lambda: context.run(run))
        except RuntimeError:
            if getattr(cls, "obs", None) is not None:
                cls.obs.metrics.increment("aic_queue_rejections_total", queue="background_jobs")
            raise

    submit._background_job = True
    return submit


def validate_background_jobs(app_class: type) -> None:
    """Reject background jobs that are not class methods at app registration."""
    for name, attribute in app_class.__dict__.items():
        function = getattr(attribute, "__func__", attribute)
        if getattr(function, "_background_job", False) and not isinstance(attribute, classmethod):
            raise TypeError(
                f"@background_job method '{name}' on {app_class.__name__} must also use @classmethod "
                "as the outer decorator"
            )


def has_background_jobs(app_class: type) -> bool:
    """Whether this app declares at least one correctly decorated job."""
    return any(
        isinstance(attribute, classmethod) and getattr(attribute.__func__, "_background_job", False)
        for attribute in app_class.__dict__.values()
    )
