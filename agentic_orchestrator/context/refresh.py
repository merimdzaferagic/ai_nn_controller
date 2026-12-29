"""Compares a new reading of the network with the last one. Pure functions, no I/O.

A record that is missing from a complete list is gone. One that is missing from a list that
could not be read completely is only out of reach: it stays, marked unavailable and with its old
time, until it is too old to mean anything. Every reference remembers the generation in which
it last appeared or changed, so whatever was built on an earlier one can be told apart.
"""

from collections import Counter
from dataclasses import asdict, dataclass, replace

from .contracts import Gap, canonical, ref

DISCOVERED = ("controllers", "applications", "nodes", "memberships", "measurements", "operations")
JITTER = 0.2
# Gaps of a controller that leave its list of apps complete.
LISTED = {"no-instance", "unlisted-tools", "unsupported-name"}


def pause(limits, failures, usable, left, chance):
    """Return the seconds until the next reading. chance is between 0 and 1.

    left is how long the context stays valid. It is renewed after half of that at the latest.
    """
    wait = limits.every
    if failures:
        wait = min(limits.retry * 2 ** min(failures - 1, 32), limits.every if usable else limits.most)
    elif usable:
        wait = max(min(limits.every, left / 2), limits.retry)
    return wait * (1 - JITTER * chance)


def reconcile(before, records, answers, now, remember):
    """Return the new records together with the earlier ones that are only out of reach."""
    if before is None:
        return records
    status = {a.controller.name: a.status for a in answers}
    run = {a.controller.name: a.controller.instance for a in answers}
    gaps = {}
    for answer in answers:
        for gap in answer.gaps:
            gaps.setdefault(gap.subject, set()).add(gap.reason)
    apps = {(a.controller, a.name) for a in records["applications"]}
    old = {c.name: c for c in before.controllers}

    def missed(row):
        """Say whether this reading could have overlooked the record."""
        name = row.controller
        if status[name] == "unavailable":
            return True
        if None not in (run[name], old[name].instance) and run[name] != old[name].instance:
            return False    # it belongs to an earlier run
        app = getattr(row, "app", None) or getattr(row, "name", None)
        if (name, app) in apps:
            return ref("application", name, app) in gaps
        return not gaps.get(ref("controller", name), set()) <= LISTED

    merged = {name: {row.ref: row for row in records[name]} for name in DISCOVERED}
    for name, found in merged["controllers"].items():
        # What is known about its last run is needed when it comes back.
        if status[found.name] == "unavailable" and found.name in old:
            merged["controllers"][name] = replace(old[found.name], claim=found.claim)
    kept = {name: {row.ref: replace(row, claim=replace(row.claim, availability="unavailable"))
                   for row in getattr(before, name)
                   if row.ref not in merged[name] and 0 <= now - row.claim.at <= remember
                   and (name == "nodes" or missed(row))}
            for name in DISCOVERED if name != "controllers"}
    # A node has no list of its own. It stays as long as something that stays refers to it.
    used = {need for row in kept["memberships"].values() for need in row.needs}
    kept["nodes"] = {key: row for key, row in kept["nodes"].items() if key in used}
    known = set().union(*merged.values())
    for name in DISCOVERED[1:]:
        for key, row in kept[name].items():
            if known.issuperset(row.needs):
                merged[name][key] = row
                known.add(key)
    return {**records, **{name: tuple(rows.values()) for name, rows in merged.items()}}


def _content(row):
    doc = asdict(row)
    for key in ("at", "until", "availability"):
        del doc["claim"][key]
    return canonical(doc)


def _controllers(found):
    """Return {reference: controller record} for everything that was discovered."""
    by_name = {c.name: c for c in found.controllers}
    return {row.ref: by_name[row.name if name == "controllers" else row.controller]
            for name in DISCOVERED for row in getattr(found, name)}


def advance(since, before, after, away):
    """Return the new {reference: generation} and the kinds of changes with their number.

    away names controllers that were out of reach at some time after `before` was read. What
    returns counts as the same only if the controller proves that it never stopped.
    """
    old = {row.ref: row for row in before.records() if type(row) is not Gap} if before else {}
    was, now = _controllers(before) if before else {}, _controllers(after)
    result, changes = {}, Counter()
    for row in after.records():
        if type(row) is Gap:
            continue
        key, last = row.ref, old.pop(row.ref, None)
        result[key] = after.generation
        if last is None:
            changes["added"] += 1
        elif row.claim.availability != "available":
            result[key] = since[key]
            changes["lost"] += last.claim.availability == "available"
        elif _content(row) != _content(last):
            changes["changed"] += 1
        elif key not in now:
            result[key] = since[key]    # a meaning or relation has no run of its own
        else:
            earlier, later = was[key].instance, now[key].instance
            interrupted = last.claim.availability != "available" or now[key].name in away
            if earlier != later or interrupted and later is None:
                changes["restarted"] += 1
            else:
                result[key] = since[key]
                changes["back"] += interrupted
    changes["removed"] += len(old)
    return result, {kind: count for kind, count in sorted(changes.items()) if count}


@dataclass(frozen=True, slots=True)
class Basis:
    """What a turn, plan or binding relied on. It permits nothing and is checked before use."""

    refs: tuple[str, ...]
    entries: tuple[tuple[str, int], ...]


def _closure(found, refs):
    """Return the records that these references depend on, with all that is said about them."""
    records = {row.ref: row for row in found.records() if type(row) is not Gap}
    about = {}
    for meaning in found.meanings:
        about.setdefault(meaning.subject, []).append(meaning.ref)
    result, waiting = {}, list(refs)
    while waiting:
        key = waiting.pop()
        if key not in result:
            row = result[key] = records.get(key)
            waiting += (*row.needs, *about.get(key, ())) if row else ()
    return result


def basis(found, since, refs, now):
    """Note what these references stand for now. All of it must be current."""
    if not refs or found is None:
        raise ValueError("nothing to rely on")
    rows = _closure(found, refs)
    if not all(row and row.claim.current(now) for row in rows.values()):
        raise ValueError("not everything is current")
    return Basis(tuple(refs), tuple(sorted((key, since[key]) for key in rows)))


def objections(found, since, base, now):
    """Return (reference, reason) for everything that no longer stands. Empty means it does."""
    if found is None:
        return (("context", "unavailable"),)
    noted, rows = dict(base.entries), _closure(found, base.refs)
    result = [(key, "gone") for key in noted if since.get(key) is None]
    for key, row in rows.items():
        if row is not None and not row.claim.current(now):
            result.append((key, "lost"))
        elif row is not None and noted.get(key) != since[key]:
            result.append((key, "changed"))
    return tuple(sorted(set(result)))
