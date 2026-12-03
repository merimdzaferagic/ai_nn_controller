# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Thread-safe, bounded command receipt storage."""

from collections import OrderedDict
from threading import Lock
import time


TERMINAL = {"acknowledged", "nacked", "timed_out", "sent"}


class CommandReceiptStore:
    def __init__(self, max_entries=1000, terminal_ttl=3600):
        self.max_entries = max_entries
        self.terminal_ttl = terminal_ttl
        self._items = OrderedDict()
        self._lock = Lock()

    def create(self, receipt):
        with self._lock:
            self._prune_locked()
            if len(self._items) >= self.max_entries:
                terminal = next((key for key, value in self._items.items()
                                 if value["status"] in TERMINAL), None)
                if terminal is None:
                    raise RuntimeError("Command receipt capacity is full with pending commands")
                self._items.pop(terminal)
            self._items[receipt["receipt_id"]] = receipt
            return dict(receipt)

    def get(self, receipt_id):
        with self._lock:
            self._prune_locked()
            item = self._items.get(receipt_id)
            return dict(item) if item else None

    def list(self, status=None, limit=100, app_name=None):
        with self._lock:
            self._prune_locked()
            values = reversed(self._items.values())
            return [
                dict(item)
                for item in values
                if (status is None or item["status"] == status)
                and (app_name is None or item.get("app_name") == app_name)
            ][:limit]

    def complete(self, receipt_id, status, reason=None, details=None):
        with self._lock:
            item = self._items.get(receipt_id)
            if not item or item["status"] in TERMINAL:
                return None
            item.update(status=status, reason=reason, details=details or {}, updated_at=time.time())
            return dict(item)

    def expire_pending(self):
        now = time.time()
        expired = []
        with self._lock:
            for item in self._items.values():
                if item["status"] == "pending" and item["deadline"] <= now:
                    item.update(status="timed_out", reason="No command result received before timeout", updated_at=now)
                    expired.append(dict(item))
            self._prune_locked(now)
        return expired

    def _prune_locked(self, now=None):
        now = now or time.time()
        expired = [key for key, item in self._items.items()
                   if item["status"] in TERMINAL and now - item["updated_at"] >= self.terminal_ttl]
        for key in expired:
            self._items.pop(key, None)
