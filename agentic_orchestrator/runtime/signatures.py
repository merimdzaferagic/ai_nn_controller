"""What a person said about one exact suggestion. A word counts for that suggestion only, and for no later one."""

from ..observation.metrics import _require

MAX_OPEN = 64


class Signatures:
    """Suggestions that wait for a person, and the answers. wake(goal view) starts the next review soon."""

    def __init__(self, hand_in, wake):
        self._hand_in, self._wake = hand_in, wake
        self._open, self._given = {}, {}

    def of(self, candidate):
        """Return (word, who said it), or None. Then it waits."""
        if candidate.id in self._given:
            return self._given[candidate.id]
        self._open[candidate.id] = candidate
        for table in (self._open, self._given):
            while len(table) > MAX_OPEN:
                del table[next(iter(table))]
        return None

    def answer(self, operator, mine, key, word):
        """Take the word of an operator about a suggestion that waits here."""
        candidate = self._open.get(key)
        if candidate is None:
            raise KeyError(key)
        self._wake(mine(candidate.goal))
        del self._open[key]
        self._given[key] = word, f"operator:{operator.name}"
        self._hand_in(candidate)    # the next review looks at the same suggestion again
        return {"candidate": key, "state": "waits for the next review"}

    def action(self, word=None, words=()):
        """Return the handler of an operator action. Without a fixed word the request brings the verdict."""
        async def handle(operator, request, mine):
            _require(request.keys() == {"action", "candidate"} | (set() if word else {"verdict"})
                     and type(request["candidate"]) is str and (word or request["verdict"] in words), "invalid request")
            return self.answer(operator, mine, request["candidate"], word or request["verdict"])
        return handle
