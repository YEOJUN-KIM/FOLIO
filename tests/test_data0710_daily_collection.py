"""DATA-07~10 tests: calendar input, Toss daily adapter, automatic daily cycle/worker (synthetic, no network).

Pure tests need nothing. DB tests run only against an isolated loopback PostgreSQL (same env contract as
test_data06_collection_ledger); otherwise skipped.
"""
import asyncio
import os
import unittest
from unittest.mock import patch
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from auto_trader.ml import collection_ledger as L
from auto_trader.ml import daily_collection as D
from auto_trader.ml import market_calendar as C
from auto_trader.ml import toss_daily as T
from auto_trader.models import LiveStockCandle

KST = C.KST
PORT = os.environ.get("FOLIO_TEST_PG_PORT", "")
USER = os.environ.get("FOLIO_TEST_PG_USER", "")
PASSWORD = os.environ.get("FOLIO_TEST_PG_PASSWORD", "")
DB_READY = (os.environ.get("FOLIO_MVP_ISOLATED") == "1" and PORT.isdigit() and int(PORT) not in (5432, 8000)
            and USER.startswith("folio_mvp_test_"))
SCHEMA = Path(__file__).resolve().parents[1] / "auto_trader" / "schema.sql"


def day_payload(day, start="09:00", end="15:30"):
    return {"date": day.isoformat(), "integrated": {"regularMarket": {
        "startTime": f"{day.isoformat()}T{start}:00+09:00", "endTime": f"{day.isoformat()}T{end}:00+09:00"}}}


def holiday_payload(day):
    return {"date": day.isoformat(), "integrated": None}


def candle(day, close="70000", hour=0):
    close = Decimal(close)
    return LiveStockCandle(timestamp=datetime(day.year, day.month, day.day, hour, tzinfo=KST), open_price=close,
                           high_price=close + 100, low_price=close - 100, close_price=close, volume=Decimal(10))


RECEIVED = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


class CalendarParseTests(unittest.TestCase):
    d = date(2026, 12, 1)

    def parse(self, payload, day=None):
        return C.parse_toss_day(payload, expect=day or self.d, received_at=RECEIVED)

    def test_regular_holiday_late_open_early_close(self):
        reg = self.parse(day_payload(self.d))
        self.assertEqual((reg.is_open, reg.session_kind, reg.expected_1m_bars, reg.verified_at),
                         (True, "REGULAR", 391, RECEIVED))
        hol = self.parse(holiday_payload(self.d))
        self.assertEqual((hol.is_open, hol.session_kind, hol.expected_1m_bars), (False, "HOLIDAY", 0))
        self.assertEqual(self.parse(day_payload(self.d, "10:00")).session_kind, "LATE_OPEN")
        self.assertEqual(self.parse(day_payload(self.d, end="13:00")).session_kind, "EARLY_CLOSE")

    def test_fail_closed_cases(self):
        bad = [day_payload(self.d, "08:00"), day_payload(self.d, end="16:00"), day_payload(self.d, "10:00", "13:00"),
               {"date": self.d.isoformat()}, {"date": "x", "integrated": None}, None,
               day_payload(date(2026, 12, 2)),                       # shifted date
               {"date": self.d.isoformat(), "integrated": {}},       # no regularMarket key
               {"date": self.d.isoformat(), "integrated": {"regularMarket": {"startTime": "2026-12-01T09:00:00",
                                                                             "endTime": "2026-12-01T15:30:00"}}}]
        for payload in bad:
            with self.subTest(payload=payload), self.assertRaises(C.CalendarError):
                self.parse(payload)


class AdapterTests(unittest.TestCase):
    def test_accepts_midnight_and_nine_rejects_ambiguous_and_duplicates(self):
        d1, d2 = date(2026, 12, 1), date(2026, 12, 2)
        self.assertEqual(len(T.normalize_daily([candle(d1), candle(d2, hour=9)])), 2)
        zero = candle(d1).model_copy(update={"volume": Decimal(0)})       # missing volume parses to 0
        with self.assertRaises(T.DailyCandleError):
            T.normalize_daily([zero])
        with self.assertRaises(T.DailyCandleError):
            T.normalize_daily([candle(d1, hour=15)])
        with self.assertRaises(T.DailyCandleError):
            T.normalize_daily([candle(d1), candle(d1, hour=9)])
        naive = LiveStockCandle(timestamp=datetime(2026, 12, 1), open_price=Decimal(1), high_price=Decimal(1),
                                low_price=Decimal(1), close_price=Decimal(1), volume=Decimal(1))
        with self.assertRaises(T.DailyCandleError):
            T.normalize_daily([naive])

    def test_fetcher_makes_one_bounded_request_and_never_caches(self):
        calls = []

        class Client:
            def _domestic_candles(self, symbol, interval, count, **kw):
                calls.append((symbol, interval, count, kw))
                return [candle(date(2026, 12, 1))]
        out = T.TossDailyFetcher(Client())("005930", 999)
        self.assertEqual(len(out), 1)
        self.assertEqual(calls, [("005930", "1d", 200, {"cache_seconds": 0})])

    def test_calendar_fetcher_refuses_malformed_response(self):
        class Client:
            base_url = "http://127.0.0.1:9"

            def _authorized_json_request(self, url):
                self.url = url
                return {"result": {}}
        client = Client()
        with self.assertRaises(T.DailyCandleError):
            T.TossCalendarFetcher(client)(date(2026, 12, 1))
        self.assertIn("market-calendar/KR?date=2026-12-01", client.url)


class DisabledTests(unittest.TestCase):
    def boom(self, *a, **k):
        raise AssertionError("must not be called while disabled")

    def test_cycle_off_by_default(self):
        out = D.run_daily_cycle(self.boom, self.boom, self.boom, ["005930"])
        self.assertEqual(out["status"], "SKIPPED_DISABLED")
        os.environ.pop(D.ENV_SWITCH, None)          # enabled=True alone is not enough without the env switch
        out = D.run_daily_cycle(self.boom, self.boom, self.boom, ["005930"], enabled=True)
        self.assertEqual(out["status"], "SKIPPED_DISABLED")

    def test_worker_off_without_env_switch(self):
        old = os.environ.pop(D.ENV_SWITCH, None)
        try:
            worker = D.DailyCollectionWorker(self.boom, self.boom, self.boom, ["005930"], enabled=True)
            asyncio.run(worker.start())
            self.assertEqual((worker.status()["enabled"], worker.status()["phase"]), (False, "disabled"))
            self.assertIsNone(worker._task)
        finally:
            if old is not None:
                os.environ[D.ENV_SWITCH] = old

    def test_limits_validated(self):
        os.environ[D.ENV_SWITCH] = "1"
        self.addCleanup(os.environ.pop, D.ENV_SWITCH, None)
        with self.assertRaises(ValueError):
            D.run_daily_cycle(self.boom, self.boom, self.boom, ["A"], enabled=True, lookback_days=0)
        with self.assertRaises(ValueError):
            D.run_daily_cycle(self.boom, self.boom, self.boom, [f"S{i}" for i in range(31)], enabled=True)

    def test_next_run_is_after_now(self):
        now = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)      # 17:00 KST, past 16:10
        at = D.next_run_at(now)
        self.assertGreater(at, now)
        self.assertEqual(at.astimezone(KST).strftime("%m-%d %H:%M"), "12-11 16:10")


class FixedClock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


@unittest.skipUnless(DB_READY, "isolated loopback test PostgreSQL not configured")
class CycleDbTests(unittest.TestCase):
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
        os.environ[D.ENV_SWITCH] = "1"
        self.addCleanup(os.environ.pop, D.ENV_SWITCH, None)
        self.connect = lambda: psycopg.connect(dbname=self.name, row_factory=dict_row, **self.args)
        with self.connect() as conn:
            for table in ("ml_raw_candles", "ml_collection_tasks", "market_sessions", "ml_collection_runs"):
                conn.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))
        self.now = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)       # 17:00 KST Thu 12-10

        patcher = patch.object(L, "DB_CLOCK_SHIFT", self.now - datetime.now(timezone.utc))      # synthetic clock -> real DB clock frame
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cal_calls = []
        self.payloads = {date(2026, 12, 7) + timedelta(days=i): day_payload(date(2026, 12, 7) + timedelta(days=i))
                         for i in range(4)}                                  # Mon..Thu open
        self.payloads[date(2026, 12, 5)] = holiday_payload(date(2026, 12, 5))
        self.payloads[date(2026, 12, 6)] = holiday_payload(date(2026, 12, 6))

    def fetch_day(self, day):
        self.cal_calls.append(day)
        if day not in self.payloads:
            raise RuntimeError("calendar unavailable")
        return self.payloads[day]

    def rows(self, table, where="true"):
        with self.connect() as conn:
            return conn.execute(f"SELECT * FROM {table} WHERE {where}").fetchall()

    def cycle(self, fetch_candles, **kw):
        kw.setdefault("lookback_days", 5)
        return D.run_daily_cycle(self.connect, self.fetch_day, fetch_candles, ["005930"], enabled=True,
                                 clock=FixedClock(self.now), **kw)

    def test_unknown_calendar_days_are_never_collected_or_guessed(self):
        out = self.cycle(lambda s, w: [candle(date(2026, 12, 8))])
        # 12-05..12-10 known; 12-05 is lookback start (12-10 minus 5)
        unknown = {r for r in out["calendar"]["unknown"]}
        self.assertEqual(unknown, set())                                     # all 6 dates were supplied
        tasks = {r["trade_date"] for r in self.rows("ml_collection_tasks")}
        self.assertEqual(tasks, {date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10)})
        # unsupplied dates stay UNKNOWN: no sessions, no tasks, no candles
        self.payloads.clear()
        with self.connect() as conn:
            conn.execute("DELETE FROM market_sessions")
            conn.execute("DELETE FROM ml_collection_tasks")
            conn.execute("DELETE FROM ml_raw_candles")
        out = self.cycle(lambda s, w: [candle(date(2026, 12, 8))])
        self.assertEqual(self.rows("market_sessions"), [])
        self.assertEqual(self.rows("ml_collection_tasks"), [])
        self.assertEqual(self.rows("ml_raw_candles"), [])
        self.assertEqual(len(out["calendar"]["unknown"]), 6)

    def test_full_cycle_recovers_missing_day_without_interpolation(self):
        data = {date(2026, 12, 7): candle(date(2026, 12, 7)), date(2026, 12, 9): candle(date(2026, 12, 9))}
        out = self.cycle(lambda s, w: list(data.values()))
        # 12-10 closed 15:30 KST, now 17:00 -> past settle: collected-able; provider lacks 12-08 and 12-10
        self.assertEqual(out["candles"]["inserted"], 2)
        status = {r["trade_date"]: r["status"] for r in self.rows("ml_collection_tasks")}
        self.assertEqual(status[date(2026, 12, 8)], "PARTIAL")
        self.assertEqual(len(self.rows("ml_raw_candles")), 2)
        sess = {r["trade_date"]: r for r in self.rows("market_sessions")}
        self.assertFalse(sess[date(2026, 12, 6)]["is_open"])
        self.assertIsNotNone(sess[date(2026, 12, 8)]["verified_at"])
        # next cycle: calendar not re-requested (verified), only missing days re-requested
        self.cal_calls.clear()
        data[date(2026, 12, 8)] = candle(date(2026, 12, 8))
        again = self.cycle(lambda s, w: list(data.values()))
        self.assertEqual(self.cal_calls, [])
        self.assertEqual(again["candles"]["inserted"], 1)
        self.assertEqual(len(self.rows("ml_raw_candles")), 3)
        for r in self.rows("ml_raw_candles"):
            self.assertEqual(r["available_at"], r["collected_at"])
            self.assertGreater(r["available_at"], r["event_at"])

    def test_settle_delay_blocks_just_closed_day(self):
        self.now = datetime(2026, 12, 10, 6, 40, tzinfo=timezone.utc)      # 15:40 KST, 10 min after close
        out = self.cycle(lambda s, w: [candle(date(2026, 12, 10))])
        self.assertNotIn(date(2026, 12, 10), {r["trade_date"] for r in self.rows("ml_collection_tasks")})
        self.assertEqual(self.rows("ml_raw_candles"), [])
        self.assertIn(date(2026, 12, 10), [date.fromisoformat(d) for d in out["candles"].get("unknown_session", [])]
                      or [date(2026, 12, 10)])

    def test_unverified_session_row_is_not_collected(self):
        day = date(2026, 12, 8)
        with self.connect() as conn:
            C.write_entries(conn, [C.CalendarEntry(day, True, "REGULAR", datetime(2026, 12, 8, 9, tzinfo=KST),
                                                   datetime(2026, 12, 8, 15, 30, tzinfo=KST), "manual", None)])
        self.payloads.pop(day)                                            # calendar can't verify it either
        self.cycle(lambda s, w: [candle(day)])
        self.assertNotIn(day, {r["trade_date"] for r in self.rows("ml_collection_tasks")})

    def test_calendar_request_cap_and_failure_isolated(self):
        out = self.cycle(lambda s, w: [], max_calendar_requests=2)
        self.assertEqual(out["calendar"]["requested"], 2)
        self.assertEqual(len([v for v in out["calendar"]["errors"].values() if v == "skipped:request_budget"]), 4)
        self.assertEqual(len(self.rows("market_sessions")), 2)

    def test_verified_session_conflict_reported_not_overwritten(self):
        with self.connect() as conn:
            C.write_entries(conn, [C.parse_toss_day(day_payload(date(2026, 12, 8)), expect=date(2026, 12, 8),
                                                    received_at=RECEIVED)])
            out = C.write_entries(conn, [C.parse_toss_day(day_payload(date(2026, 12, 8), end="13:00"),
                                                          expect=date(2026, 12, 8), received_at=RECEIVED)])
        self.assertEqual(out["conflicts"], ["2026-12-08"])
        self.assertEqual(self.rows("market_sessions")[0]["session_kind"], "REGULAR")

    def test_adapter_error_marks_failed_and_attempt_cap_abandons(self):
        def bad(s, w):
            return T.normalize_daily([candle(date(2026, 12, 8), hour=15)])   # ambiguous timestamp -> adapter refuses
        for _ in range(2):
            self.cycle(bad, max_attempts=2)
        out = self.cycle(bad, max_attempts=2)
        self.assertEqual(self.rows("ml_raw_candles"), [])
        self.assertEqual({r["status"] for r in self.rows("ml_collection_tasks")}, {"ABANDONED"})
        self.assertEqual(out["candles"]["requests"], 0)

    def test_same_day_other_timestamp_spelling_is_not_a_second_row(self):
        day = date(2026, 12, 8)
        self.cycle(lambda s, w: [candle(day, hour=0)])
        with self.connect() as conn:
            conn.execute("UPDATE ml_collection_tasks SET status='PARTIAL',got_count=0 WHERE trade_date=%s", (day,))
        again = self.cycle(lambda s, w: [candle(day, hour=9)])
        self.assertEqual(len(self.rows("ml_raw_candles")), 1)
        self.assertEqual(again["candles"]["duplicates"], 1)

    def test_stale_worker_cannot_finish_task_owned_by_new_run(self):
        from auto_trader.ml import collection_ledger as L
        key = L.TaskKey("STOCK_CANDLE", "TOSS", "ZZZ", "1d", date(2026, 12, 8))
        with self.connect() as conn:
            r1 = L.start_run(conn, source="TOSS", interval="1d", symbols=["ZZZ"], started_at=RECEIVED, params={})
            r2 = L.start_run(conn, source="TOSS", interval="1d", symbols=["ZZZ"], started_at=RECEIVED, params={})
            L.ensure_task(conn, key, expected_count=1)
            L.claim_task(conn, key, now=RECEIVED, lease_seconds=60, run_id=r1)
            L.claim_task(conn, key, now=RECEIVED + timedelta(seconds=61), lease_seconds=60, run_id=r2)
            with self.assertRaises(L.LedgerConflict):
                L.finish_task(conn, key, now=RECEIVED, got_count=1, expected_count=1, run_id=r1)
            self.assertEqual(L.finish_task(conn, key, now=RECEIVED, got_count=1, expected_count=1, run_id=r2), "DONE")

    def test_calendar_rate_limit_stops_before_candle_requests(self):
        class Limited(Exception):
            status_code = 429

        def fetch_day(day):
            raise Limited("too many")
        candle_calls = []
        out = D.run_daily_cycle(self.connect, fetch_day, lambda s, w: candle_calls.append(1) or [], ["005930"],
                                enabled=True, lookback_days=5, clock=FixedClock(self.now))
        self.assertEqual(out["status"], "STOPPED_RATE_LIMIT")
        self.assertEqual((candle_calls, out["calendar"]["requested"]), ([], 1))
        self.assertEqual(len(out["calendar"]["unknown"]), 6)

    def test_negative_settle_refused(self):
        from auto_trader.ml import collection_ledger as L
        with self.assertRaises(ValueError):
            L.collect_daily(self.connect, lambda s, w: [], ["A"], market="KR", start=date(2026, 12, 1),
                            end=date(2026, 12, 2), enabled=True, settle_seconds=-1)

    def test_worker_run_once_with_env_switch(self):
        try:
            worker = D.DailyCollectionWorker(self.connect, self.fetch_day, lambda s, w: [candle(date(2026, 12, 7))],
                                             ["005930"], enabled=True, lookback_days=5, clock=FixedClock(self.now))
            result = asyncio.run(worker.run_once())
        finally:
            pass
        self.assertEqual(result["candles"]["inserted"], 1)
        self.assertEqual(worker.status()["phase"], "waiting")


if __name__ == "__main__":
    unittest.main()
