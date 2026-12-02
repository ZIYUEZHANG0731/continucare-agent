"""Capture field and compression sizes from ordinary terminal HTTP snapshots."""

import argparse
import gzip
import json
from collections import Counter
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import httpx
import peak

from continucare_v2.pilot_store import PilotStore


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def share_lists(payload, roster_indices=False):
    ids = {staff["id"]: index for index, staff in enumerate(payload["staff"])}
    groups = {}
    visits = []
    for row in payload["visits"]:
        entry = row.copy()
        eligible = tuple(entry.pop("eligible_owner_ids"))
        entry["eligible_owner_set"] = groups.setdefault(eligible, len(groups))
        visits.append(entry)
    shared = [[ids[account] for account in group] if roster_indices else list(group) for group in groups]
    return {**payload, "visits": visits, "eligible_owner_sets": shared}


def restore_lists(payload, roster_indices=False):
    groups = payload["eligible_owner_sets"]
    if roster_indices:
        groups = [[payload["staff"][index]["id"] for index in group] for group in groups]
    visits = []
    for row in payload["visits"]:
        entry = row.copy()
        entry["eligible_owner_ids"] = groups[entry.pop("eligible_owner_set")]
        visits.append(entry)
    return {key: value for key, value in {**payload, "visits": visits}.items() if key != "eligible_owner_sets"}


def size_report(response):
    payload = response.json()
    original = response.content
    assert json_bytes(payload) == original
    fields = Counter()
    for row in payload["visits"]:
        for field, value in row.items():
            fields[field] += len(json_bytes(field)) + len(json_bytes(value)) + 1
    field_rows = [{"name": name, "bytes": count, "pct": round(count / len(original) * 100, 2)}
                  for name, count in fields.most_common()]
    encodings = {}
    variants = {"original": original}
    for name, indices in (("shared_ids", False), ("shared_roster_indices", True)):
        packed = share_lists(payload, indices)
        assert restore_lists(packed, indices) == payload
        variants[name] = json_bytes(packed)
    for name, encoded in variants.items():
        timings, bytes_by_level = {}, {}
        for level in (1, 5, 9):
            runtime = []
            for _ in range(15):
                start = perf_counter()
                compressed = gzip.compress(encoded, compresslevel=level, mtime=0)
                runtime.append((perf_counter() - start) * 1000)
            assert gzip.decompress(compressed) == encoded
            bytes_by_level[str(level)] = len(compressed)
            timings[str(level)] = round(median(runtime), 3)
        encodings[name] = {"bytes": len(encoded), "gzip": bytes_by_level, "gzip_cpu_ms_p50": timings}
    timing_variants = {"original": lambda: json_bytes(payload),
                       "shared_ids": lambda: json_bytes(share_lists(payload)),
                       "shared_roster_indices": lambda: json_bytes(share_lists(payload, True))}
    for name, operation in timing_variants.items():
        measurements = []
        for _ in range(20):
            start = perf_counter()
            operation()
            measurements.append((perf_counter() - start) * 1000)
        encodings[name]["packing_and_json_ms_p50"] = round(median(measurements), 3)
    return {"status": response.status_code, "content_encoding": response.headers.get("content-encoding"),
            "content_length": response.headers.get("content-length"), "visits": len(payload["visits"]),
            "staff": len(payload["staff"]), "distinct_owner_sets": len(share_lists(payload)["eligible_owner_sets"]),
            "fields": field_rows, "encodings": encodings}


def capture(directory):
    scenarios = ((20, 300), (60, 300), (120, 0), (120, 300), (120, 800))
    evidence = []
    for roles, cases in scenarios:
        database = directory / f"work-{roles}-{cases}.sqlite"
        store = PilotStore(database)
        peak.BACKGROUND = cases
        rounds = peak.fixture(store, roles // 10, 3)
        terminal = rounds[0][0].lane.terminal
        with peak.server(database) as origin, httpx.Client(base_url=origin, trust_env=False) as client:
            header = {"Cookie": f"continucare_pilot={terminal.token}", "X-Continu-Actor": terminal.id,
                      "Accept-Encoding": "identity"}
            response = client.get(peak.TERMINAL, headers=header)
            response.raise_for_status()
            report = size_report(response)
            report.update(roles=roles, background=cases)
            evidence.append(report)
            print(f"Captured {roles} roles, {cases} background cases", flush=True)
    return evidence


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="continu-terminal-field-") as directory:
        data = capture(Path(directory))
    args.output.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
