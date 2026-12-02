"""Run the frozen retrieval policy again on the speaker's clarification of their goal."""

import argparse
import hashlib
import json
from pathlib import Path

from retrieve import ENCODERS, HERE, TRAINING, embeddings, evaluate, neighbors, records


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reply-packet", type=Path, required=True)
    parser.add_argument("--frozen", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    packet = json.loads(args.reply_packet.read_text())
    # Gold labels are unavailable to inference. A placeholder is used only by the shared report writer.
    queries = [{"id": row["id"], "utterance": row["reply"], "family": "abstain", "fields": []} for row in packet]
    libraries = {name: records(HERE / (name + ".jsonl")) for name in TRAINING}
    dense = embeddings(list(dict.fromkeys(r["utterance"] for arm in (*libraries.values(), queries) for r in arm)), args.model)
    frozen = json.loads(args.frozen.read_text())
    report = {"frozen": hashlib.sha256(args.frozen.read_bytes()).hexdigest(), "input": packet, "arms": {}}
    for dataset, library in libraries.items():
        for method in ENCODERS:
            arm = dataset + "_" + method
            matched = neighbors(library, queries, method, dense)
            cases = evaluate(queries, matched, frozen["thresholds"][arm])["cases"]
            report["arms"][arm] = {c["id"]: c["predicted"] for c in cases}
    with args.output.open("x") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    main()
