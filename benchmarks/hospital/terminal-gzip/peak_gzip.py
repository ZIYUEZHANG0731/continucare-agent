"""Counterbalanced peak test of three gzip settings with one application checkout."""

import argparse
import asyncio
import copy
import json
import shutil
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from time import thread_time
from unittest.mock import patch

import peak

from continucare_v2 import pilot_terminal_gzip
from continucare_v2.pilot import create_pilot_app
from continucare_v2.pilot_store import PilotStore

MODES = (0, 1, 5)


class MeteredPeak(peak.Peak):
    def __init__(self, *args):
        super().__init__(*args)
        self.wire = defaultdict(list)

    async def request(self, actor, op, path, **options):
        reply = await super().request(actor, op, path, **options)
        self.wire[op].append(reply.num_bytes_downloaded)
        return reply

    def summary(self):
        value = super().summary()
        for op, samples in self.wire.items():
            value["operations"][op]["wire_body_bytes"] = sum(samples)
        return value


async def compare(args, root):
    original = root / "original.sqlite"
    fixture = peak.fixture(PilotStore(original), args.roles // 10, args.rounds)
    measurements = []
    sequence = (MODES, MODES[::-1])
    for block, order in enumerate(sequence, 1):
        for level in order:
            folder = root / f"block-{block}-level-{level}"
            folder.mkdir()
            shutil.copy2(original, folder / "ward.sqlite")
            compression_ms = []
            original_compress = pilot_terminal_gzip.compress

            def compress(*args, operation=original_compress, samples=compression_ms, **kwargs):
                start = thread_time()
                try:
                    return operation(*args, **kwargs)
                finally:
                    samples.append((thread_time() - start) * 1000)

            def app(path, *, origin, level=level):
                return create_pilot_app(path, origin=origin, terminal_gzip_level=level)

            with (
                patch.object(peak, "Peak", MeteredPeak),
                patch.object(peak, "fixture", lambda *_: copy.deepcopy(fixture)),
                patch.object(peak, "create_pilot_app", app),
                patch.object(pilot_terminal_gzip, "compress", compress),
            ):
                result = await peak.measure(args.roles, args.rounds, 5.0, folder)
            measurements.append({"block": block, "gzip_level": level,
                                 "compression_cpu_ms": peak.quantiles(compression_ms), **result})
            payload = {"orders": sequence, "measurements": measurements}
            args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            print(f"block {block}, gzip {level}: {result['failures']}", flush=True)
            await asyncio.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roles", type=int, choices=(10, 20, 120), default=120)
    parser.add_argument("--rounds", type=int, choices=(1, 3), default=3)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="continucare-gzip-peak-") as root:
        asyncio.run(compare(args, Path(root)))


if __name__ == "__main__":
    main()
