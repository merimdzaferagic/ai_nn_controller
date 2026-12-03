# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Typed command result delivered to applications that opt in."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class CommandResult:
    """Terminal ACK, NACK, or timeout for one tracked command.

    ``command_id`` equals the receipt id returned by the REST/MCP command
    receipt API.  Mapping-style access (``result["status"]``) reads the full
    receipt for callbacks written against the receipt dictionary.
    """

    command_id: str
    node_id: int
    command_name: str | None
    status: str
    reason: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    receipt: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_receipt(cls, receipt: Mapping[str, Any]) -> "CommandResult":
        return cls(
            receipt["receipt_id"], receipt["node_id"], receipt.get("command_name"),
            receipt["status"], receipt.get("reason"), dict(receipt.get("details") or {}),
            dict(receipt),
        )

    def __getitem__(self, key):
        return self.receipt[key]

    def get(self, key, default=None):
        return self.receipt.get(key, default)


def app_consumes_command_results(app_class) -> bool:
    """Return whether an app opted in to ACK tracking and result callbacks.

    An app opts in by setting ``command_acknowledgments = True`` or by
    defining ``on_command_result`` on its own class.
    """
    return bool(app_class and (
        getattr(app_class, "command_acknowledgments", False)
        or "on_command_result" in app_class.__dict__
    ))
