"""FINAL4 L2: the four remaining HIGH findings. Synthetic only; DB tests need the isolated loopback PostgreSQL
contract of test_data06 (skipped otherwise). No real Toss call, no operating DB.

1. calendar transactions are bounded by lock_timeout/statement_timeout
2. stale recovery runs BEFORE the calendar collection
3. lease fencing judges the lease with the DB clock AFTER the row lock is granted (real race, real clock)
4. gzip inflation is bounded and fails closed
"""
import gzip
import json
import os
import threading
import time
import tracemalloc
import unittest
import zlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import errors as pgerrors
from psycopg import sql
from psycopg.rows import dict_row

from auto_trader.brokers.toss.transport import MAX_DECODED_BODY_BYTES, TossTransport, _gunzip_bounded
from auto_trader.brokers.toss.types import TossApiError
from auto_trader.ml import collection_ledger as L
from auto_trader.ml import daily_collection as D
from auto_trader.ml import market_calendar as C
from tests.test_data12_stabilization import DB_READY, PASSWORD, PORT, SCHEMA, USER, candle, kst

NOW = lambda: datetime.now(timezone.utc)      # noqa: E731  (REAL clock: the DB clock is what is being tested)


@unittest.skipUnless(DB_READY, "isolated loopback test PostgreSQL not configured")
class Final4DbTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.name = "folio_mvp_test_f" + uuid4().hex[:12]
        cls.args = dict(host="127.0.0.1", port=int(PORT), user=USER, password=PASSWORD, connect_timeout=5)
        with psycopg.connect(dbname="postgres", autocommit=True, **cls.args) as admin:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(cls.name)))
        with psycopg.connect(dbname=cls.name, autocommit=True, **cls.args) as conn:
            conn.execute(Path(SCHEMA).read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        with psycopg.connect(dbname="postgres", autocommit=True, **cls.args) as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(cls.name)))

    def setUp(self):
        os.environ[D.ENV_SWITCH] = "1"
        self.addCleanup(os.environ.pop, D.ENV_SWITCH, None)
        self.connect = lambda: psycopg.connect(dbname=self.name, row_factory=dict_row, **self.args)
        with self.connect() as conn:
            for table in ("ml_raw_candles", "ml_collection_tasks", "market_sessions", "ml_collection_runs"):
                conn.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))

    def rows(self, table, where="true"):
        with self.connect() as conn:
            return conn.execute(f"SELECT * FROM {table} WHERE {where}").fetchall()

    def key(self, day):
        return L.TaskKey(L.TASK_KIND, L.SOURCE, "005930", L.DAILY, day)

    def new_run(self, at):
        with self.connect() as conn:
            return L.start_run(conn, source=L.SOURCE, interval=L.DAILY, symbols=["005930"], started_at=at, params={})

    def claimed_task(self, day, lease_seconds):
        run = self.new_run(NOW())
        key = self.key(day)
        with self.connect() as conn:
            L.ensure_task(conn, key, expected_count=1)
            self.assertTrue(L.claim_task(conn, key, now=NOW(), lease_seconds=lease_seconds, run_id=run))
        return run, key

    # ---------------------------------------------------------------- 1. calendar transactions are bounded
    def test_calendar_write_cannot_wait_on_a_foreign_lock_beyond_its_bound(self):
        day = date(2026, 12, 10)
        holder = self.connect()
        holder.execute("INSERT INTO market_sessions(market,trade_date,is_open,session_kind,source) "
                       "VALUES ('KR',%s,false,'HOLIDAY','foreign')", (day,))          # uncommitted: same-key upsert must wait
        payload = {"date": day.isoformat(), "integrated": None}
        try:
            began = time.monotonic()
            with self.assertRaises((pgerrors.LockNotAvailable, pgerrors.QueryCanceled)):
                C.sync_calendar(self.connect, lambda d: payload, day, day, clock=NOW, db_wait=1.0)
            self.assertLess(time.monotonic() - began, 5.0)       # unbounded would sit here until the holder let go
        finally:
            holder.rollback()
            holder.close()

    def test_calendar_transactions_carry_the_bound_in_both_phases(self):
        seen = []
        real = C.bound_transaction

        def spy(conn, seconds):
            seen.append(seconds)
            real(conn, seconds)
        C.bound_transaction = spy
        try:
            day = date(2026, 12, 10)
            C.sync_calendar(self.connect, lambda d: {"date": d.isoformat(), "integrated": None}, day, day, clock=NOW,
                            db_wait=lambda: 7.0)
        finally:
            C.bound_transaction = real
        self.assertEqual(seen, [7.0, 7.0])                       # the read of missing dates AND the write
        self.assertEqual(len(self.rows("market_sessions")), 1)

    # ---------------------------------------------------------------- 2. recovery before the calendar
    def test_stale_recovery_runs_before_the_first_calendar_request_and_survives_a_calendar_stop(self):
        run, key = self.claimed_task(date(2026, 12, 9), lease_seconds=1)
        time.sleep(1.2)                                          # the lease is now really expired
        states = []

        class Limited(Exception):
            status_code = 429

        def fetch_day(day):
            states.append(self.rows("ml_collection_tasks")[0]["status"])
            raise Limited("rate limited")
        out = D.run_daily_cycle(self.connect, fetch_day, lambda s, w: [], ["005930"], enabled=True, clock=NOW,
                                lookback_days=3)
        self.assertEqual(out["status"], "STOPPED_RATE_LIMIT")    # the calendar stopped the cycle...
        self.assertEqual(states, ["FAILED"])                     # ...but recovery had already run before its first request
        self.assertEqual(out["recovered"]["tasks"], 1)
        self.assertIn("stale lease recovered", self.rows("ml_collection_tasks")[0]["last_error"])

    def test_no_recovery_write_when_ownership_is_already_lost(self):
        run, key = self.claimed_task(date(2026, 12, 9), lease_seconds=1)
        time.sleep(1.2)
        out = D.run_daily_cycle(self.connect, lambda d: self.fail("no request"), lambda s, w: [], ["005930"],
                                enabled=True, clock=NOW, lookback_days=3, should_stop=lambda: True)
        self.assertEqual(out["status"], "STOPPED_BUDGET")
        self.assertEqual(self.rows("ml_collection_tasks")[0]["status"], "RUNNING")      # untouched

    def test_production_default_is_the_pure_db_clock(self):
        self.assertEqual(L.DB_CLOCK_SHIFT, timedelta(0))        # nothing is inferred; only tests patch it
        run, key = self.claimed_task(date(2026, 12, 9), 1)
        time.sleep(1.5)
        with self.connect() as conn:                            # a stale `now` cannot be "corrected" into validity
            self.assertFalse(L.fence_task(conn, key, now=NOW() - timedelta(hours=2), run_id=run))
            self.assertFalse(L.fence_task(conn, key, now=NOW() - timedelta(seconds=2), run_id=run))

    def test_recovery_leaves_live_work_alone(self):
        run, key = self.claimed_task(date(2026, 12, 9), lease_seconds=300)
        out = D.run_daily_cycle(self.connect, lambda d: (_ for _ in ()).throw(RuntimeError("x")), lambda s, w: [],
                                ["005930"], enabled=True, clock=NOW, lookback_days=1, max_calendar_requests=1)
        self.assertEqual(out["recovered"], {"tasks": 0, "runs": 0})
        self.assertEqual(self.rows("ml_collection_tasks")[0]["status"], "RUNNING")

    # ---------------------------------------------------------------- 3. fencing against the DB clock after the lock
    def _fence_waiting_on_foreign_lock(self, lease_seconds, hold_seconds):
        run, key = self.claimed_task(date(2026, 12, 9), lease_seconds)
        holder = self.connect()
        holder.execute("SELECT 1 FROM ml_collection_tasks WHERE trade_date=%s FOR UPDATE", (key.trade_date,))
        result = {}

        def fence():
            with self.connect() as conn:
                result["ok"] = L.fence_task(conn, key, now=NOW(), run_id=run)   # `now` is valid when the wait starts
        thread = threading.Thread(target=fence)
        thread.start()
        time.sleep(hold_seconds)
        self.assertNotIn("ok", result)                           # really blocked on the lock
        holder.rollback()
        holder.close()
        thread.join(10)
        return result["ok"]

    def test_fence_refuses_a_lease_that_expired_while_waiting_for_the_row_lock(self):
        self.assertFalse(self._fence_waiting_on_foreign_lock(lease_seconds=1, hold_seconds=2.5))

    def test_fence_accepts_a_lease_that_is_still_valid_after_the_wait(self):
        self.assertTrue(self._fence_waiting_on_foreign_lock(lease_seconds=60, hold_seconds=1.0))

    def test_pre_lock_predicate_would_have_passed_this_race(self):
        """Documents why the old single-statement check was wrong: the same race, judged by the pre-lock `now`."""
        run, key = self.claimed_task(date(2026, 12, 9), 1)
        before_wait = NOW()
        time.sleep(1.5)
        with self.connect() as conn:
            self.assertEqual(conn.execute("SELECT 1 FROM ml_collection_tasks WHERE lease_until>%s", (before_wait,)).fetchone(),
                             {"?column?": 1})
            self.assertFalse(L.fence_task(conn, key, now=before_wait, run_id=run))     # the process-time check alone passes it; the DB clock does not

    def test_finish_and_release_with_verify_refuse_after_the_lease_expired_in_the_db(self):
        run, key = self.claimed_task(date(2026, 12, 9), 1)
        time.sleep(1.5)
        with self.connect() as conn:
            fresh = L.LeaseCheck(NOW() - timedelta(seconds=3))    # even a caller clock that still believes the lease is valid
            with self.assertRaises(L.LedgerConflict):
                L.finish_task(conn, key, now=NOW(), got_count=1, expected_count=1, run_id=run, verify_lease=fresh)
            self.assertFalse(L.release_task(conn, key, now=NOW(), reason="late", run_id=run, verify_lease=fresh))
        self.assertEqual(self.rows("ml_collection_tasks")[0]["status"], "RUNNING")      # untouched

    def test_run_bound_finish_and_release_check_the_lease_even_without_verify_lease(self):
        run, key = self.claimed_task(date(2026, 12, 9), 1)
        time.sleep(1.5)
        with self.connect() as conn:
            with self.assertRaises(L.LedgerConflict):
                L.finish_task(conn, key, now=NOW(), error="late", run_id=run)
            self.assertFalse(L.release_task(conn, key, now=NOW(), reason="late", run_id=run))
        self.assertEqual(self.rows("ml_collection_tasks")[0]["status"], "RUNNING")

    def test_collect_daily_writes_nothing_when_the_lease_dies_while_the_store_waits_for_the_lock(self):
        day = date(2026, 12, 9)
        with self.connect() as conn:
            L.upsert_market_session(conn, market="KR", trade_date=day, is_open=True, session_kind="REGULAR",
                                    open_at=kst(day, 9), close_at=kst(day, 15), expected_1m_bars=391, source="synthetic")
        holder = self.connect()

        def fetch(symbol, window):
            holder.execute("SELECT 1 FROM ml_collection_tasks WHERE trade_date=%s FOR UPDATE", (day,))
            threading.Timer(2.5, lambda: (holder.rollback(), holder.close())).start()
            return [candle(day)]
        out = L.collect_daily(self.connect, fetch, ["005930"], market="KR", start=day, end=day, enabled=True,
                              clock=NOW, lease_seconds=1)
        self.assertEqual(self.rows("ml_raw_candles"), [])        # nothing stored by the owner whose lease ran out in the wait
        self.assertEqual(out["inserted"], 0)
        self.assertTrue(all("lease lost" in v for v in out["errors"].values()), out["errors"])


# ---------------------------------------------------------------- 4. gzip bound
class _Resp:
    def __init__(self, raw, encoding=None):
        self.raw, self.headers = raw, ({"Content-Encoding": encoding} if encoding else {})

    def read(self):
        return self.raw


class GzipBoundTests(unittest.TestCase):
    def test_normal_gzip_json_keeps_working(self):
        payload = {"result": [{"a": i} for i in range(1000)]}
        self.assertEqual(TossTransport._read_json(_Resp(gzip.compress(json.dumps(payload).encode()), "gzip")), payload)
        self.assertEqual(TossTransport._read_json(_Resp(gzip.compress(b'{"x": 1}'))), {"x": 1})      # magic bytes alone

    def test_plain_json_is_untouched(self):
        self.assertEqual(TossTransport._read_json(_Resp(b'{"x": 1}')), {"x": 1})

    def test_concatenated_members_are_accepted_like_gzip_decompress(self):
        data = gzip.compress(b"abc") + gzip.compress(b"def")
        self.assertEqual(_gunzip_bounded(data), gzip.decompress(data))

    def test_exactly_the_limit_passes_and_one_more_byte_is_refused(self):
        self.assertEqual(len(_gunzip_bounded(gzip.compress(b"0" * 1000), limit=1000)), 1000)
        with self.assertRaises(TossApiError):
            _gunzip_bounded(gzip.compress(b"0" * 1001), limit=1000)

    def test_decompression_bomb_is_refused_before_it_is_allocated(self):
        bomb = gzip.compress(b"\0" * (256 * 1024 * 1024), compresslevel=9)       # ~256 MiB of zeros, a few hundred KiB on the wire
        self.assertLess(len(bomb), 1024 * 1024)
        tracemalloc.start()
        try:
            with self.assertRaises(TossApiError) as ctx:
                TossTransport._read_json(_Resp(bomb, "gzip"))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(ctx.exception.error_code, "invalid-response")
        self.assertLess(peak, MAX_DECODED_BODY_BYTES * 2 + 8 * 1024 * 1024)      # never near the 256 MiB it claims

    def test_truncated_and_corrupt_input_fail_closed(self):
        good = gzip.compress(b'{"a": ' + b"1" * 5000 + b"}")
        for bad in (good[:len(good) // 2], good[:-3], good[:12], b"\x1f\x8b" + b"garbage" * 5, good + b"\x00trailing-junk"):
            with self.subTest(size=len(bad)), self.assertRaises(TossApiError):
                TossTransport._read_json(_Resp(bad, "gzip"))

    def test_trailing_nul_padding_is_tolerated_like_gzip_decompress(self):
        data = gzip.compress(b'{"x": 1}') + b"\0\0\0\0"
        self.assertEqual(_gunzip_bounded(data), gzip.decompress(data))

    def test_many_members_decode_in_linear_time(self):
        data = gzip.compress(b"a") * 100000          # 100k concatenated members: a quadratic walk would take minutes
        began = time.monotonic()
        self.assertEqual(len(_gunzip_bounded(data)), 100000)
        self.assertLess(time.monotonic() - began, 10.0)

    def test_header_says_gzip_but_body_is_not(self):
        with self.assertRaises(TossApiError):
            TossTransport._read_json(_Resp(b'{"x": 1}', "gzip"))


if __name__ == "__main__":
    unittest.main()
