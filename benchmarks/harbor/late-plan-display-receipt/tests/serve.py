"""Start the pinned application's real HTTP routes using a synthetic service clock."""

import socket
import sys
from pathlib import Path

from uvicorn import Config, Server


def main():
    db, clock_path, address, listener_fd, *hospital_url = sys.argv[1:]
    from continucare_v2 import store

    def now():
        return Path(clock_path).read_text(encoding="ascii").strip()

    # The pinned app takes write/signing times from this existing UTC helper.
    store.utc_now = now
    from continucare_v2.handoff import HospitalReader
    from continucare_v2.pilot import create_pilot_app

    hospital = HospitalReader(hospital_url[0]) if hospital_url else None
    app = create_pilot_app(Path(db), origin=address, hospital=hospital)
    with socket.socket(fileno=int(listener_fd)) as listener:
        Server(Config(app, log_level="error")).run(sockets=[listener])


if __name__ == "__main__":
    main()
