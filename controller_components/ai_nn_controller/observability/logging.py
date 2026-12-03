# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

from __future__ import annotations

import json
from pathlib import Path
import time
import traceback
from typing import Mapping

from ..config import AicConfig
from ..plugin_framework.secrets import redact_for_log
from .context import current_context


_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}


def _level(level: str) -> str:
    normalized = str(level).upper()
    if normalized == "WARNING":
        normalized = "WARN"
    return normalized if normalized in _LEVELS else "INFO"


def is_log_enabled(level: str) -> bool:
    threshold = "DEBUG" if AicConfig.is_verbose() else "INFO"
    return _LEVELS[_level(level)] >= _LEVELS[threshold]


def safe_exception(exc: BaseException, include_trace: bool = False) -> dict:
    """Describe an exception without source text or locals.

    Messages are preserved for trusted local diagnostics and may themselves
    contain paths or revealed values. Optional frames use basenames only.
    """
    result = {
        "type": type(exc).__name__,
        "message": str(exc),
    }
    if include_trace and exc.__traceback__ is not None:
        result["trace"] = [
            {"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
            for frame in traceback.extract_tb(exc.__traceback__)
        ]
    return result


def structured_log(event: str, level: str = "INFO", **fields) -> None:
    """Emit one redacted record with fields from the current context."""
    normalized_level = _level(level)
    if not is_log_enabled(normalized_level):
        return
    combined = current_context()
    combined.update(fields)
    record = redact_for_log(
        {"ts": time.time(), "level": normalized_level, "event": str(event), **combined}
    )
    print(json.dumps(record, sort_keys=True, default=str), flush=True)


class BoundLogger:
    """Structured logger that always includes its app or plugin identity."""

    def __init__(self, **fields: object):
        self._fields = dict(fields)

    def _emit(self, level: str, event: str, fields: Mapping[str, object]) -> None:
        combined = dict(fields)
        combined.update(self._fields)
        structured_log(event, level=level, **combined)

    def debug(self, event: str, **fields: object) -> None:
        self._emit("DEBUG", event, fields)

    def info(self, event: str, **fields: object) -> None:
        self._emit("INFO", event, fields)

    def warning(self, event: str, **fields: object) -> None:
        self._emit("WARN", event, fields)

    def error(self, event: str, **fields: object) -> None:
        self._emit("ERROR", event, fields)
