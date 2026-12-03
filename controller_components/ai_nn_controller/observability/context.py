# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Lightweight execution context shared by logs, metrics, and jobs."""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Dict, Iterator


_CONTEXT: ContextVar[Dict[str, object]] = ContextVar("aic_observation_context", default={})


def current_context() -> Dict[str, object]:
    """Return a copy of the fields bound to the current execution context."""
    return dict(_CONTEXT.get())


@contextmanager
def bind_context(**fields: object) -> Iterator[Dict[str, object]]:
    """Temporarily add fields to the current execution context."""
    context = current_context()
    context.update({key: value for key, value in fields.items() if value is not None})
    token = _CONTEXT.set(context)
    try:
        yield context
    finally:
        _CONTEXT.reset(token)
