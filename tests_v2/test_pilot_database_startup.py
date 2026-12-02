import multiprocessing

from continucare_v2.pilot_store import PilotStore


def open_worker(path, gate, worker):
    gate.wait(timeout=20)
    store = PilotStore(path)
    store.issue_staff(f"合成护士 {worker}", "nurse")


def test_concurrent_cold_start_preserves_each_workers_first_write(tmp_path):
    context = multiprocessing.get_context("spawn")
    path = tmp_path / "new-hospital.sqlite"
    gate = context.Barrier(6)
    workers = [context.Process(target=open_worker, args=(path, gate, i)) for i in range(6)]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(25)
        assert [worker.exitcode for worker in workers] == [0] * len(workers)
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(5)
    with PilotStore(path).tx() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert db.execute("SELECT count(*) FROM staff_roles WHERE kind='nurse'").fetchone()[0] == len(workers)
