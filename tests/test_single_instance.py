"""FOLIO single-owner enforcement: PostgreSQL session advisory lock on a dedicated connection.

Needs the isolated synthetic test database (same requirement as the other DB-backed tests)."""
import asyncio
import unittest
from types import SimpleNamespace

import psycopg

from auto_trader import single_instance as si
from auto_trader.database import connect


def _other_session_try_lock():
    with si._open() as conn:
        got = conn.execute("SELECT pg_try_advisory_lock(%s,%s)", (si.LOCK_CLASS, si.LOCK_OBJECT)).fetchone()[0]
        if got:
            conn.execute("SELECT pg_advisory_unlock(%s,%s)", (si.LOCK_CLASS, si.LOCK_OBJECT))
        return got


class SingleInstanceTests(unittest.TestCase):
    def tearDown(self):
        si.release()
        si._state = "unmanaged"

    def test_second_acquire_is_refused_without_touching_the_first(self):
        si.acquire()
        self.assertFalse(_other_session_try_lock())
        # a second process is simulated by a second independent session using the production code path
        first = si._connection
        si._connection, si._state = None, "unmanaged"
        with self.assertRaises(si.SingleInstanceError):
            si.acquire()
        self.assertTrue(si.allowed() or si._state == "unmanaged")
        si._connection, si._state = first, "held"
        si._verify()                       # first owner still holds it

    def test_release_frees_the_lock_for_a_restart(self):
        si.acquire()
        si.release()
        self.assertTrue(_other_session_try_lock())
        si._state = "unmanaged"
        si.acquire()                       # restart wins again
        si._verify()

    def test_database_unavailable_refuses_start(self):
        old = si.settings.postgres_port
        try:
            object.__setattr__(si.settings, "postgres_port", 9)
            with self.assertRaises(si.SingleInstanceError):
                si.acquire()
        except TypeError:
            self.skipTest("settings immutable")
        finally:
            object.__setattr__(si.settings, "postgres_port", old)

    def test_lock_connection_loss_fences_for_good_and_never_reacquires(self):
        si.acquire()
        stopped = []

        async def scenario():
            async def on_lost():
                stopped.append(True)
            si.CHECK_INTERVAL_SECONDS = 0.05
            si.start_watchdog(on_lost)
            pid = si._connection.info.backend_pid
            with connect() as admin:      # kill the owner session from the server side (network/db failure stand-in)
                with psycopg.connect(host=si.settings.postgres_host, port=si.settings.postgres_port, dbname=si.settings.postgres_db,
                                     user=si.settings.postgres_user, password=si.settings.postgres_password, autocommit=True) as k:
                    k.execute("SELECT pg_terminate_backend(%s)", (pid,))
            for _ in range(100):
                if not si.allowed():
                    break
                await asyncio.sleep(0.05)
            await si.stop_watchdog()
        try:
            asyncio.run(scenario())
        finally:
            si.CHECK_INTERVAL_SECONDS = 2.0
        self.assertFalse(si.allowed())
        self.assertEqual(stopped, [True])
        self.assertTrue(_other_session_try_lock())     # lock really gone; this process does not silently take it back
        self.assertFalse(si.allowed())

    def test_engine_never_starts_or_keeps_running_when_fenced(self):
        from auto_trader import runtime
        engine = runtime.engine

        async def scenario():
            si._state = "lost"
            self.assertFalse(await engine.start())
            self.assertFalse(engine.running)
        try:
            asyncio.run(scenario())
        finally:
            si._state = "unmanaged"

    def test_fenced_process_rejects_mutating_requests_only(self):
        from starlette.requests import Request
        from auto_trader.middleware import security_headers

        def request(method):
            return Request({"type": "http", "method": method, "path": "/paper-mvp/start", "headers": [], "query_string": b"",
                            "scheme": "http", "server": ("127.0.0.1", 1), "client": ("127.0.0.1", 2)})

        async def ok(_request):
            from starlette.responses import Response
            called.append(1)
            return Response("ok")
        called = []
        si._state = "lost"
        try:
            self.assertEqual(asyncio.run(security_headers(request("POST"), ok)).status_code, 503)
            self.assertEqual(called, [])               # the route never ran
            self.assertEqual(asyncio.run(security_headers(request("GET"), ok)).status_code, 200)
        finally:
            si._state = "unmanaged"


class HardeningTests(unittest.TestCase):
    def tearDown(self):
        si.release()
        si._state = "unmanaged"

    def test_fenced_process_cannot_reacquire_in_place(self):
        for state in ("lost",):
            si._state = state
            with self.assertRaises(si.SingleInstanceError):
                si.acquire()
            self.assertEqual(si._state, state)

    def test_automatic_and_manual_paper_orders_refused_when_fenced(self):
        from auto_trader import runtime
        from auto_trader.models import OrderRequest, OrderSide
        si._state = "lost"
        broker = runtime.broker
        with self.assertRaises(ValueError):
            broker.submit(OrderRequest(symbol="005930", side=OrderSide.BUY, quantity=1), source="STRATEGY")
        with self.assertRaises(ValueError):
            broker.submit(OrderRequest(symbol="005930", side=OrderSide.BUY, quantity=1), source="MANUAL")

    def test_launcher_precheck_refuses_when_owned_elsewhere_and_holds_nothing(self):
        si.acquire()
        owner = si._connection
        si._connection, si._state = None, "unmanaged"
        with self.assertRaises(si.SingleInstanceError):
            si.assert_free()
        si._connection, si._state = owner, "held"
        si.release()
        si._state = "unmanaged"
        si.assert_free()                         # free: passes
        self.assertTrue(_other_session_try_lock())   # and the pre-check did not keep the lock

    def test_startup_exception_releases_lock_and_stops_watchdog(self):
        from unittest.mock import patch
        from auto_trader import lifecycle

        async def scenario():
            with patch.object(lifecycle, "initialize", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    async with lifecycle.lifespan(SimpleNamespace(state=SimpleNamespace())):
                        pass
        asyncio.run(scenario())
        self.assertIsNone(si._watchdog)
        self.assertTrue(_other_session_try_lock())

    def test_second_lifespan_is_refused_before_any_startup_work(self):
        from unittest.mock import patch
        from auto_trader import lifecycle
        si.acquire()
        owner = si._connection
        si._connection, si._state = None, "unmanaged"

        async def scenario():
            with patch.object(lifecycle, "initialize") as init:
                with self.assertRaises(si.SingleInstanceError):
                    async with lifecycle.lifespan(SimpleNamespace(state=SimpleNamespace())):
                        pass
                init.assert_not_called()
        asyncio.run(scenario())
        si._connection, si._state = owner, "held"
        si._verify()


class ShutdownAndStartupFencing(unittest.TestCase):
    def tearDown(self):
        si.release()
        si._state = "unmanaged"

    def test_startup_aborts_when_ownership_is_lost_mid_startup(self):
        from unittest.mock import patch
        from auto_trader import lifecycle

        async def lose(*_a, **_k):
            si.fence("simulated")           # watchdog verdict arrives while startup is still in progress

        async def scenario():
            with patch.object(lifecycle.runtime.ml_decision_recorder, "start", side_effect=lose),                  patch.object(lifecycle.runtime.ml_candidate_recorder, "start", side_effect=lose):
                with self.assertRaises(si.SingleInstanceError):
                    async with lifecycle.lifespan(SimpleNamespace(state=SimpleNamespace())):
                        pass
        asyncio.run(scenario())
        self.assertTrue(_other_session_try_lock())      # lock released after the aborted startup
        self.assertFalse(si.allowed())                  # and the process stays fenced

    def test_failed_shutdown_cleanup_keeps_process_fenced(self):
        from unittest.mock import patch
        from auto_trader import lifecycle

        async def scenario():
            with patch.object(lifecycle.runtime, "_stop_all_paper_engines", side_effect=RuntimeError("stop failed")):
                async with lifecycle.lifespan(SimpleNamespace(state=SimpleNamespace())):
                    pass
        asyncio.run(scenario())
        self.assertFalse(si.allowed())                  # engines may still be alive: never trade unowned
        self.assertTrue(_other_session_try_lock())


class FenceWorkersTests(unittest.TestCase):
    def test_every_fence_step_runs_even_if_engine_stop_fails_and_tasks_are_cancelled(self):
        from unittest.mock import patch, AsyncMock
        from auto_trader import lifecycle
        rt = lifecycle.runtime

        async def scenario():
            task = asyncio.create_task(asyncio.sleep(60))
            lifecycle._background_tasks.append(task)
            mocks = [patch.object(rt, "_stop_all_paper_engines", AsyncMock(side_effect=RuntimeError("x")))]
            workers = [rt.ml_collection_worker, rt.ml_quality_worker, rt.ml_macro_worker, rt.ml_candidate_recorder, rt.ml_decision_recorder]
            stops = [AsyncMock() for _ in workers]
            mocks += [patch.object(w, "stop", m) for w, m in zip(workers, stops)]
            for m in mocks:
                m.start()
            try:
                await lifecycle._fence_workers()
                await asyncio.sleep(0)
            finally:
                for m in mocks:
                    m.stop()
                lifecycle._background_tasks.clear()
            self.assertTrue(task.cancelled() or task.done())
            for m in stops:
                m.assert_awaited_once()
        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
