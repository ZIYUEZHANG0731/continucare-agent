"""Use the original worker meter with optional serial write admission."""

import json
import os
import sys
from collections import defaultdict
from contextlib import contextmanager, nullcontext
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from threading import Lock
from time import monotonic

BASE_SCRIPT = Path(__file__).resolve().parent.parent / "worker_server.py"
SPEC = spec_from_file_location("capacity_original_worker", BASE_SCRIPT)
BASE = module_from_spec(SPEC)
SPEC.loader.exec_module(BASE)


def create():
    application = BASE.create()
    enabled = os.environ["CONTINUCARE_BENCH_SERIAL_WRITES"] == "1"
    directory = Path(os.environ["CONTINUCARE_BENCH_DIRECTORY"])
    original = BASE.pilot.PilotStore.tx
    gate = Lock()
    waits = defaultdict(list)

    @contextmanager
    def measured_tx(store, *, write=False, timeout=5):
        if not write:
            with original(store, write=False, timeout=timeout) as database:
                yield database
            return
        started = monotonic()
        with gate if enabled else nullcontext():
            waits[BASE.OPERATION.get()].append((monotonic() - started) * 1000)
            with original(store, write=True, timeout=timeout) as database:
                yield database

    BASE.pilot.PilotStore.tx = measured_tx

    async def measured(scope, receive, send):
        async def evidence(message):
            if message["type"] == "lifespan.shutdown.complete":
                (directory / f"writer-gate-{os.getpid()}.json").write_text(json.dumps(waits))
            await send(message)

        await application(scope, receive, evidence if scope["type"] == "lifespan" else send)

    return measured


if __name__ == "__main__":
    BASE.serve(int(sys.argv[1]), int(sys.argv[2]))
