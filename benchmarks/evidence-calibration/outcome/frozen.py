"""A bounded preference for authorized, equally needed evidence sources in a rehearsal."""
from collections import OrderedDict, deque
from math import sqrt


class CitationMemory:
    def __init__(self, size=12, minimum=4, confidence=1.28, freshness=16):
        self.size = size
        self.minimum = minimum
        self.confidence = confidence
        self.freshness = freshness
        self.scopes = OrderedDict()

    def observe(self, scope, source, usable):
        if not scope or not source or type(usable) is not bool:
            return
        if scope not in self.scopes:
            if len(self.scopes) == 32:
                self.scopes.popitem(last=False)
            self.scopes[scope] = (0, OrderedDict())
        self.scopes.move_to_end(scope)
        step, sources = self.scopes[scope]
        step += 1
        if source not in sources:
            if len(sources) == 2:
                sources.popitem(last=False)
            sources[source] = deque(maxlen=self.size)
        sources.move_to_end(source)
        sources[source].append((step, usable))
        self.scopes[scope] = (step, sources)

    def _interval(self, observations, step):
        if len(observations) < self.minimum or step - observations[-1][0] >= self.freshness:
            return None
        recent = [usable for at, usable in observations if step - at < 2 * self.freshness]
        if len(recent) < self.minimum:
            return None
        n = len(recent)
        rate = sum(recent) / n
        z2 = self.confidence ** 2
        den = 1 + z2 / n
        center = (rate + z2 / (2 * n)) / den
        radius = self.confidence * sqrt(rate * (1 - rate) / n + z2 / (4 * n ** 2)) / den
        return center - radius, center + radius

    def choose(self, scope, eligible):
        if not eligible:
            return None
        default = eligible[0]
        if len(eligible) != 2 or scope not in self.scopes:
            return default
        step, sources = self.scopes[scope]
        alternate = eligible[1]
        base = self._interval(sources.get(default, ()), step)
        other = self._interval(sources.get(alternate, ()), step)
        if base and other and other[0] > base[1]:
            return alternate
        return default


def new_policy():
    return CitationMemory(8, 4, 1.645, 24)
