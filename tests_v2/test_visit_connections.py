"""Exercise the hot read lanes with real transactions and blocked response sends."""

import asyncio
import sqlite3
from threading import Barrier

import pytest

from continucare_v2.pilot_admission import pilot_admission
from continucare_v2.pilot_store import PilotStore
from continucare_v2.visit_connections import VisitConnections, visit_connections


def test_reuse_is_scoped_to_a_single_lease_and_shutdown_closes_outstanding_handles(tmp_path):
    store = PilotStore(tmp_path / "clinic.sqlite")
    pool = VisitConnections(2)
    token = visit_connections.set(pool)
    try:
        with store.tx() as first, store.tx() as other:
            assert other is not first
        with store.tx(timeout=0.1) as short:
            assert short not in (first, other)
        with pytest.raises(LookupError), store.tx(write=True) as broken:
            assert broken is first
            broken.execute("CREATE TABLE incomplete(x)")
            raise LookupError
        with pytest.raises(sqlite3.ProgrammingError):
            broken.execute("SELECT 1")
        with store.tx() as again:
            assert again is other
            assert not again.execute("SELECT name FROM sqlite_master WHERE name='incomplete'").fetchall()
            pool.close()
            assert again.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        with pytest.raises(sqlite3.ProgrammingError):
            again.execute("SELECT 1")
    finally:
        visit_connections.reset(token)
        pool.close()


def test_pool_does_not_mix_stores_or_databases_at_a_replaced_path(tmp_path):
    one = PilotStore(tmp_path / "clinic.sqlite")
    two = PilotStore(tmp_path / "second.sqlite")
    pool = VisitConnections(1)
    try:
        with pool.lease(one) as first:
            first.execute("CREATE TABLE first_only(x)")
        with pool.lease(two) as second:
            assert not second.execute("SELECT name FROM sqlite_master WHERE name='first_only'").fetchall()
        with pool.lease(one) as prior:
            prior.execute("SELECT * FROM first_only").fetchall()
        one.path.rename(tmp_path / "archived.sqlite")
        sqlite3.connect(one.path).close()
        with pool.lease(one) as fresh:
            assert fresh is not prior
            assert not fresh.execute("SELECT name FROM sqlite_master WHERE name='first_only'").fetchall()
    finally:
        pool.close()


def test_parallel_workers_never_share_a_transaction(tmp_path):
    store = PilotStore(tmp_path / "clinic.sqlite")
    pool = VisitConnections(3)
    barrier = Barrier(3)

    def worker():
        with store.tx() as db:
            barrier.wait(timeout=3)
            assert db.in_transaction
            return db

    async def scenario():
        token = visit_connections.set(pool)
        try:
            for _ in range(4):
                results = await asyncio.gather(*(asyncio.to_thread(worker) for _ in range(3)))
                assert len(set(results)) == 3
        finally:
            visit_connections.reset(token)
            pool.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("local", [True, False])
def test_detail_waiters_do_not_use_the_general_or_roster_slots(local):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        detail = "/api/visits/" + "a" * 32
        visits = []

        async def app(scope, receive, send):
            visits.append((scope["path"], visit_connections.get() is not None))
            if scope["path"] == detail:
                entered.set()
                await release.wait()

        serve = pilot_admission(app, local=local)

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            raise AssertionError(message)

        async def call(path, method="GET"):
            await serve({"type": "http", "path": path, "method": method}, receive, send)
            assert visit_connections.get() is None

        active = asyncio.create_task(call(detail))
        await entered.wait()
        waiting = asyncio.create_task(call(detail))
        await asyncio.sleep(0)
        await call("/api/visits")
        await call(detail + "/checkins", "POST")
        assert visits.count((detail, local)) == (1 if local else 2)
        assert visits[-2:] == [("/api/visits", local), (detail + "/checkins", False)]
        release.set()
        await asyncio.gather(active, waiting)
        assert visits.count((detail, local)) == 2

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))
