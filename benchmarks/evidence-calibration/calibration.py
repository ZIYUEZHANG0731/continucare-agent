"""Offline, common-random-number trials for the optional evidence-recovery tie-break."""
import argparse
import hashlib
import json
import math
import random
from collections import Counter, deque
from dataclasses import dataclass
from itertools import product
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROTOCOL = json.loads((ROOT / "protocol.json").read_text())
KINDS = ("record", "followup")
SPLITS = ("train", "calibration", "final")
GRID = list(product((16, 32), (4, 8), (1.28, 1.645)))


def seed_value(*parts):
    return int.from_bytes(hashlib.sha256(json.dumps(parts).encode()).digest()[:16], "big")


@dataclass(frozen=True)
class Event:
    initial: tuple
    potential: tuple
    elapsed: int

    def oriented(self, mirror):
        return Event(self.initial[::-1], self.potential[::-1], self.elapsed) if mirror else self


def generate(split, index, family):
    """Potential outcomes for both sources are drawn before any strategy acts."""
    rng = random.Random(seed_value(PROTOCOL[split + "_seed"], index, family))
    n_forced = 4 if family == "sparse" else rng.choice((22, 26, 30, 34))
    coverage = (.95, .95)
    learned = (.15, .90)
    future = learned
    if family == "noisy":
        learned = future = (.38, .73)
    elif family == "drift":
        future = learned[::-1]
    elif family == "empty":
        learned = future = (.43, .93)
        coverage = (.96, .07)
    elif family == "biased":
        learned, future = (.06, .96), (.92, .10)
    elif family == "neutral":
        learned = future = (.60, .60)
    forced = [i % 2 for i in range(n_forced)]
    rng.shuffle(forced)
    # One service may be reachable while the other is down. Only retrying the latter
    # can create a natural training observation. The source orientation is mirrored later.
    def event(which, rates):
        initial = ["live", "live"] if which == -1 else ["offline", "offline"]
        if which in (0, 1):
            initial[1 - which] = "live"
        if family == "loaded":
            for i in range(2):
                if rng.random() < .27:
                    initial[i] = "busy"
        result = []
        for i in range(2):
            live = rng.random() < rates[i]
            match = rng.random() < coverage[i]
            result.append("offline" if not live else "cited" if match else "empty")
        elapsed = rng.randint(5, 12)
        return Event(tuple(initial), tuple(result), elapsed)

    history = [event(i, learned) for i in forced]
    history.append(event(-1, learned))
    evaluation = []
    for i in range(10):
        if i in (3, 7):
            # Refresh from a forced outcome during the evaluation period, at the current rate.
            evaluation.append(event(rng.randrange(2), future))
        evaluation.append(event(None, future))
    return history, evaluation


def interval(successes, n, z):
    p = successes / n
    den = 1 + z**2 / n
    center = (p + z**2 / (2 * n)) / den
    delta = z * math.sqrt(p * (1 - p) / n + z**2 / (4 * n*n)) / den
    return center - delta, center + delta


class SourceSamples:
    """Retain service observations only. All callers in this rehearsal are sequential."""
    def __init__(self, size, clock):
        self.clock = clock
        self.samples = {k: deque(maxlen=size) for k in KINDS}

    def observe(self, source, state):
        if state in ("offline", "live"):
            self.samples[source].append((self.clock(), state == "live"))

    def discard(self, source):
        self.samples[source].clear()

    def recent(self, source):
        samples = self.samples[source]
        while samples and samples[0][0] < self.clock() - 600:
            samples.popleft()
        return samples


class StrictMemory(SourceSamples):
    def __init__(self, clock):
        super().__init__(4, clock)

    def preferred(self):
        sources = [self.recent(k) for k in KINDS]
        if any(len(samples) != 4 for samples in sources):
            return None
        hits = [sum(ok for _, ok in samples) for samples in sources]
        return "followup" if hits == [0, 4] else "record" if hits == [4, 0] else None


class WilsonMemory(SourceSamples):
    def __init__(self, params, clock):
        size, self.minimum, self.z = params
        super().__init__(size, clock)

    def preferred(self):
        bounds = []
        for k in KINDS:
            samples = self.recent(k)
            if len(samples) < self.minimum:
                return None
            bounds.append(interval(sum(ok for _, ok in samples), len(samples), self.z))
        if bounds[1][0] > bounds[0][1]:
            return "followup"
        if bounds[0][0] > bounds[1][1]:
            return "record"
        return None


def projected(event, memory):
    candidates = [i for i, status in enumerate(event.initial) if status == "offline"]
    preferred = memory.preferred() if memory and len(candidates) == 2 else None
    target = KINDS.index(preferred) if preferred else next(iter(candidates), None)
    states = ["cited" if state == "live" else state for state in event.initial]
    if target is not None:
        states[target] = event.potential[target]
        status = "offline" if states[target] == "offline" else "live"
        if memory:
            if len(candidates) == 1:
                memory.observe(KINDS[target], status)
            elif preferred == KINDS[target] and status != "live":
                memory.discard(KINDS[target])
    return target, states, bool(preferred)


def score(events, policy, params, now):
    def clock():
        return now[0]
    memory = None if policy == "fixed" else StrictMemory(clock) if policy == "strict" else WilsonMemory(params, clock)
    history, evaluation = events
    total = Counter()
    for phase, sub in (("history", history), ("evaluation", evaluation)):
        for event in sub:
            now[0] += event.elapsed
            target, states, preferred = projected(event, memory)
            total["requests"] += 1
            total["repairs"] += int(target is not None)
            reads = sum(s != "busy" for s in event.initial) + int(target is not None)
            total["reads"] += reads
            total["budget_violations"] += int(reads > 3)
            if phase != "evaluation" or event.initial != ("offline", "offline"):
                continue
            total["duals"] += 1
            total["cited"] += int("cited" in states)
            total["reachable"] += int(any(s in ("cited", "empty") for s in states))
            total["empty"] += int("empty" in states)
            total["preferred"] += preferred
    return total


def per_case(split, policy, params=()):
    rows = []
    n = PROTOCOL["independent_episodes_per_family_orientation"][SPLITS.index(split)]
    now = [0.0]
    for i in range(n):
        episode = {}
        for family in PROTOCOL["families"]:
            events = generate(split, i, family)
            merged = Counter()
            for mirror in (False, True):
                oriented = [[event.oriented(mirror) for event in phase] for phase in events]
                merged.update(score(oriented, policy, params, now))
            episode[family] = merged
        rows.append(episode)
    return rows


def sums(rows):
    return {family: sum((row[family] for row in rows), Counter()) for family in PROTOCOL["families"]}


def lower_bound(rows, baseline, bootstrap):
    # Resample the independent episode index as a block, keeping paired outcomes,
    # mirror orientations and families together.
    data = []
    for now, old in zip(rows, baseline, strict=True):
        a,b = sum(now.values(), Counter()),sum(old.values(), Counter())
        assert a["duals"] == b["duals"]
        data.append((a["cited"]-b["cited"],a["duals"]))
    estimates = []
    for indices in bootstrap:
        diff = sum(data[i][0] for i in indices)
        n = sum(data[i][1] for i in indices)
        estimates.append(diff / n)
    estimates.sort()
    return estimates[int(len(estimates)*.025)]


def resamples(split, count):
    rng = random.Random(seed_value("paired-resampling-v1", split))
    return [rng.choices(range(count), k=count) for _ in range(1000)]


def train():
    strict = per_case("train", "strict")
    bootstrap = resamples("train", len(strict))
    scored = []
    for variant in GRID:
        rows = per_case("train", "wilson", variant)
        scored.append((lower_bound(rows, strict, bootstrap), *variant))
    selected = max(scored, key=lambda row: (row[0], -row[1], row[2], row[3]))
    return {"training_objective": "paired_bootstrap_2.5pct_citation_lift_vs_strict", "selected": selected[1:],
            "grid": [{"params": list(s[1:]), "lower": s[0]} for s in scored]}


def evaluate(split, params):
    rows = {policy: per_case(split, policy, params) for policy in ("fixed", "strict", "wilson")}
    bootstrap = resamples(split, len(rows["fixed"]))
    stats = {p: sums(r) for p,r in rows.items()}
    bounds = {p: lower_bound(rows["wilson"], rows[p], bootstrap) for p in ("fixed", "strict")}
    def adjudicate(policy, reference, lifts):
        groups = {}
        rejected = []
        for family in PROTOCOL["families"]:
            a = stats[policy][family]
            b = stats[reference][family]
            difference = a["cited"] - b["cited"]
            groups[family] = {"diff": difference, "duals": a["duals"]}
            if difference / a["duals"] < -0.02:
                rejected.append(family)
        failures = sum(counts["budget_violations"] for counts in stats[policy].values())
        passed = min(lifts.values()) > 0 and not rejected and failures == 0
        return {"lower_lift": lifts, "family_differences": groups, "family_regressions": rejected,
                "resource_violations": failures, "gate": "passed" if passed else "rejected"}

    strict_bound = lower_bound(rows["strict"], rows["fixed"], bootstrap)
    return {
        "split": split, "selected": params, "stats": stats,
        "wilson_vs_strict": adjudicate("wilson", "strict", bounds),
        "strict_vs_fixed": adjudicate("strict", "fixed", {"fixed": strict_bound}),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("split", choices=SPLITS)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--locked-training", type=Path)
    args = parser.parse_args()
    if args.split == "train":
        if args.locked_training:
            parser.error("training does not take a previous model")
        result = train()
    else:
        if not args.locked_training:
            parser.error("calibration/final requires the frozen training artifact")
        trained = json.loads(args.locked_training.read_bytes())
        if trained.get("protocol_sha256") != hashlib.sha256((ROOT / "protocol.json").read_bytes()).hexdigest():
            parser.error("training artifact was produced against a different protocol")
        if tuple(trained.get("selected", ())) not in GRID:
            parser.error("training artifact has an unknown parameter combination")
        result = evaluate(args.split, trained["selected"])
        result["training_sha256"] = hashlib.sha256(args.locked_training.read_bytes()).hexdigest()
    result["protocol_sha256"] = hashlib.sha256((ROOT/"protocol.json").read_bytes()).hexdigest()
    with args.output.open("x", encoding="utf-8") as dest:
        json.dump(result, dest, ensure_ascii=False, sort_keys=True, indent=2)
        dest.write("\n")
    message = {"split": args.split, "selected": result["selected"]}
    if args.split != "train":
        for comparison in ("wilson_vs_strict", "strict_vs_fixed"):
            message[comparison] = result[comparison]["gate"]
    print(json.dumps(message))


if __name__ == "__main__":
    main()
