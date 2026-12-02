"""Hash the visible final answer, excluding fixture-specific HTTP and focused element IDs."""
import argparse
import hashlib
import json
from pathlib import Path


def read_digests(path):
    with path.open() as log:
        rows = [json.loads(line) for line in log]
    if len(rows) != 60 or len({row["id"] for row in rows}) != 60 or any(row.get("error") for row in rows):
        raise ValueError(f"Expected 60 completed, distinct cases in {path}")
    return {
        row["id"]: hashlib.sha256(json.dumps(
            row["last"]["render"], ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        for row in rows
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("static", type=Path)
    parser.add_argument("hybrid", type=Path)
    args = parser.parse_args()
    left = read_digests(args.static)
    right = read_digests(args.hybrid)
    if left.keys() != right.keys():
        raise ValueError("The two variants must contain the same case IDs.")
    print("id\tstatic_final_sha256\thybrid_final_sha256\tidentical")
    for ident in sorted(left):
        print(f"{ident}\t{left[ident]}\t{right[ident]}\t{int(left[ident] == right[ident])}")


if __name__ == "__main__":
    main()
