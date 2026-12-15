"""DATA-12 tests: lease fencing, stale RUNNING recovery, time/lock bounds, raw timestamp check, stored-connection start.

Synthetic only. DB tests need the isolated loopback PostgreSQL contract of test_data06 (skipped otherwise); the one socket
test talks to a throwaway server on 127.0.0.1 (ephemeral port) inside this process. No real Toss call, no operating DB.
"""
import json
import os
import threading
import time
import unittest
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from urllib.request import Request, urlopen
from uuid import uuid4

import psycopg
from psycopg import errors as pgerrors
from psycopg import sql
from psycopg.rows import dict_row

from auto_trader import main
from auto_trader.brokers.toss.request_budget import RequestBudget, RequestBudgetExceeded
from auto_trader.brokers.toss.transport import TossTransport
from auto_trader.ml import collection_ledger as L
from auto_trader.ml import toss_daily as T
from auto_trader.models import LiveStockCandle
from tests import test_data11_daily_integration as t11

OPEN, fake_client = t11.OPEN, t11.fake_client

KST = L.KST
PORT = os.environ.get("FOLIO_TEST_PG_PORT", "")
USER = os.environ.get("FOLIO_TEST_PG_USER", "")
PASSWORD = os.environ.get("FOLIO_TEST_PG_PASSWORD", "")
DB_READY = (os.environ.get("FOLIO_MVP_ISOLATED") == "1" and PORT.isdigit() and int(PORT) not in (5432, 8000)
            and USER.startswith("folio_mvp_test_"))
SCHEMA = Path(__file__).resolve().parents[1] / "auto_trader" / "schema.sql"


def kst(day, hour=0):
    return datetime(day.year, day.month, day.day, hour, 0, tzinfo=KST)


def candle(day, close="100", volume="10"):
    close = Decimal(close)
    return LiveStockCandle(timestamp=kst(day), open_price=close, high_price=close + 1, low_price=close - 1,
                           close_price=close, volume=Decimal(volume))


class Now:
    """Settable clock."""

    def __init__(self, at):
        self.at = at

    def __call__(self):
        return self.at


@unittest.skipUnless(DB_READY, "isolated loopback test PostgreSQL not configured")
class Data12DbTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = "folio_mvp_test_t" + uuid4().hex[:12]
        cls.args = dict(host="127.0.0.1", port=int(PORT), user=USER, password=PASSWORD, connect_timeout=5)
        with psycopg.connect(dbname="postgres", autocommit=True, **cls.args) as admin:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(cls.name)))
        with psycopg.connect(dbname=cls.name, autocommit=True, **cls.args) as conn:
            conn.execute(SCHEMA.read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        with psycopg.connect(dbname="postgres", autocommit=True, **cls.args) as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(cls.name)))

    def setUp(self):
        self.connect = lambda: psycopg.connect(dbname=self.name, row_factory=dict_row, **self.args)
        with self.connect() as conn:
            for table in ("ml_raw_candles", "ml_collection_tasks", "market_sessions", "ml_collection_runs"):
                conn.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))
        self.days = [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)]
        self.t0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        patcher = patch.object(L, "DB_CLOCK_SHIFT", self.t0 - datetime.now(timezone.utc))      # synthetic clock -> real DB clock frame
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.connect() as conn:
            for day in self.days:
                L.upsert_market_session(conn, market="KR", trade_date=day, is_open=True, session_kind="REGULAR",
                                        open_at=kst(day, 9), close_at=kst(day, 15), expected_1m_bars=391,
                                        source="synthetic")

    def rows(self, table, where="true", args=()):
        with self.connect() as conn:
            return conn.execute(f"SELECT * FROM {table} WHERE {where}", args).fetchall()

    def collect(self, fetch, clock, **kw):
        return L.collect_daily(self.connect, fetch, ["005930"], market="KR", start=self.days[0], end=self.days[-1],
                               enabled=True, clock=clock, **kw)

    def key(self, day):
        return L.TaskKey(L.TASK_KIND, L.SOURCE, "005930", L.DAILY, day)

    def new_run(self, at):
        with self.connect() as conn:
            return L.start_run(conn, source=L.SOURCE, interval=L.DAILY, symbols=["005930"], started_at=at, params={})

    # ---------------------------------------------------------------- 1. fencing
    def test_expired_owner_cannot_store_after_another_run_reclaimed(self):
        clock = Now(self.t0)
        other = {}

        def slow_fetch(symbol, window):
            clock.at = self.t0 + timedelta(seconds=L.LEASE_SECONDS + 60)     # A's lease ran out during the fetch
            other["run"] = self.new_run(clock.at)
            with self.connect() as conn:                                     # run B re-claims every task (expired lease)
                for day in self.days:
                    self.assertTrue(L.claim_task(conn, self.key(day), now=clock.at, run_id=other["run"]))
            return [candle(d, close="111") for d in self.days]
        out = self.collect(slow_fetch, clock)
        self.assertEqual(self.rows("ml_raw_candles"), [])                    # the old owner wrote NO candle
        self.assertEqual(out["inserted"], 0)
        self.assertEqual(out["conflicts"], 0)
        self.assertEqual(len(out["errors"]), len(self.days))
        self.assertTrue(all("lease lost" in v for v in out["errors"].values()))
        for task in self.rows("ml_collection_tasks"):                        # state stays with the new owner
            self.assertEqual((task["status"], task["collection_run_id"], task["attempts"]),
                             ("RUNNING", other["run"], 2))
        # the new owner settles normally and its value is the only stored one
        clock.at += timedelta(seconds=5)
        with self.connect() as conn:
            for day in self.days:
                raw = L._daily_row("005930", candle(day, close="222"), clock.at)[1]
                self.assertEqual(L._insert_raw(conn, raw, other["run"]), "inserted")
                L.finish_task(conn, self.key(day), now=clock.at, got_count=1, expected_count=1, run_id=other["run"])
        stored = self.rows("ml_raw_candles")
        self.assertEqual(sorted(r["close_price"] for r in stored), [Decimal(222)] * 3)

    def test_expired_but_unclaimed_lease_is_also_discarded_and_retaken_next_cycle(self):
        clock = Now(self.t0)

        def slow_fetch(symbol, window):
            clock.at = self.t0 + timedelta(seconds=L.LEASE_SECONDS + 60)
            return [candle(d) for d in self.days]
        out = self.collect(slow_fetch, clock)
        self.assertEqual(self.rows("ml_raw_candles"), [])                    # fail closed: lease not valid at store time
        self.assertEqual(out["inserted"], 0)
        clock.at += timedelta(seconds=30)
        again = self.collect(lambda s, w: [candle(d) for d in self.days], clock)
        self.assertEqual(again["inserted"], 3)                               # next cycle re-claims and stores once
        self.assertEqual(len(self.rows("ml_raw_candles")), 3)
        self.assertTrue(all(t["status"] == "DONE" for t in self.rows("ml_collection_tasks")))

    def test_row_lock_makes_reclaim_wait_for_the_store_transaction(self):
        """Real race: owner A is inside fence+store (row locked, not yet committed); B tries to re-claim the expired
        lease at the same moment. B must wait, then find the task DONE and take nothing."""
        run_a = self.new_run(self.t0)
        key = self.key(self.days[0])
        with self.connect() as conn:
            L.ensure_task(conn, key, expected_count=1)
            self.assertTrue(L.claim_task(conn, key, now=self.t0, lease_seconds=60, run_id=run_a))
        later = self.t0 + timedelta(seconds=30)                              # still valid for A when it fences
        a = self.connect()
        self.assertTrue(L.fence_task(a, key, now=later, run_id=run_a))       # A holds the row lock from here on
        result = {}

        def reclaim():
            run_b = self.new_run(self.t0)
            with self.connect() as b:
                result["claimed"] = L.claim_task(b, key, now=self.t0 + timedelta(seconds=120), run_id=run_b)
            result["done"] = time.monotonic()
        thread = threading.Thread(target=reclaim)
        thread.start()
        time.sleep(1.0)
        self.assertNotIn("claimed", result)                                  # B is blocked by the FENCE's lock alone
        raw = L._daily_row("005930", candle(self.days[0]), later)[1]
        self.assertEqual(L._insert_raw(a, raw, run_a), "inserted")
        L.finish_task(a, key, now=later, got_count=1, expected_count=1, run_id=run_a)
        released = time.monotonic()
        a.commit()
        a.close()
        thread.join(10)
        self.assertFalse(result["claimed"])                                  # task is DONE: nothing to take over
        self.assertGreaterEqual(result["done"], released)
        self.assertEqual(len(self.rows("ml_raw_candles")), 1)

    def test_reclaim_without_a_run_id_still_invalidates_the_previous_owner(self):
        run_a = self.new_run(self.t0)
        key = self.key(self.days[0])
        with self.connect() as conn:
            L.ensure_task(conn, key, expected_count=1)
            L.claim_task(conn, key, now=self.t0, lease_seconds=60, run_id=run_a)
            self.assertTrue(L.claim_task(conn, key, now=self.t0 + timedelta(seconds=120), run_id=None))
            self.assertFalse(L.fence_task(conn, key, now=self.t0 + timedelta(seconds=121), run_id=run_a))

    def test_owner_that_lost_the_task_cannot_change_state_after_the_new_owner_finished(self):
        run_a = self.new_run(self.t0)
        key = self.key(self.days[0])
        with self.connect() as conn:
            L.ensure_task(conn, key, expected_count=1)
            L.claim_task(conn, key, now=self.t0, lease_seconds=60, run_id=run_a)
        run_b = self.new_run(self.t0)
        late = self.t0 + timedelta(seconds=120)
        with self.connect() as conn:
            self.assertTrue(L.claim_task(conn, key, now=late, run_id=run_b))
            L.finish_task(conn, key, now=late, got_count=1, expected_count=1, run_id=run_b)
        with self.connect() as conn:
            self.assertFalse(L.fence_task(conn, key, now=late, run_id=run_a))
            with self.assertRaises(L.LedgerConflict):
                L.finish_task(conn, key, now=late, error="late failure", run_id=run_a)
            self.assertFalse(L.release_task(conn, key, now=late, reason="late", run_id=run_a))
        self.assertEqual(self.rows("ml_collection_tasks")[0]["status"], "DONE")

    # ---------------------------------------------------------------- 2. stale recovery
    def test_recover_stale_only_touches_dead_work(self):
        old_run = self.new_run(self.t0 - timedelta(hours=3))               # dead: no live lease
        live_run = self.new_run(self.t0 - timedelta(hours=3))              # old but a task still holds a live lease
        young_run = self.new_run(self.t0 - timedelta(minutes=5))           # too young to judge
        with self.connect() as conn:
            for day, run, lease in ((self.days[0], old_run, -60), (self.days[1], live_run, 600), (self.days[2], young_run, -60)):
                key = self.key(day)
                L.ensure_task(conn, key, expected_count=1)
                L.claim_task(conn, key, now=self.t0 - timedelta(seconds=300), run_id=run)
                conn.execute("UPDATE ml_collection_tasks SET lease_until=%s WHERE trade_date=%s",
                             (self.t0 + timedelta(seconds=lease), day))
        with self.connect() as conn:
            self.assertEqual(L.recover_stale(conn, now=self.t0), {"tasks": 2, "runs": 1})
            self.assertEqual(L.recover_stale(conn, now=self.t0), {"tasks": 0, "runs": 0})     # idempotent
        status = {r["id"]: r["status"] for r in self.rows("ml_collection_runs")}
        self.assertEqual((status[old_run], status[live_run], status[young_run]), ("FAILED", "RUNNING", "RUNNING"))
        tasks = {t["trade_date"]: t for t in self.rows("ml_collection_tasks")}
        self.assertEqual(tasks[self.days[0]]["status"], "FAILED")
        self.assertEqual(tasks[self.days[1]]["status"], "RUNNING")           # valid owner protected
        self.assertEqual(tasks[self.days[2]]["status"], "FAILED")            # lease expired, run kept (young)
        self.assertIn("stale", tasks[self.days[0]]["last_error"])
        self.assertIn("_recovered", self.rows("ml_collection_runs", "id=%s", (old_run,))[0]["errors"])

    def test_db_outage_mid_cycle_is_healed_by_the_next_cycle_without_duplicates(self):
        calls = {"n": 0}

        def flaky_connect():                  # plan(1) claim(2) work; the store(3) and the cleanup(4) connections fail
            calls["n"] += 1
            if calls["n"] >= 3:
                raise psycopg.OperationalError("synthetic outage")
            return self.connect()
        clock = Now(self.t0)
        with self.assertRaises(psycopg.OperationalError):
            L.collect_daily(flaky_connect, lambda s, w: [candle(d) for d in self.days], ["005930"], market="KR",
                            start=self.days[0], end=self.days[-1], enabled=True, clock=clock)
        self.assertEqual({r["status"] for r in self.rows("ml_collection_runs")}, {"RUNNING"})       # left behind
        self.assertEqual({t["status"] for t in self.rows("ml_collection_tasks")}, {"RUNNING"})
        self.assertEqual(self.rows("ml_raw_candles"), [])
        # restart / reconnect: a live owner is NOT disturbed (leases still valid, run young) ...
        clock.at = self.t0 + timedelta(seconds=30)
        quiet = self.collect(lambda s, w: self.fail("no task may be claimable while the old leases are valid"), clock)
        self.assertEqual((quiet["recovered"], quiet["inserted"]), ({"tasks": 0, "runs": 0}, 0))
        # ... and once the leases are dead and the run is old, the next cycle heals and completes exactly once
        clock.at = self.t0 + timedelta(hours=2)
        out = self.collect(lambda s, w: [candle(d) for d in self.days], clock)
        self.assertEqual(out["recovered"], {"tasks": 3, "runs": 1})      # the outage run; the quiet run completed itself
        self.assertEqual((out["status"], out["inserted"]), ("COMPLETED", 3))
        self.assertEqual(len(self.rows("ml_raw_candles")), 3)
        self.assertTrue(all(t["status"] == "DONE" for t in self.rows("ml_collection_tasks")))
        self.assertEqual(sorted(r["status"] for r in self.rows("ml_collection_runs")), ["COMPLETED", "COMPLETED", "FAILED"])
        again = self.collect(lambda s, w: self.fail("DONE tasks are never re-fetched"), clock)
        self.assertEqual(again["inserted"], 0)

    def test_store_failure_marks_tasks_failed_stops_the_cycle_and_counts_nothing(self):
        calls = {"n": 0}

        def flaky_connect():                  # only the store transaction (3rd connection) fails
            calls["n"] += 1
            if calls["n"] == 3:
                raise psycopg.OperationalError("synthetic outage")
            return self.connect()
        out = L.collect_daily(flaky_connect, lambda s, w: [candle(d) for d in self.days], ["005930", "000660"],
                              market="KR", start=self.days[0], end=self.days[-1], enabled=True, clock=Now(self.t0))
        self.assertEqual(out["stopped"], "db_error")
        self.assertEqual((out["inserted"], out["duplicates"]), (0, 0))
        self.assertEqual(self.rows("ml_raw_candles"), [])
        self.assertEqual({t["status"] for t in self.rows("ml_collection_tasks", "symbol='005930'")}, {"FAILED"})
        self.assertEqual({t["status"] for t in self.rows("ml_collection_tasks", "symbol='000660'")}, {"PENDING"})
        self.assertEqual(out["requests"], 1)                                 # the second symbol was never fetched

    # ---------------------------------------------------------------- 3. DB lock bound
    def test_a_foreign_row_lock_cannot_stall_a_bounded_transaction(self):
        key = self.key(self.days[0])
        with self.connect() as conn:
            L.ensure_task(conn, key, expected_count=1)
        holder = self.connect()
        holder.execute("SELECT 1 FROM ml_collection_tasks WHERE trade_date=%s FOR UPDATE", (self.days[0],))
        try:
            began = time.monotonic()
            with self.connect() as conn:
                L.bound_transaction(conn, 1)
                with self.assertRaises((pgerrors.LockNotAvailable, pgerrors.QueryCanceled)):     # whichever timer fires first
                    L.claim_task(conn, key, now=self.t0, run_id=None)
            self.assertLess(time.monotonic() - began, 4.0)
        finally:
            holder.rollback()
            holder.close()


# -------------------------------------------------------------------- 3b. slow response bound (real loopback socket)
class _Trickle(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", "400")
        self.end_headers()
        try:
            for _ in range(40):
                self.wfile.write(b" ")
                self.wfile.flush()
                time.sleep(0.25)
        except OSError:
            pass

    def log_message(self, *args):
        pass


class SlowResponseTests(unittest.TestCase):
    def test_trickling_body_is_cut_at_the_budget_not_at_the_socket_timeout(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Trickle)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            budget = RequestBudget(1.0, 1, max_requests=5)
            began = time.monotonic()
            with urlopen(Request(f"http://127.0.0.1:{server.server_address[1]}/"), timeout=30) as response:
                with self.assertRaises((RequestBudgetExceeded, TimeoutError)):      # deadline hit between or inside a read
                    TossTransport._read_budgeted(response, budget)
            self.assertLess(time.monotonic() - began, 2.5)                  # 10 s of trickle, 30 s socket timeout
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    def test_oversized_body_is_refused(self):
        class Big:
            fp = object()

            def __init__(self):
                self.left = 80

            def read(self, n):
                self.left -= 1
                return b"x" * 65536 if self.left else b""
        with self.assertRaises(Exception) as ctx:
            TossTransport._read_budgeted(Big(), RequestBudget(30, 1, max_requests=5))
        self.assertIn("허용 크기", str(ctx.exception))

    def test_body_shorter_than_content_length_is_refused(self):
        class Short:
            fp = object()
            headers = {"Content-Length": "10"}

            def __init__(self):
                self.parts = [b'{"a"', b""]

            def read(self, n):
                return self.parts.pop(0)
        with self.assertRaises(Exception) as ctx:
            TossTransport._read_budgeted(Short(), RequestBudget(30, 1, max_requests=5))
        self.assertIn("끊겼", str(ctx.exception))

    def test_unbudgeted_reads_keep_the_old_behavior(self):
        class Plain:
            headers = {}

            def read(self):
                return b'{"a": 1}'
        self.assertEqual(TossTransport._read_json(Plain()), {"a": 1})


# -------------------------------------------------------------------- 4. raw timestamp
class Resp:
    headers = {}

    def __init__(self, payload):
        self.raw = json.dumps(payload).encode()

    def read(self):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class RawTimestampTests(unittest.TestCase):
    def fetch(self, timestamp):
        row = {"timestamp": timestamp, "openPrice": "100", "highPrice": "110", "lowPrice": "90", "closePrice": "105",
               "volume": "1000"}
        client = fake_client()
        with patch(OPEN, lambda request, timeout=None: Resp({"result": {"candles": [row]}})):
            return T.TossDailyFetcher(client, T.CycleBudget(30, 10))("005930", 5)

    def test_iso_text_with_offset_is_accepted(self):
        for text in ("2026-12-01T00:00:00+09:00", "2026-11-30T15:00:00Z", "2026-12-01T09:00:00+09:00"):
            with self.subTest(text=text):
                self.assertEqual(len(self.fetch(text)), 1)

    def test_epoch_numbers_and_loose_text_are_refused_not_guessed(self):
        epoch_midnight_utc = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())   # would read as 09:00 KST
        for value in (epoch_midnight_utc, epoch_midnight_utc * 1000, float(epoch_midnight_utc), True, None,
                      "2026-12-01", "2026-12-01T00:00:00", "1764547200", "2026-12-01 00:00:00+09:00"):
            with self.subTest(value=value), self.assertRaises(ValueError):      # DailyCandleError or the model's own refusal
                self.fetch(value)

    def test_verify_requires_matching_count_and_instant(self):
        good = candle(date(2026, 12, 1))
        raw = [{"timestamp": "2026-12-01T00:00:00+09:00"}]
        T.verify_raw_timestamps(raw, [good])
        T.verify_raw_timestamps([], [])
        with self.assertRaises(T.DailyCandleError):                          # a bad row hidden behind the sliced-off part
            T.verify_raw_timestamps([{"timestamp": "2026-12-01T00:00:00+09:00"}, {"timestamp": 1764547200}], [good], 1)
        with self.assertRaises(T.DailyCandleError):
            T.verify_raw_timestamps([], [good])                               # more candles than raw rows
        with self.assertRaises(T.DailyCandleError):
            T.verify_raw_timestamps([{"timestamp": "2026-12-02T00:00:00+09:00"}], [good])


# -------------------------------------------------------------------- 5. start condition
class StoredConnectionStartTests(unittest.IsolatedAsyncioTestCase):
    async def run_lifespan(self, *, env_configured, stored_configured):
        daily = NS(start=AsyncMock(), stop=AsyncMock(), client=NS(configured=stored_configured))
        with ExitStack() as stack:
            t11.LifespanTests.patches(None, stack, daily, configured=env_configured)
            async with main.app.router.lifespan_context(main.app):
                pass
        return daily

    async def test_starts_when_only_a_stored_connection_exists(self):
        daily = await self.run_lifespan(env_configured=False, stored_configured=True)
        daily.start.assert_awaited_once()

    async def test_stays_down_without_any_connection(self):
        daily = await self.run_lifespan(env_configured=False, stored_configured=False)
        daily.start.assert_not_awaited()

    async def test_environment_connection_still_starts_it(self):
        daily = await self.run_lifespan(env_configured=True, stored_configured=False)
        daily.start.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
