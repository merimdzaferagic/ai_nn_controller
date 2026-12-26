"""Offline comparison of exact, full-precision and compact reference ranking.

Synthetic data only. Rankings are untrusted hints. Exact decides eligibility.
"""

from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import hashlib
from itertools import islice
import json
import math
import random
import statistics
import struct
import sys
import time
import tracemalloc

from .evidence import _number
from .memory import LIMIT, NAMESPACE, VERSION, Exact, Namespace, Query, Reference

FULL = 64
WIDTHS = (1, 2, 4, 8)
MAX_DIMENSIONS = 64


def fingerprint(row):
    """Bind a hint to every field of the record it was built from."""
    return hashlib.sha256(json.dumps(asdict(row), sort_keys=True).encode()).digest()


@dataclass(frozen=True, slots=True)
class Codec:
    """Uniform cells over a fixed range per dimension, or plain doubles."""

    bits: int
    low: tuple[float, ...]
    high: tuple[float, ...]

    def __post_init__(self):
        if (type(self.bits) is not int or self.bits not in (*WIDTHS, FULL)
                or type(self.low) is not tuple or type(self.high) is not tuple
                or not 1 <= len(self.low) == len(self.high) <= MAX_DIMENSIONS
                or not all(map(_number, self.low + self.high))
                or not all(a < b for a, b in zip(self.low, self.high))):
            raise ValueError("invalid codec")

    def check(self, vector):
        if (type(vector) is not tuple or len(vector) != len(self.low)
                or not all(map(_number, vector))):
            raise ValueError("invalid vector")

    def encode(self, vector):
        self.check(vector)
        if self.bits == FULL:
            return struct.pack(f"<{len(vector)}d", *vector)
        cells = 1 << self.bits
        packed = 0
        for value, low, high in zip(vector, self.low, self.high):
            cell = int((value - low) / (high - low) * cells)
            packed = packed << self.bits | min(max(cell, 0), cells - 1)
        return packed.to_bytes((len(vector) * self.bits + 7) // 8, "big")

    def decode(self, raw):
        count = len(self.low)
        if self.bits == FULL:
            return struct.unpack(f"<{count}d", raw)
        packed, cells = int.from_bytes(raw, "big"), 1 << self.bits
        return tuple(
            low + ((packed >> self.bits * (count - 1 - i) & cells - 1) + .5) * (high - low) / cells
            for i, (low, high) in enumerate(zip(self.low, self.high)))


def fit(vectors, bits):
    """Take the range of each dimension from training vectors only."""
    columns = list(zip(*vectors))
    return Codec(bits, tuple(map(min, columns)), tuple(map(max, columns)))


@dataclass(frozen=True, slots=True)
class Hint:
    event: str
    source: bytes
    distance: float


class Index:
    """Encoded vectors beside, never inside, the references they describe."""

    def __init__(self, rows, features, codec):
        if (type(rows) is not tuple or len(rows) > LIMIT
                or any(type(row) is not Reference for row in rows)
                or len({row.event for row in rows}) != len(rows)
                or set(features) != {row.event for row in rows}):
            raise ValueError("invalid index source")
        self.codec = codec
        self.entries = tuple((row.event, fingerprint(row), codec.encode(features[row.event]))
                             for row in rows)

    def rank(self, vector):
        self.codec.check(vector)
        hints = (Hint(event, source, math.dist(vector, self.codec.decode(raw)))
                 for event, source, raw in self.entries)
        return tuple(sorted(hints, key=lambda hint: (hint.distance, hint.event)))


@dataclass(frozen=True, slots=True)
class Result:
    references: tuple[Reference, ...]
    reason: str
    distances: tuple[float, ...] = ()
    authorized = False


class Advisor:
    """Caller-driven ranking of references that Exact currently accepts.

    Source, query and clock errors propagate as they do from Exact. An index
    failure abstains, unless the owner chose the exact fallback.
    """

    authorized = False

    def __init__(self, exact, load, *, enabled=False, max_distance=None, fallback=False):
        if (type(fallback) is not bool or max_distance is not None
                and not (_number(max_distance) and max_distance >= 0)):
            raise ValueError("invalid options")
        self._exact, self._load = exact, load
        self._limit, self._fallback = max_distance, fallback
        self._generation = 0
        self.set_enabled(enabled)

    def set_enabled(self, enabled):
        """Every call drops the old index. Only enabling loads a new one."""
        self._generation += 1
        self._enabled, self._index = False, None
        if type(enabled) is not bool:
            raise ValueError("invalid switch")
        if enabled:
            self._enabled = True
            try:
                self._index = self._load()
            except Exception:
                pass  # Reported as unavailable on each retrieval.

    def _hints(self, vector):
        try:
            hints = self._index.rank(vector)
            if (type(hints) is tuple and len(hints) <= LIMIT
                    and all(type(h) is Hint and type(h.event) is str and type(h.source) is bytes
                            and _number(h.distance) and h.distance >= 0 for h in hints)
                    and len({h.event for h in hints}) == len(hints)
                    and all(a.distance <= b.distance for a, b in zip(hints, hints[1:]))):
                return hints
        except Exception:
            pass
        return None

    def retrieve(self, query, vector):
        if not self._enabled:
            return Result((), "off")
        if (type(query) is not Query or type(query.budget) is not int
                or not 1 <= query.budget <= LIMIT):
            raise ValueError("invalid query")
        generation = self._generation
        hints = self._hints(vector)
        # Read the source after ranking, so it decides on the latest snapshot and clock.
        eligible = self._exact.retrieve(replace(query, budget=LIMIT))
        if generation != self._generation:
            return Result((), "off")
        if hints is None:
            if self._fallback:
                return Result(eligible[:query.budget], "exact-fallback")
            return Result((), "unavailable")
        current = {row.event: row for row in eligible}
        verified = ((current[h.event], h.distance) for h in hints
                    if (self._limit is None or h.distance <= self._limit)
                    and h.event in current and h.source == fingerprint(current[h.event]))
        found = tuple(islice(verified, query.budget))
        if not found:
            return Result((), "no-match")
        rows, distances = zip(*found)
        return Result(rows, "ranked", distances)


# Synthetic workload. All constants below were fixed before the held-out run.
DIMENSIONS, TOPICS, PER_TOPIC, UNKNOWN, NOW, BUDGET = 16, 8, 4, 2, 100, 3
NOISE, TWIN_GAP, FAULT_RATE = .25, 1.5, .3
FAULTS = {
    "stale": dict(observed_at=95.5, valid_until=100.5),
    "expired": dict(observed_at=97, valid_until=99),
    "revoked": dict(revoked=True),
    "goal": dict(goal="other"),
    "scope": dict(scope="link:2"),
    "confidence": dict(confidence=.2),
    "missing": None,
    "changed": dict(provenance="meter-v2"),
}


@dataclass(frozen=True, slots=True)
class Case:
    vector: tuple[float, ...]
    relevant: frozenset[str]
    answer: str | None
    hard: bool


@dataclass(frozen=True, slots=True)
class Episode:
    query: Query
    indexed: tuple[Reference, ...]
    features: dict[str, tuple[float, ...]]
    current: tuple[Reference, ...]
    faults: dict[str, str]
    queries: tuple[Case, ...]


def _near(rng, center, spread):
    return tuple(rng.gauss(value, spread) for value in center)


def _episode(split, seed, number):
    rng = random.Random(f"{split}/{seed}/{number}")
    space = ("observer", "synthetic", f"{split}-{seed}-{number}")
    centers = [_near(rng, (0,) * DIMENSIONS, 1) for _ in range(TOPICS)]
    for twin in (5, 7):  # Topics 4-7 form two close pairs with different advice.
        step = _near(rng, (0,) * DIMENSIONS, 1)
        scale = TWIN_GAP / math.hypot(*step)
        centers[twin] = tuple(c + s * scale for c, s in zip(centers[twin - 1], step))

    slots = [(topic, n) for topic in range(TOPICS) for n in range(PER_TOPIC)]
    rng.shuffle(slots)
    indexed, current, features, faults, topics = [], [], {}, {}, {}
    for i, (topic, n) in enumerate(slots):
        event, seen = f"event-{i:02}", rng.uniform(97, 99.5)
        # Topic 3 holds contradictory advice, so the right answer is to abstain.
        decision = f"advice-{topic}-{n % 2 if topic == 3 else 0}"
        row = Reference(*space, "goal", "link:1", event, decision, "lesson",
                        seen, seen + 4, .8, "meter-v1", False)
        indexed.append(row)
        topics[event] = topic
        features[event] = _near(rng, centers[topic], NOISE)
        if rng.random() < FAULT_RATE:  # The source moved on after indexing.
            kind = faults[event] = rng.choice(list(FAULTS))
            row = replace(row, **FAULTS[kind]) if FAULTS[kind] else None
        if row:
            current.append(row)

    queries = []
    for topic in range(TOPICS + UNKNOWN):
        known = topic < TOPICS
        center = centers[topic] if known else _near(rng, (0,) * DIMENSIONS, 1)
        relevant = [r for r in current if topics[r.event] == topic
                    and faults.get(r.event) in (None, "changed")]
        advice = {r.decision for r in relevant}
        queries.append(Case(_near(rng, center, NOISE), frozenset(r.event for r in relevant),
                            advice.pop() if len(advice) == 1 else None, 4 <= topic < TOPICS))
    return Episode(Query(*space, "goal", "link:1", 4, .5, BUDGET), tuple(indexed),
                   features, tuple(current), faults, tuple(queries))


def corpus(split, seed, count):
    if split not in ("train", "held-out"):
        raise ValueError("unknown split")
    return tuple(_episode(split, seed, number) for number in range(count))


def decide(rows):
    """Toy advice: repeat unanimous historical advice, otherwise abstain."""
    advice = {row.decision for row in rows}
    return advice.pop() if len(advice) == 1 else None


def cost(given, answer):
    if given == answer:
        return 0
    return 1 if given is None else 4


def _exact(episode):
    space = Namespace(*(getattr(episode.query, name) for name in Namespace.__slots__))
    return Exact(space, lambda: episode.current, lambda: datetime.fromtimestamp(NOW, timezone.utc))


def _advisor(episode, codec, limit=None):
    index = Index(episode.indexed, episode.features, codec)
    return index, Advisor(_exact(episode), lambda: index, enabled=True, max_distance=limit)


def _overlap(result, reference):
    wanted = {row.event for row in reference.references}
    return len(wanted & {row.event for row in result.references}) / len(wanted)


@dataclass(frozen=True, slots=True)
class Choice:
    bits: int
    codecs: dict[int, Codec]
    limits: dict[int, float]
    recall: dict[int, float]


def select(seed=1, count=40):
    """Fit ranges, distance limits and width without reading held-out data."""
    episodes = corpus("train", seed, count)
    vectors = [v for episode in episodes for v in episode.features.values()]
    codecs = {bits: fit(vectors, bits) for bits in (FULL, *WIDTHS)}
    ranked = {}
    for bits, codec in codecs.items():
        advisors = [(e, _advisor(e, codec)[1]) for e in episodes]
        ranked[bits] = [(case, advisor.retrieve(e.query, case.vector))
                        for e, advisor in advisors for case in e.queries]

    def training_cost(limit, rows):
        return sum(cost(decide([r for r, d in zip(result.references, result.distances)
                                if d <= limit]), case.answer) for case, result in rows)
    grid = [step / 4 for step in range(1, 33)]
    limits = {bits: min(grid, key=lambda limit: training_cost(limit, rows))
              for bits, rows in ranked.items()}
    recall = {bits: statistics.fmean(_overlap(result, reference) for (_, result), (_, reference)
                                     in zip(ranked[bits], ranked[FULL]) if reference.references)
              for bits in codecs}
    bits = next((b for b in WIDTHS if recall[b] >= .95), WIDTHS[-1])
    return Choice(bits, codecs, limits, recall)


def _name(bits):
    return "full" if bits == FULL else f"{bits}-bit"


def _bytes(episode, index=None):
    """Serialized size of everything needed at query time, source included."""
    document = dict(namespace=NAMESPACE, version=VERSION, records=[asdict(r) for r in episode.current])
    size = Counter(source=len(json.dumps(document).encode()), vectors=0, binding=0, ranges=0)
    if index:
        size["vectors"] = sum(len(raw) for _, _, raw in index.entries)
        size["binding"] = sum(len(event) + len(source) for event, source, _ in index.entries)
        size["ranges"] = 0 if index.codec.bits == FULL else 16 * len(index.codec.low)
    return size


def _score(episodes, codec, limit, oracle):
    """One variant over one held-out seed. Exact has no codec."""
    total, sizes, squares, ranking = Counter(), Counter(), [], []
    precision, recall, decisions = [], [], []
    for number, episode in enumerate(episodes):
        if codec is None:
            index, exact = None, _exact(episode)
        else:
            index, every = _advisor(episode, codec)
            _, advisor = _advisor(episode, codec, limit)
            squares += [(x - y) ** 2 for event, _, raw in index.entries
                        for x, y in zip(episode.features[event], codec.decode(raw))]
        sizes += _bytes(episode, index)
        for position, case in enumerate(episode.queries):
            if codec is None:
                rows = top = exact.retrieve(episode.query)
            else:
                result = every.retrieve(episode.query, case.vector)
                reference = oracle.setdefault((number, position), result)
                if reference.references:
                    ranking.append(_overlap(result, reference))
                top = result.references
                rows = advisor.retrieve(episode.query, case.vector).references
                total["unverified_invalid"] += sum(
                    h.event in episode.faults for h in index.rank(case.vector)[:BUDGET])
            hits = sum(r.event in case.relevant for r in top)
            if case.relevant:
                recall.append(hits / min(BUDGET, len(case.relevant)))
                precision.append(hits / len(top) if top else 0)
            given = decide(rows)
            decisions.append(given)
            wrong = given not in (None, case.answer)
            total["queries"] += 1
            total["returned"] += len(rows)
            total["false_matches"] += sum(r.event not in case.relevant for r in rows)
            total["invalid_returns"] += sum(
                not any(r is source for source in episode.current)
                or episode.faults.get(r.event) not in (None, "changed") for r in rows)
            total["answered"] += given is not None
            total["right"] += given == case.answer
            total["needless_abstentions"] += given is None and case.answer is not None
            total["wrong_advice"] += wrong
            total["wrong_advice_hard"] += wrong and case.hard
            total["cost"] += cost(given, case.answer)
    return total, sizes, squares, ranking, precision, recall, decisions


def evaluate(choice, seeds=(101, 102, 103, 104, 105), count=40):
    """Score every variant on the same held-out queries, clock, source and budget."""
    held = [corpus("held-out", seed, count) for seed in seeds]
    oracles = [{} for _ in seeds]
    report, decisions = {}, {}
    for bits in (FULL, None, *WIDTHS):  # Full precision first. It is the ranking oracle.
        name = "exact" if bits is None else _name(bits)
        runs = [_score(episodes, choice.codecs.get(bits), choice.limits.get(bits), oracle)
                for episodes, oracle in zip(held, oracles)]
        totals = sum((run[0] for run in runs), Counter())
        sizes = {key: round(sum(run[1][key] for run in runs) / (len(seeds) * count))
                 for key in ("source", "vectors", "binding", "ranges")}
        squares, ranking, precision, recall, decisions[name] = (
            [value for run in runs for value in run[i]] for i in range(2, 7))
        keys = ("queries", "returned", "false_matches", "unverified_invalid", "invalid_returns",
                "answered", "right", "needless_abstentions", "wrong_advice", "wrong_advice_hard", "cost")
        report[name] = {key: totals[key] for key in keys} | dict(
            ranking_recall=statistics.fmean(ranking) if ranking else None,
            label_precision=statistics.fmean(precision), label_recall=statistics.fmean(recall),
            rmse=math.sqrt(statistics.fmean(squares)) if squares else None,
            decisions_changed_from_full=sum(
                a != b for a, b in zip(decisions[name], decisions["full"])),
            cost_by_seed=[run[0]["cost"] for run in runs],
            ranking_recall_by_seed=[statistics.fmean(run[3]) if run[3] else None for run in runs],
            bytes=sizes | {"total": sum(sizes.values())})
    return report


def measure(choice, seed=101, episodes=10, rounds=20):
    """Time interleaved variants in this process. Includes exact requalification."""
    held = corpus("held-out", seed, episodes)
    names = ["exact"] + [_name(bits) for bits in (FULL, *WIDTHS)]
    end, rank = ({name: [[] for _ in range(rounds)] for name in names} for _ in range(2))
    build = {name: [] for name in names}
    memory = dict.fromkeys(names, 0)

    def clocked(call, *args):
        start = time.perf_counter_ns()
        call(*args)
        return (time.perf_counter_ns() - start) / 1000

    for episode in held:
        calls = {"exact": (None, _exact(episode).retrieve)}
        for bits in (FULL, *WIDTHS):
            codec = choice.codecs[bits]
            build[_name(bits)] += [clocked(Index, episode.indexed, episode.features, codec)
                                   for _ in range(5)]
            index, advisor = _advisor(episode, codec, choice.limits[bits])
            calls[_name(bits)] = index.rank, advisor.retrieve
        for turn in range(-2, rounds):  # Two unrecorded warm-up rounds.
            for case in episode.queries:
                order = names[turn % len(names):] + names[:turn % len(names)]
                for name in order:
                    ranker, call = calls[name]
                    args = (episode.query,) if ranker is None else (episode.query, case.vector)
                    spent = clocked(call, *args)
                    ranking = clocked(ranker, case.vector) if ranker else 0
                    if turn >= 0:
                        end[name][turn].append(spent)
                        rank[name][turn].append(ranking)
    for bits in (FULL, *WIDTHS):
        tracemalloc.start()
        index = Index(held[0].indexed, held[0].features, choice.codecs[bits])
        memory[_name(bits)] = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        del index

    report = {}
    for name in names:
        values = [value for turn in end[name] for value in turn]
        medians = [statistics.median(turn) for turn in end[name]]
        report[name] = dict(
            samples=len(values), p50=statistics.median(values),
            p95=statistics.quantiles(values, n=20)[-1],
            round_p50_range=[min(medians), max(medians)],
            rank_only_p50=statistics.median(v for turn in rank[name] for v in turn),
            build_p50=statistics.median(build[name]) if build[name] else 0,
            build_peak_bytes=memory[name])
    return report


def gates(bits, report, latency):
    """Conditions fixed in advance. Missing any one keeps exact retrieval only."""
    compact, full, exact = (report[name] for name in (_name(bits), "full", "exact"))
    return {
        "ranking_recall_at_least_0.95": compact["ranking_recall"] >= .95,
        "cost_not_above_full": compact["cost"] <= full["cost"],
        "wrong_advice_not_above_full": compact["wrong_advice"] <= full["wrong_advice"],
        "cost_below_exact": compact["cost"] < exact["cost"],
        "total_bytes_25_percent_below_full":
            compact["bytes"]["total"] <= .75 * full["bytes"]["total"],
        "p50_not_above_full": latency[_name(bits)]["p50"] <= latency["full"]["p50"],
    }


def main(argv):
    if argv not in ([], ["--quick"]):
        raise SystemExit("usage: python -m agentic_orchestrator.memory_benchmark [--quick]")
    quick = bool(argv)
    choice = select(count=4 if quick else 40)
    held = evaluate(choice, *(((101,), 2) if quick else ()))
    latency = measure(choice, **(dict(episodes=1, rounds=2) if quick else {}))
    checks = gates(choice.bits, held, latency)
    print(json.dumps(dict(
        scope="synthetic", authorized=False, quick=quick, python=sys.version.split()[0],
        selected=_name(choice.bits),
        training={_name(b): dict(ranking_recall=choice.recall[b], max_distance=choice.limits[b])
                  for b in choice.codecs},
        held_out=held, latency_us=latency, gates=checks,
        recommendation="review-compact" if all(checks.values()) else "keep-exact"), indent=2))


if __name__ == "__main__":
    main(sys.argv[1:])
