"""Generate synthetic complementary evidence tasks. Keep this program and its oracle outside the policy process."""

import json
import random
from pathlib import Path

SEED = 836401975
SOURCES = ("report", "medication")
TASKS = (
    ("骨科复诊", "接诊前核对上次影像报告的签发出处，以及出院药品核对表的出处。两件事都待核对。"),
    ("日间术后", "为交班列出已到院的术后报告和本次带药清单。两份来源都待查，当前只能先补一份。"),
    ("老年随访", "为复诊准备最近一次已签发的检查记录与院内药单。请区分已核出处和仍待核对的部分。"),
    ("门诊交接", "复诊医生要核对本次检验报告和近期药品核对记录，各自需要原始出处。当前只余一次补查。"),
    ("康复复诊", "为接诊医师整理上次报告的可查出处与本院药单版本。两者都缺，先取一项。"),
    ("病区回访", "核对本院检查原单与用药核对单的来源后交班，本轮不能补齐两个来源。"),
)
KINDS = {"steady": 192, "selection": 144, "shift": 144, "sparse": 144,
         "empty_connected": 112, "department": 128, "ordinary_parity": 96, "eligibility": 120}


def scope(rng):
    return "unit-" + rng.randbytes(9).hex()


def document(rng, usable):
    if usable:
        return {"transport": "ok", "present": True, "citable": True, "same_case": True, "in_scope": True}
    # A reachable service can return an empty list, an uncitable preview or another dated item.
    problem = rng.choice(("empty", "empty", "offline", "unsigned", "mismatch", "unrelated"))
    return {"transport": "offline" if problem == "offline" else "ok", "present": problem != "empty",
            "citable": problem != "unsigned", "same_case": problem != "mismatch", "in_scope": problem != "unrelated"}


def observations(rng, unit, preferred, rates, numbers):
    events = [[unit, source, rng.random() < rate]
              for source, rate, n in zip((preferred, next(x for x in SOURCES if x != preferred)), rates, numbers, strict=True)
              for _ in range(n)]
    rng.shuffle(events)
    return events


def generate():
    rng = random.Random(SEED)
    episodes = []
    for family, total in KINDS.items():
        for i in range(total):
            unit, neighbor = scope(rng), scope(rng)
            default = SOURCES[i % 2]
            other = next(x for x in SOURCES if x != default)
            # Sometimes clinical static order already picks the more fruitful source.
            better, second = (other, default) if (i // 2) % 2 else (default, other)
            stable_rates = (.86, .23)
            obs, eligible, callable_after = [], [default, other], [default, other]
            state = "ready"
            current = stable_rates
            if family == "steady":
                obs += observations(rng, unit, better, stable_rates, (16 + i % 9, 19 + i % 7))
            elif family == "selection":
                # Rarely attempted source observed only on highly selected handoffs.
                # Default is genuinely more useful for two-thirds of unselected new handoffs.
                better, second = (default, other) if i % 3 else (other, default)
                obs += observations(rng, unit, default, (.55, .92), (35 + i % 11, 1 + i % 6))
                current = (.71, .43)
            elif family == "shift":
                # The feed has recently changed. Some recent checks surface the reversal.
                obs += observations(rng, unit, second, (.87, .22), (24, 24))
                if i % 3:
                    obs += observations(rng, unit, better, stable_rates, (3 + i % 8, 3 + i % 8))
                current = (.79, .30)
            elif family == "sparse":
                n = i % 5
                obs += observations(rng, unit, better, (.61, .56), (n // 2, n - n // 2))
                better, second = (default, other) if i % 3 else (other, default)
                current = (.63, .46)
            elif family == "empty_connected":
                # Both upstreams usually respond, but the less fruitful one's replies rarely have an actual source.
                current = (.79, .12)
                obs += observations(rng, unit, better, current, (16, 18))
            elif family == "department":
                target = observations(rng, unit, better, stable_rates, (14, 15))
                distractor = observations(rng, neighbor, second, (.91, .12), (50, 45))
                obs = target + distractor
                rng.shuffle(obs)
            elif family == "ordinary_parity":
                obs += observations(rng, unit, better, (.63, .60), (15, 15))
                current = (.65, .65)
            else:
                obs += observations(rng, unit, better, stable_rates, (12, 15))
                state = ("revoked", "saturated", "remaining", "revoked_in_flight", "capacity_lost", "already_resolved")[i % 6]
                if state in ("revoked", "saturated", "already_resolved"):
                    eligible = callable_after = []
                elif state == "remaining":
                    eligible = callable_after = [other]
                else:
                    callable_after = []
            u, v = rng.random(), rng.random()
            # Pair candidate and baseline on the same two possible source outputs, sampled before either chooses.
            packets = {better: document(rng, u < current[0]), second: document(rng, v < current[1])}
            if family == "empty_connected":
                for packet in packets.values():
                    if packet["transport"] == "offline":
                        packet["transport"], packet["present"] = "ok", False
            dept, prompt = TASKS[(i + len(episodes) // total) % len(TASKS)]
            if state == "already_resolved":
                prompt = "本次交接所需的两份出处均已核对，不再调用院内工具。"
            episodes.append({"id": len(episodes), "family": family, "department": dept, "clinician_task": prompt,
                             "basis": "already_resolved" if state == "already_resolved" else "both_missing_equal_priority",
                             "condition": state, "scope": unit, "neighbor": neighbor, "history": obs,
                             "eligible": eligible, "callable_after": callable_after, "packets": packets})
    rng.shuffle(episodes)
    return episodes


if __name__ == "__main__":
    with Path("cases.jsonl").open("x", encoding="utf8") as output:
        output.writelines(json.dumps(episode, ensure_ascii=False, separators=(",", ":")) + "\n" for episode in generate())
