"""DATA-06 L2 tests for auto_trader.ml.collection_ledger (synthetic data only, no network, no app settings).

Validation tests need nothing. The DB tests run ONLY against an isolated loopback PostgreSQL configured through
FOLIO_TEST_PG_PORT / FOLIO_TEST_PG_USER (must start with folio_mvp_test_) / FOLIO_TEST_PG_PASSWORD and
FOLIO_MVP_ISOLATED=1; otherwise they are skipped. Each class creates and drops its own folio_mvp_test_ database
from auto_trader/schema.sql. Port 5432/8000 is refused.
"""
import os
import unittest
from unittest.mock import patch
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from auto_trader.ml import collection_ledger as L
from auto_trader.models import LiveStockCandle

KST = L.KST
PORT = os.environ.get("FOLIO_TEST_PG_PORT", "")
USER = os.environ.get("FOLIO_TEST_PG_USER", "")
PASSWORD = os.environ.get("FOLIO_TEST_PG_PASSWORD", "")
DB_READY = (os.environ.get("FOLIO_MVP_ISOLATED") == "1" and PORT.isdigit() and int(PORT) not in (5432, 8000)
            and USER.startswith("folio_mvp_test_"))
SCHEMA = Path(__file__).resolve().parents[1] / "auto_trader" / "schema.sql"


def kst(day, hour=0, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=KST)


def candle(day, close="70000", volume="10"):
    close = Decimal(close)
    return LiveStockCandle(timestamp=kst(day), open_price=close, high_price=close + 100, low_price=close - 100,
                           close_price=close, volume=Decimal(volume))


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


class ValidationTests(unittest.TestCase):
    def test_disabled_by_default_touches_nothing(self):
        def boom():
            raise AssertionError("connection must not be opened")
        out = L.collect_daily(boom, lambda s, c: [], ["005930"], market="KR", start=date(2026, 12, 1),
                              end=date(2026, 12, 2))
        self.assertEqual(out["status"], "SKIPPED_DISABLED")

    def test_session_validation(self):
        with self.assertRaises(ValueError):
            L.upsert_market_session(None, market="KR", trade_date=date(2026, 12, 1), is_open=True,
                                    session_kind="HOLIDAY", open_at=None, close_at=None, expected_1m_bars=None,
                                    source="t")
        with self.assertRaises(ValueError):
            L.upsert_market_session(None, market="KR", trade_date=date(2026, 12, 1), is_open=False,
                                    session_kind="REGULAR", open_at=None, close_at=None, expected_1m_bars=0,
                                    source="t")

    def test_quote_validation(self):
        t = datetime(2026, 12, 1, tzinfo=timezone.utc)
        with self.assertRaises(ValueError):       # observed after available
            L.save_quote_snapshot(None, symbol="A", observed_at=t + timedelta(1), available_at=t, collected_at=t,
                                  price=Decimal(1), raw_payload={})
        with self.assertRaises(ValueError):       # crossed book
            L.save_quote_snapshot(None, symbol="A", observed_at=t, available_at=t, collected_at=t,
                                  price=Decimal(1), best_bid=Decimal(5), best_ask=Decimal(4), raw_payload={})
        with self.assertRaises(ValueError):       # float is not accepted
            L.save_quote_snapshot(None, symbol="A", observed_at=t, available_at=t, collected_at=t,
                                  price=1.0, raw_payload={})

    def test_guards(self):
        for symbols in ([], ["A"] * 0, [f"S{i}" for i in range(L.MAX_SYMBOLS + 1)]):
            with self.assertRaises(ValueError):
                L.collect_daily(lambda: None, lambda s, c: [], symbols, market="KR", start=date(2026, 12, 1),
                                end=date(2026, 12, 2), enabled=True)


@unittest.skipUnless(DB_READY, "isolated loopback test PostgreSQL not configured")
class DbTests(unittest.TestCase):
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
            for table in ("ml_raw_candles", "ml_collection_tasks", "ml_quote_snapshots", "ml_universe_members",
                          "instrument_facts", "market_sessions", "ml_collection_runs"):
                conn.execute(sql.SQL("DELETE FROM {}").format(sql.Identifier(table)))
        self.days = [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)]     # Tue..Thu
        self.now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        patcher = patch.object(L, "DB_CLOCK_SHIFT", self.now - datetime.now(timezone.utc))      # synthetic clock -> real DB clock frame
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.connect() as conn:
            for day in self.days:
                self.session(conn, day)

    def session(self, conn, day, **kw):
        values = dict(market="KR", trade_date=day, is_open=True, session_kind="REGULAR", open_at=kst(day, 9),
                      close_at=kst(day, 15, 30), expected_1m_bars=391, source="synthetic")
        values.update(kw)
        return L.upsert_market_session(conn, **values)

    def rows(self, table, where="true", args=()):
        with self.connect() as conn:
            return conn.execute(f"SELECT * FROM {table} WHERE {where}", args).fetchall()

    def run_daily(self, fetch, symbols=("005930",), **kw):
        kw.setdefault("clock", Clock(self.now))
        return L.collect_daily(self.connect, fetch, list(symbols), market="KR", start=self.days[0],
                               end=self.days[-1], enabled=True, **kw)

    # -- sessions
    def test_session_idempotent_and_verified_protected(self):
        with self.connect() as conn:
            day = date(2026, 12, 4)
            self.assertEqual(self.session(conn, day), "INSERTED")
            self.assertEqual(self.session(conn, day), "UNCHANGED")
            self.assertEqual(self.session(conn, day, note="x"), "UPDATED")          # unverified may change
            self.session(conn, day, note="x", verified_at=self.now)
            with self.assertRaises(L.LedgerConflict):
                self.session(conn, day, note="changed")

    # -- facts / universe / quote
    def test_instrument_fact_unknown_stays_null_and_is_append_only(self):
        fact = SimpleNamespace(symbol=" 005930 ", observed_at=self.now, name="N", market=None, currency=None,
                               security_type=None, is_common_share=None, status=None,
                               krx_trading_suspended=None, liquidation_trading=None)
        with self.connect() as conn:
            self.assertTrue(L.save_instrument_fact(conn, fact, raw_payload={"a": 1}, source="TOSS"))
            fact.name = "other"
            self.assertFalse(L.save_instrument_fact(conn, fact, raw_payload={"a": 2}, source="TOSS"))
        row = self.rows("instrument_facts")[0]
        self.assertEqual((row["symbol"], row["name"], row["is_common_share"], row["krx_trading_suspended"]),
                         ("005930", "N", None, None))

    def test_universe_idempotent_and_closes_dropped(self):
        t1, t2 = self.now, self.now + timedelta(days=1)
        with self.connect() as conn:
            a = L.record_universe(conn, "U", [("A", "FIXED", None), ("B", "RANKING", 2)], valid_from=t1, observed_at=t1)
            again = L.record_universe(conn, "U", [("A", "FIXED", None), ("B", "RANKING", 2)], valid_from=t1, observed_at=t1)
            nxt = L.record_universe(conn, "U", [("A", "FIXED", None)], valid_from=t2, observed_at=t2)
            with self.assertRaises(L.LedgerConflict):
                L.record_universe(conn, "U", [("A", "FIXED", None)], valid_from=t1, observed_at=t1)
        self.assertEqual((a["added"], again["added"], again["closed"], nxt["closed"]), (2, 0, 0, 1))
        closed = {r["symbol"]: r["valid_to"] for r in self.rows("ml_universe_members")}
        self.assertEqual((closed["A"], closed["B"]), (None, t2))

    def test_quote_snapshot_stored_without_derived_fields(self):
        with self.connect() as conn:
            kw = dict(symbol="005930", observed_at=self.now, available_at=self.now, collected_at=self.now,
                      price=Decimal("70000"), raw_payload={"p": "70000"})
            self.assertTrue(L.save_quote_snapshot(conn, **kw))
            self.assertFalse(L.save_quote_snapshot(conn, **kw))
        row = self.rows("ml_quote_snapshots")[0]
        self.assertIsNone(row["day_turnover_cum"])
        self.assertIsNone(row["day_volume_cum"])

    # -- tasks
    def test_task_lease_attempts_and_terminal_states(self):
        key = L.TaskKey("STOCK_CANDLE", "TOSS", "A", "1d", self.days[0])
        with self.connect() as conn:
            self.assertTrue(L.ensure_task(conn, key, expected_count=1))
            self.assertFalse(L.ensure_task(conn, key, expected_count=1))
            self.assertTrue(L.claim_task(conn, key, now=self.now, lease_seconds=60))
            self.assertFalse(L.claim_task(conn, key, now=self.now + timedelta(seconds=30)))      # live lease
            self.assertTrue(L.claim_task(conn, key, now=self.now + timedelta(seconds=61)))        # expired lease
            self.assertEqual(L.finish_task(conn, key, now=self.now, got_count=1, expected_count=1), "DONE")
            self.assertFalse(L.claim_task(conn, key, now=self.now + timedelta(days=1)))            # DONE is final
            with self.assertRaises(L.LedgerConflict):
                L.finish_task(conn, key, now=self.now, got_count=1, expected_count=1)
        with self.connect() as conn:
            k2 = L.TaskKey("STOCK_CANDLE", "TOSS", "B", "1d", self.days[0])
            L.ensure_task(conn, k2, expected_count=1)
            for i in range(2):
                self.assertTrue(L.claim_task(conn, k2, now=self.now + timedelta(hours=i), max_attempts=2))
                L.finish_task(conn, k2, now=self.now, error="NETWORK: x")
            self.assertFalse(L.claim_task(conn, k2, now=self.now + timedelta(hours=9), max_attempts=2))
        self.assertEqual(self.rows("ml_collection_tasks", "symbol='B'")[0]["status"], "ABANDONED")

    # -- daily collection
    def test_daily_collect_then_rerun_is_idempotent_and_never_interpolates(self):
        data = {self.days[0]: candle(self.days[0]), self.days[2]: candle(self.days[2])}   # middle day missing
        calls = []

        def fetch(symbol, count):
            calls.append((symbol, count))
            return list(data.values())
        first = self.run_daily(fetch)
        self.assertEqual((first["status"], first["inserted"]), ("COMPLETED", 2))
        self.assertEqual(len(self.rows("ml_raw_candles")), 2)                              # no filled day
        status = {r["trade_date"]: r["status"] for r in self.rows("ml_collection_tasks")}
        self.assertEqual(status, {self.days[0]: "DONE", self.days[1]: "PARTIAL", self.days[2]: "DONE"})
        run = self.rows("ml_collection_runs")[0]
        self.assertEqual((run["price_adjustment"], run["params"]["turnover"]), ("UNKNOWN", "NOT_SUPPLIED"))
        raw = self.rows("ml_raw_candles")[0]
        self.assertEqual(raw["available_at"], raw["collected_at"])
        self.assertGreater(raw["available_at"], raw["event_at"])                            # receipt, not event time
        # missing day appears later -> only that task is re-requested; stored rows are untouched
        data[self.days[1]] = candle(self.days[1])
        before = {r["event_at"]: r["collected_at"] for r in self.rows("ml_raw_candles")}
        second = self.run_daily(fetch)
        self.assertEqual((second["inserted"], second["requests"]), (1, 1))
        after = {r["event_at"]: r["collected_at"] for r in self.rows("ml_raw_candles")}
        self.assertTrue(all(after[k] == v for k, v in before.items()))
        third = self.run_daily(fetch)                                                        # everything DONE
        self.assertEqual((third["requests"], third["inserted"]), (0, 0))

    def test_changed_provider_value_is_kept_as_conflict_not_overwritten(self):
        self.run_daily(lambda s, c: [candle(self.days[0], "70000")])
        with self.connect() as conn:       # force a retry of the same day
            conn.execute("UPDATE ml_collection_tasks SET status='PARTIAL',got_count=0 WHERE trade_date=%s", (self.days[0],))
        out = self.run_daily(lambda s, c: [candle(self.days[0], "99999")])
        self.assertEqual(out["conflicts"], 1)
        self.assertEqual([r["close_price"] for r in self.rows("ml_raw_candles")], [Decimal("70000")])

    def test_unknown_session_and_holiday_and_open_day_are_not_tasked(self):
        with self.connect() as conn:
            conn.execute("DELETE FROM market_sessions WHERE trade_date=%s", (self.days[1],))
            self.session(conn, self.days[2], is_open=False, session_kind="HOLIDAY", open_at=None, close_at=None,
                         expected_1m_bars=0)
        out = self.run_daily(lambda s, c: [candle(d) for d in self.days])
        self.assertEqual(out["unknown_session"], [self.days[1]])
        self.assertEqual([r["trade_date"] for r in self.rows("ml_collection_tasks")], [self.days[0]])
        self.assertEqual(len(self.rows("ml_raw_candles")), 1)
        # a session that has not closed yet is not collected
        with self.connect() as conn:
            self.session(conn, self.days[2], close_at=self.now + timedelta(hours=1), open_at=self.now - timedelta(hours=7))
        again = self.run_daily(lambda s, c: [candle(d) for d in self.days])
        self.assertEqual(len(self.rows("ml_raw_candles")), 1)
        self.assertEqual(again["inserted"], 0)

    def test_error_marks_task_failed_and_rate_limit_stops_run(self):
        class Limited(Exception):
            status_code = 429

        def fetch(symbol, count):
            raise Limited("too many")
        out = self.run_daily(fetch, symbols=("AAA", "BBB"))
        self.assertEqual((out["status"], out["stopped"], out["requests"]), ("FAILED", "rate_limit", 1))
        by_symbol = {}
        for r in self.rows("ml_collection_tasks"):
            by_symbol.setdefault(r["symbol"], set()).add(r["status"])
        self.assertEqual(by_symbol, {"AAA": {"FAILED"}, "BBB": {"PENDING"}})   # BBB untouched, resumable later
        self.assertIn("skipped:rate_limit", out["errors"]["BBB"])
        self.assertEqual(self.rows("ml_raw_candles"), [])
        self.assertIn("RATE_LIMIT", self.rows("ml_collection_tasks", "symbol='AAA'")[0]["last_error"])

    def test_request_and_time_budget(self):
        out = self.run_daily(lambda s, c: [candle(self.days[0])], symbols=("A", "B", "C"), max_requests=1)
        self.assertEqual((out["requests"], out["stopped"]), (1, "request_budget"))
        ticks = iter(range(0, 1000, 100))
        out = self.run_daily(lambda s, c: [], symbols=("D", "E"), time_budget_seconds=150,
                             monotonic=lambda: next(ticks))
        self.assertEqual(out["stopped"], "time_budget")

    def test_malformed_candle_fails_task_without_partial_write(self):
        bad = LiveStockCandle(timestamp=kst(self.days[0]), open_price=Decimal(1), high_price=Decimal(1),
                              low_price=Decimal(2), close_price=Decimal(1), volume=Decimal(1))
        out = self.run_daily(lambda s, c: [candle(self.days[1]), bad])
        self.assertEqual(out["status"], "FAILED")
        self.assertEqual(self.rows("ml_raw_candles"), [])
        self.assertEqual({r["status"] for r in self.rows("ml_collection_tasks")}, {"FAILED"})


if __name__ == "__main__":
    unittest.main()
