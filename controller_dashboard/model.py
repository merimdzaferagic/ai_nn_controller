# Copyright (c) 2026 Trinity College Dublin
#
# This file is dual-licensed:
# - under the AGPL (see LICENSE)
# - under a commercial licence (contact infoknex@tcd.ie)

"""Turn controller answers into checked, bounded records. No I/O.

Missing optional fields become ``None`` or empty. An answer whose overall shape is
wrong, or that is about another app, raises ``ReadError``.
"""

from __future__ import annotations

import hashlib
import json
import re

from .upstream import MAX_RECEIPTS, ReadError

MAX_APPS = 200
MAX_NODES = 500
MAX_APPS_PER_NODE = 50
MAX_VALUES = 8
MAX_TEXT = 200

_CREDENTIAL = re.compile(
    r"passw|passphrase|secret|token|api_?key|private_?key|access_?key|credential|authorization|cookie")
HIDDEN = "[hidden]"


def _require(ok, what):
    if not ok:
        raise ReadError("invalid", "Unexpected %s format" % what)


def _hide(value, key=""):
    if _CREDENTIAL.search(str(key).lower().replace("-", "_")):
        return HIDDEN
    if isinstance(value, dict):
        return {name: _hide(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [_hide(item) for item in value]
    return value


def _text(value):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "…"


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if abs(value) < 1e15 else None     # Also false for NaN and infinity.


def _nodes(value):
    items = value if isinstance(value, list) else []
    ids = [_text(str(item)) for item in items
           if isinstance(item, (int, str)) and not isinstance(item, bool)]
    return list(dict.fromkeys(ids))[:MAX_NODES]


def _names_by_node(value):
    if not isinstance(value, dict):
        return {}
    return {_text(node): [_text(name) for name in names[:MAX_RECEIPTS]]
            for node, names in list(value.items())[:MAX_NODES] if isinstance(names, list) and names}


def parse_apps(body):
    """Return ``(apps, skipped)``."""
    _require(isinstance(body, dict) and isinstance(body.get("apps"), list), "app list")
    apps = {}
    for row in body["apps"]:
        name = row.get("name") if isinstance(row, dict) else None
        if (not isinstance(name, str) or not name or name in apps or len(apps) == MAX_APPS
                or {".", ".."} & set(name.split("/"))):
            continue
        state = row.get("state")
        apps[name] = {"name": name, "state": _text(state) if isinstance(state, str) else "unknown",
                      "nodes": _nodes(row.get("cell_ids"))}
    return list(apps.values()), len(body["apps"]) - len(apps)


def parse_info(body, app):
    _require(isinstance(body, dict) and body.get("app_name", app) == app, "app information")
    asks = body.get("command_acknowledgments")
    return {"interval": _number(body.get("control_loop_update_time")),
            "nodes": _nodes(body["cell_ids"]) if isinstance(body.get("cell_ids"), list) else None,
            "reads": _names_by_node(body.get("read_measurements")),
            "commands": _names_by_node(body.get("control_functions")),
            "acknowledgments": asks if isinstance(asks, bool) else None}


def parse_measurements(body, app):
    """Map each node to ``None`` (nothing buffered), a preview, or ``{"malformed": True}``."""
    _require(isinstance(body, dict) and body.get("app", app) == app
             and isinstance(body.get("measurements"), dict), "sample")
    result = {}
    for node, sample in list(body["measurements"].items())[:MAX_NODES]:
        node = _text(node)
        if sample is None:
            result[node] = None
        elif isinstance(sample, dict):
            shown = list(sample.items())[:MAX_VALUES]
            raw = json.dumps(sample, sort_keys=True).encode()
            result[node] = {"values": [[_text(name), _text(_hide(value, name))] for name, value in shown],
                            "more": len(sample) - len(shown),
                            "fingerprint": hashlib.sha256(raw).hexdigest()}
        else:
            result[node] = {"malformed": True}
    return result


def parse_receipts(body, app):
    """Return ``(receipts, skipped)``. Records that do not name this app are skipped."""
    _require(isinstance(body, dict) and isinstance(body.get("receipts"), list), "command record")
    rows, skipped = [], 0
    for item in body["receipts"][:MAX_RECEIPTS]:
        if not isinstance(item, dict) or item.get("app_name") != app:
            skipped += 1
            continue
        field = lambda name: "" if item.get(name) in (None, {}, []) else _text(_hide(item[name]))
        rows.append({"id": field("receipt_id"), "node": field("node_id"), "command": field("command_name"),
                     "status": field("status") or "unknown", "reason": field("reason"),
                     "details": field("details"), "created": _number(item.get("created_at")),
                     "updated": _number(item.get("updated_at"))})
    return rows, skipped


def parse_metrics(body):
    """Total loop runs and failures per app. ``complete`` means a missing counter is zero."""
    _require(isinstance(body, dict) and isinstance(body.get("series"), list), "metrics")
    cycles, failures = {}, {}
    for item in body["series"]:
        labels = item.get("labels") if isinstance(item, dict) else None
        if not isinstance(labels, dict):
            continue
        app, value = labels.get("app"), _number(item.get("value"))
        if not isinstance(app, str) or value is None:
            continue
        if item.get("name") == "aic_operations_total" and labels.get("operation") == "process":
            cycles[app] = cycles.get(app, 0) + value
        elif item.get("name") == "aic_app_failures_total":
            failures[app] = failures.get(app, 0) + value
    return {"cycles": cycles, "failures": failures, "complete": body.get("dropped_series") == 0}
