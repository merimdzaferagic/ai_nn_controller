# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""One checking thread for all viewers, with a short in-memory history."""

from __future__ import annotations

import random
import threading
import time

from . import model
from .upstream import ReadError

COMMANDS_EVERY = 15
INFO_EVERY = 60
MAX_BACKOFF = 60
REPLIES = ("acknowledged", "nacked")


class _App:
    def __init__(self, row):
        self.row = row
        self.nodes = {}        # node ID -> what was seen, see _remember
        self.info = None
        self.receipts, self.receipts_skipped = None, 0
        self.errors = {}       # part -> message
        self.read_at = {}      # part -> start of the round that read it


class Poller:
    def __init__(self, reader, interval=5.0, idle_after=30.0, pace=0.125, refresh_gap=1.0,
                 clock=time.monotonic, wall=time.time, jitter=lambda: random.uniform(0.9, 1.1)):
        self._reader, self._interval, self._idle_after = reader, interval, idle_after
        self._pace, self._refresh_gap = pace, refresh_gap
        self._clock, self._wall, self._jitter = clock, wall, jitter
        self._changed = threading.Condition()
        self._stop = threading.Event()
        self._sleep = self._stop.wait
        self._thread = None
        self._viewed = self._last_request = self._started = float("-inf")
        self._next, self._requested, self._checking, self._failures = 0.0, False, False, 0
        self._state, self._detail, self._since = "connecting", "", wall()
        self._forget()

    def _forget(self):
        self._apps, self._skipped, self._open = {}, 0, {}
        self._updated = self._restarted = None
        self._totals = self._activity = self._failed = None
        self._metrics_error, self._unsupported = None, {}

    # Thread

    def start(self):
        self._thread = threading.Thread(target=self._run, name="controller-dashboard", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        with self._changed:
            self._changed.notify_all()
        if self._thread:
            self._thread.join(10)

    def _run(self):
        while True:
            with self._changed:
                while not self._stop.is_set():
                    now, idle_at = self._clock(), self._viewed + self._idle_after
                    if self._requested or (now < idle_at and now >= self._next):
                        break
                    if now >= idle_at:
                        if self._state not in ("connecting", "refused", "idle"):
                            self._set("idle")
                            self._next = 0.0
                        self._changed.wait()
                    else:
                        self._changed.wait(min(self._next, idle_at) - now)
                if self._stop.is_set():
                    return
                self._requested, self._checking = False, True
            self.check()

    def refresh(self):
        """Ask for a round now. Joins a running round and ignores rapid repeats."""
        with self._changed:
            if not self._checking and self._clock() - self._started >= self._refresh_gap:
                self._requested = True
                self._changed.notify_all()

    # One round of requests

    def check(self):
        self._started = began = self._clock()
        try:
            self._round(began)
            outcome = None
        except ReadError as error:
            outcome = {"refused": "refused", "unreachable": "disconnected"}.get(error.kind, "failing"), str(error)
        except Exception as error:      # A defect here must not leave old data looking current.
            outcome = "failing", "Unexpected error (%s)" % type(error).__name__
        with self._changed:
            now, self._checking = self._clock(), False
            if outcome is None:
                self._failures = 0
                self._next = now + max(self._interval - (now - began), min(1.0, self._interval))
                return
            self._set(*outcome)
            if outcome[0] == "refused":
                self._forget()
                self._next = float("inf")
            else:
                wait = min(MAX_BACKOFF, self._interval * 2 ** min(self._failures, 10))
                self._next, self._failures = now + wait * self._jitter(), self._failures + 1

    def _set(self, state, detail=""):
        if state != self._state:
            self._state, self._since = state, self._wall()
        self._detail = detail

    def _request(self, call, *args):
        wait = self._last_request + self._pace - self._clock()
        if wait > 0:
            self._sleep(wait)
        if self._stop.is_set():
            raise ReadError("unreachable", "Stopping")
        self._last_request = self._clock()
        return call(*args)

    def _round(self, began):
        rows, skipped = model.parse_apps(self._request(self._reader.apps))
        with self._changed:
            known, self._apps = self._apps, {}
            for row in rows:
                app = self._apps[row["name"]] = known.get(row["name"]) or _App(row)
                app.row = row
            self._skipped, self._updated = skipped, self._wall()
            self._set("connected")
            apps = list(self._apps.items())
        self._read_metrics(began)
        lost = 0
        for name, app in apps:
            if app.row["state"] != "not_initialized":
                lost += self._read(app, "samples", self._reader.measurements, name)
                if self._due(app, "commands", began):
                    lost += self._read(app, "commands", self._reader.commands, name, began)
            else:
                with self._changed:
                    app.errors.clear()
            if lost < 2 and self._due(app, "info", began):
                lost += self._read(app, "info", self._reader.info, name, began)
            if lost >= 2:
                raise ReadError("unreachable", "Repeated requests failed")

    def _due(self, app, part, began):
        if part == "commands" and began < self._unsupported.get(part, began):
            return False
        with self._changed:
            opened = self._open.get(app.row["name"], float("-inf"))
        if part == "commands" and began - opened < self._idle_after:
            return True
        every = COMMANDS_EVERY if part == "commands" else INFO_EVERY
        return began - app.read_at.get(part, float("-inf")) >= every

    def _read(self, app, part, call, name, began=0.0):
        """Read one part of one app. Return 1 if the controller could not be reached."""
        parse = {"samples": model.parse_measurements, "commands": model.parse_receipts,
                 "info": model.parse_info}[part]
        try:
            value = parse(self._request(call, name), name)
        except (ReadError, RecursionError) as error:
            if isinstance(error, RecursionError):
                error = ReadError("invalid", "The answer is nested too deeply")
            if error.kind == "refused":
                raise error
            with self._changed:
                # A 404 can also mean the app has gone, so its samples must have been readable.
                if part == "commands" and error.kind == "missing" and "samples" not in app.errors:
                    self._unsupported[part] = began + INFO_EVERY
                    app.receipts = None
                    app.errors.pop(part, None)
                else:
                    app.errors[part] = str(error)
            return int(error.kind == "unreachable")
        with self._changed:
            app.errors.pop(part, None)
            app.read_at[part] = began
            if part == "samples":
                self._remember(app, value)
            elif part == "commands":
                app.receipts, app.receipts_skipped = value
                self._unsupported.pop(part, None)
            else:
                app.info = value
        return 0

    def _read_metrics(self, began):
        if began < self._unsupported.get("metrics", began):
            return
        try:
            got = model.parse_metrics(self._request(self._reader.metrics))
        except ReadError as error:
            if error.kind == "refused":
                raise
            with self._changed:
                self._activity = self._failed = None
                if error.kind == "missing":
                    self._unsupported["metrics"], self._metrics_error = began + INFO_EVERY, None
                else:
                    self._metrics_error = str(error)
            return
        with self._changed:
            self._metrics_error = None
            self._unsupported.pop("metrics", None)
            now, missing = self._clock(), 0 if got["complete"] else None
            count = lambda totals, name: totals.get(name, missing)
            before, at = self._totals or ({}, None)
            if any(count(got["cycles"], name) is not None and count(got["cycles"], name) < total
                   for name, total in before.items()):
                # Counters only fall when the controller process is new.
                self._restarted, before = self._wall(), {}
                for name, app in self._apps.items():
                    self._apps[name] = _App(app.row)
            totals = {name: count(got["cycles"], name) for name in self._apps}
            totals = {name: total for name, total in totals.items() if total is not None}
            self._activity = {name: {"count": total - before[name], "seconds": round(now - at, 1)}
                              for name, total in totals.items() if name in before}
            self._failed = {name: count(got["failures"], name) for name in self._apps}
            self._totals = totals, now

    def _remember(self, app, samples):
        now = self._wall()
        for node in set(app.row["nodes"]) | set(app.nodes) | set(samples):
            seen = app.nodes.setdefault(node, {"kind": "pending", "last_seen": None, "read": False,
                                               "fingerprint": None})
            sample = samples.get(node)
            if node not in samples:
                seen["kind"] = "absent"
            elif sample is None:
                seen.update(kind="empty", read=True, fingerprint=None)
            elif "malformed" in sample:
                seen["kind"] = "malformed"
            else:
                if seen["fingerprint"] == sample["fingerprint"]:
                    kind = "same"
                else:
                    kind = "changed" if seen["read"] else "first"
                    seen["since"] = now
                seen.update(sample, kind=kind, read=True, last_seen=now)

    # View

    def snapshot(self, name=None):
        """Everything the page shows. ``name`` selects the app whose detail is included."""
        with self._changed:
            now = self._clock()
            self._viewed = now
            self._changed.notify_all()
            if name in self._apps:
                self._open[name] = now
            self._open = {key: at for key, at in self._open.items()
                          if key in self._apps and now - at < self._idle_after}
            waiting = self._next not in (0.0, float("inf"))
            missing = [{"app": None, "part": "metrics", "error": self._metrics_error}] if self._metrics_error else []
            missing += [{"app": key, "part": part, "error": message}
                        for key, app in self._apps.items() for part, message in app.errors.items()]
            nodes, total = self._node_rows()
            return {
                "source": self._reader.source, "updated_at": self._updated, "restarted_at": self._restarted,
                "connection": {"state": self._state, "detail": self._detail, "since": self._since,
                               "retry_in": round(max(0.0, self._next - now), 1) if waiting else None},
                "missing": missing, "unsupported": sorted(self._unsupported),
                "skipped_apps": self._skipped, "nodes_total": total, "nodes": nodes,
                "apps": [self._app_row(key, app) for key, app in self._apps.items()],
                "detail": self._app_detail(name, self._apps[name]) if name in self._apps else None}

    def _app_row(self, name, app):
        return {**app.row, "loop": (self._activity or {}).get(name), "failures": (self._failed or {}).get(name)}

    def _app_detail(self, name, app):
        nodes = app.row["nodes"] + [node for node in app.nodes if node not in app.row["nodes"]]
        return {**self._app_row(name, app), "info": app.info, "errors": dict(app.errors),
                "samples": [self._sample(app, node, values=True) for node in nodes],
                "receipts": app.receipts, "receipts_skipped": app.receipts_skipped}

    @staticmethod
    def _sample(app, node, values=False):
        seen = app.nodes.get(node, {"kind": "pending", "last_seen": None})
        row, state = {"node": node, "kind": seen["kind"], "last_seen": seen["last_seen"]}, app.row["state"]
        if state == "not_initialized":
            row["kind"] = "not_ready"
        elif "samples" in app.errors:
            row.update(kind="error", error=app.errors["samples"])
        elif seen["kind"] == "malformed":
            row.update(kind="error", error="Unexpected sample format")
        elif seen["kind"] in ("first", "same", "changed"):
            row["since"] = seen["since"]
            if state in ("paused", "stopped"):
                row["kind"] = "held"
            if values:
                row.update(values=seen["values"], more=seen["more"])
        return row

    def _node_rows(self):
        users, replies = {}, {}
        for name, app in self._apps.items():
            for node in dict.fromkeys(app.row["nodes"] + list(app.nodes)):
                users.setdefault(node, []).append((name, app))
            for item in app.receipts or ():
                at = item["updated"]
                if item["status"] in REPLIES and at is not None and at > replies.get(item["node"], {"at": 0})["at"]:
                    replies[item["node"]] = {"at": at, "app": name, "command": item["command"],
                                             "status": item["status"]}
        order = sorted(users, key=lambda node: (0, int(node), "") if node.isdecimal() and len(node) < 20
                       else (1, 0, node))
        rows = [{"node": node, "registration": None, "last_reply": replies.get(node), "apps_total": len(users[node]),
                 "apps": [{"app": name, "state": app.row["state"], **self._sample(app, node)}
                          for name, app in users[node][:model.MAX_APPS_PER_NODE]]} for node in order[:model.MAX_NODES]]
        return rows, len(users)
