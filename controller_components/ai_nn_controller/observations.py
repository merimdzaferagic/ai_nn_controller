# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Optional, bounded copies of received measurements for readers outside the app loop.

Reading removes nothing and never touches an app's queue. Off unless
``AIC_OBSERVATIONS_PER_NODE`` is set.
"""

from __future__ import annotations

from collections import Counter, deque
import json
import math
import os
from threading import Lock
import time
import uuid

from .enums.MeasurementsHandler import MeasurementsHandler

SCHEMA = "controller-observations/1"
SETTING = "AIC_OBSERVATIONS_PER_NODE"
MAX_PER_NODE = 1000
MAX_BYTES = 64 * 1024
PAGE_BYTES = 1024 * 1024


class SnapshotTooLarge(ValueError):
    """A complete snapshot or a single history entry needs a narrower scope."""


def _size(value):
    # Same compact UTF-8 representation as the endpoint's JSONResponse.
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())


def observations_per_node():
    """Return how many observations to keep per node; 0 means the export is off."""
    raw = (os.getenv(SETTING) or "0").strip()
    if not raw.isdecimal() or int(raw) > MAX_PER_NODE:
        raise ValueError(f"{SETTING} must be a whole number from 0 to {MAX_PER_NODE}, not {raw!r}")
    return int(raw)


def _text(value):
    try:
        return value if isinstance(value, str) and 0 < len(value.encode()) <= 256 else None
    except UnicodeEncodeError:
        return None


def _time(value):
    try:
        return float(value) if type(value) in (int, float) and math.isfinite(value) else None
    except OverflowError:
        return None


class ObservationStore:
    """The newest messages of each node, limited to the measurements that apps declare."""

    def __init__(self, apps, per_node, clock=time.time):
        self.instance, self._clock = str(uuid.uuid4()), clock
        self._lock, self._seq = Lock(), 0
        self._apps = {}
        for app in apps:
            reads, controls = app.read_measurements or {}, app.control_functions or {}
            self._apps[app.u_name] = {node: (tuple(reads.get(node, ())), tuple(controls.get(node, ())))
                                      for node in app.cell_ids}
        nodes = {node for scope in self._apps.values() for node in scope}
        self._rows = {node: deque(maxlen=per_node) for node in nodes}
        self._discarded = dict.fromkeys(nodes, 0)
        self._refused = {node: Counter() for node in nodes}

    def _declared(self, node, names):
        """Return the measurements these apps read from a node, or None for all of them."""
        reads = {item for name in names for item in self._apps[name].get(node, ((), ()))[0]}
        return None if MeasurementsHandler.ALL_MEASUREMENTS in reads else reads

    def record(self, node, raw):
        """Keep one received message. ``raw`` is decoded here so that apps never share the copy."""
        if node not in self._rows:
            return
        received = self._clock()
        row = self._row(node, raw)
        with self._lock:
            if isinstance(row, str):
                self._refused[node][row] += 1
                return
            self._seq += 1
            rows = self._rows[node]
            if len(rows) == rows.maxlen:
                self._discarded[node] = rows[0]["seq"]
            rows.append({"seq": self._seq, "received_at": received, **row})

    def _row(self, node, raw):
        """Return the fields to keep, or the reason for refusing the message."""
        if len(raw.encode("utf-8", "surrogatepass")) > MAX_BYTES:
            return "too_large"
        message = json.loads(raw)
        values = message.get("payload", message) if isinstance(message, dict) else None
        if not isinstance(values, dict):
            return "invalid"
        envelope = message if message.get("schema") == "urn:ai-nnc:envelope:1" else {}
        source = envelope.get("source")
        if source is not None and str(source) != str(node):
            return "source_mismatch"
        declared = self._declared(node, self._apps)
        values = {key: value for key, value in values.items() if declared is None or key in declared}
        if not values:
            return "undeclared"
        try:
            text = json.dumps(values, allow_nan=False, ensure_ascii=False).encode()
        except ValueError:
            return "invalid"
        return {"names": frozenset(values), "text": text, "source": None if source is None else str(source),
                "sent_at": _time(envelope.get("ts")), "message_id": _text(envelope.get("idempotency_key")),
                "correlation_id": _text(envelope.get("correlation_id"))}

    def read(self, app=None, node=None, after=None, limit=50, max_age=30.0):
        """Return the latest observation of each node, or everything kept since ``after``.

        Raises KeyError if the app is unknown or does not use the node.
        """
        names = list(self._apps) if app is None else [app]
        nodes = sorted({known for name in names for known in self._apps[name]})
        if node is not None:
            if node not in nodes:
                raise KeyError(node)
            nodes = [node]
        with self._lock:
            now, following = self._clock(), self._seq
            kept = {known: list(self._rows[known]) for known in nodes}
            discarded = {known: self._discarded[known] for known in nodes}
            refused = {known: dict(self._refused[known]) for known in nodes}

        def stale(row):
            times = (row["received_at"], row["sent_at"])
            return any(at is not None and abs(now - at) > max_age for at in times)

        found, summary = [], {}
        for known in nodes:
            declared = self._declared(known, names)
            rows = [row for row in kept[known] if declared is None or row["names"] & declared]
            summary[str(known)] = {
                "status": "none" if not rows else "stale" if stale(rows[-1]) else "ok",
                "gap": after is not None and discarded[known] > after,
                "refused": refused[known],
                "apps": {name: self._scope(name, known) for name in names if known in self._apps[name]}}
            chosen = rows[-1:] if after is None else [row for row in rows if row["seq"] > after]
            found += [(row, known, declared) for row in chosen]
        found.sort(key=lambda item: item[0]["seq"])
        observations = []
        page = {"schema": SCHEMA, "instance": self.instance, "now": now, "next": following,
                "nodes": summary, "observations": observations}
        # Include the complete summary and framing. A continuation can only
        # shorten the sequence number, never make this estimate smaller.
        size = _size(page)
        if size > PAGE_BYTES:
            raise SnapshotTooLarge
        for row, known, declared in found:
            values = json.loads(row["text"])
            item = {
                "seq": row["seq"], "node": known,
                "values": {key: value for key, value in values.items() if declared is None or key in declared},
                **{key: row[key] for key in ("sent_at", "received_at", "source", "message_id", "correlation_id")},
                "stale": stale(row)}
            size += _size(item) + bool(observations)  # comma between entries
            if size > PAGE_BYTES or (after is not None and len(observations) == limit):
                if after is None or not observations:
                    raise SnapshotTooLarge  # never return a partial latest view or skip a row
                page["next"] = observations[-1]["seq"]
                break
            observations.append(item)
        return page

    def _scope(self, name, node):
        reads, commands = self._apps[name][node]
        everything = MeasurementsHandler.ALL_MEASUREMENTS in reads
        return {"measurements": "all" if everything else list(reads), "commands": list(commands)}
