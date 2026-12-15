"""DATA-11 tests: daily collection wired into the app (budget over real HTTP attempts, worker guards, lifespan).

Everything is synthetic: a fake urlopen (no socket), a mock broker, a throwaway loopback PostgreSQL for the DB
tests (same env contract as test_data06 / test_data0710; skipped otherwise). No real Toss call, no operating DB.
"""
import asyncio
import io
import json
import os
import threading
import time
import unittest
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from email.message import Message
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from auto_trader import lifecycle, main, runtime, settings as settings_module
from auto_trader.brokers.toss.client import TossClient
from auto_trader.ml import daily_collection as D
from auto_trader.ml import toss_daily as T
from auto_trader.ml import collection_ledger as L

KST = T.KST
OPEN = "auto_trader.brokers.toss.transport._open_without_redirect"     # used by every capped (budgeted) request
PORT = os.environ.get("FOLIO_TEST_PG_PORT", "")
USER = os.environ.get("FOLIO_TEST_PG_USER", "")
PASSWORD = os.environ.get("FOLIO_TEST_PG_PASSWORD", "")
DB_READY = (os.environ.get("FOLIO_MVP_ISOLATED") == "1" and PORT.isdigit() and int(PORT) not in (5432, 8000)
            and USER.startswith("folio_mvp_test_"))
SCHEMA = Path(__file__).resolve().parents[1] / "auto_trader" / "schema.sql"


def http_error(code):
    return HTTPError("http://127.0.0.1:9/x", code, "err", Message(), io.BytesIO(b"{}"))


def fake_client():
    client = TossClient(base_url="http://127.0.0.1:9", client_id="x", client_secret="y", timeout=2)
    client._access_token = "t"
    client._token_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
    return client


class BudgetOverRealHttpTests(unittest.TestCase):
    """The Toss transport retries a failing GET itself: the budget must count and cap those real attempts."""

    def run_fetch(self, *, max_http, seconds, status=500, which="candles"):
        budget = T.CycleBudget(seconds, max_http)
        client = fake_client()
        calls = []

        def urlopen(request, timeout=None):
            calls.append(request.full_url)
            raise http_error(status)
        with patch(OPEN, lambda request, timeout=None: urlopen(request, timeout)):
            fetcher = T.TossDailyFetcher(client, budget) if which == "candles" else T.TossCalendarFetcher(client, budget)
            arg = ("005930", 5) if which == "candles" else (date(2026, 12, 1),)
            with self.assertRaises(Exception) as ctx:
                fetcher(*arg)
        return calls, ctx.exception, budget

    def test_http_attempt_cap_includes_transport_retries(self):
        calls, error, budget = self.run_fetch(max_http=2, seconds=30)
        self.assertEqual(len(calls), 2)                        # unbudgeted the transport would have made 3
        self.assertIsInstance(error, T.CycleBudgetExhausted)
        self.assertTrue(error.attempted and error.stop_cycle)
        self.assertEqual(budget.summary()["http_requests"], 2)

    def test_calendar_request_is_counted_and_a_5xx_is_not_retried_by_the_transport(self):
        calls, error, budget = self.run_fetch(max_http=1, seconds=30, which="calendar")
        self.assertEqual(len(calls), 1)
        self.assertNotIsInstance(error, T.CycleBudgetExhausted)       # only chart GETs are retried on 5xx
        self.assertEqual(budget.summary()["http_requests"], 1)
        self.assertTrue(budget.exhausted())

    def test_time_budget_stops_before_a_retry_backoff_that_does_not_fit(self):
        began = time.monotonic()
        calls, error, _ = self.run_fetch(max_http=50, seconds=0.3)
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(error, T.CycleBudgetExhausted)
        self.assertLess(time.monotonic() - began, 2.0)

    def test_exhausted_budget_sends_nothing_and_reports_not_attempted(self):
        budget = T.CycleBudget(30, 1)
        client = fake_client()
        calls = []

        def urlopen(request, timeout=None):
            calls.append(1)
            raise http_error(404)
        with patch(OPEN, lambda request, timeout=None: urlopen(request, timeout)):
            with self.assertRaises(Exception):
                T.TossDailyFetcher(client, budget)("005930", 5)      # the one allowed request
            with self.assertRaises(T.CycleBudgetExhausted) as ctx:
                T.TossCalendarFetcher(client, budget)(date(2026, 12, 1))   # shared budget is spent
        self.assertEqual(len(calls), 1)
        self.assertFalse(ctx.exception.attempted)
        self.assertTrue(budget.exhausted())

    def test_non_budget_errors_are_not_converted(self):
        calls, error, _ = self.run_fetch(max_http=50, seconds=30, status=404)
        self.assertEqual(len(calls), 1)
        self.assertNotIsInstance(error, T.CycleBudgetExhausted)

    def test_abort_hook_blocks_the_http_attempt_itself(self):
        flag = {"stop": False}
        budget = T.CycleBudget(30, 50, abort=lambda: flag["stop"])
        client, calls = fake_client(), []

        def urlopen(request, timeout=None):
            calls.append(1)
            flag["stop"] = True                         # ownership lost / shutdown after the first attempt
            raise http_error(500)
        with patch(OPEN, lambda request, timeout=None: urlopen(request, timeout)):
            with self.assertRaises(T.CycleBudgetExhausted) as ctx:
                T.TossDailyFetcher(client, budget)("005930", 5)        # transport would retry: it must not
        self.assertEqual(len(calls), 1)
        self.assertTrue(ctx.exception.attempted)
        with patch(OPEN, lambda request, timeout=None: urlopen(request, timeout)):
            with self.assertRaises(T.CycleBudgetExhausted) as ctx:
                T.TossCalendarFetcher(client, budget)(date(2026, 12, 1))
        self.assertEqual((len(calls), ctx.exception.attempted), (1, False))

    def test_local_rate_limit_cooldown_sends_nothing_and_is_not_an_attempt(self):
        client = fake_client()
        client._group_rate_limit_until["MARKET_DATA_CHART"] = time.monotonic() + 60
        budget = T.CycleBudget(30, 5)
        with patch(OPEN, lambda request, timeout=None: self.fail("no HTTP while cooling down")):
            with self.assertRaises(T.CycleBudgetExhausted) as ctx:
                T.TossDailyFetcher(client, budget)("005930", 5)
        self.assertFalse(ctx.exception.attempted)
        self.assertEqual(budget.summary()["http_requests"], 0)

    def test_redirect_is_not_followed_so_the_cap_stays_exact(self):
        import http.server
        hits = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()

            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = fake_client()
            client.base_url = f"http://127.0.0.1:{server.server_address[1]}"
            budget = T.CycleBudget(30, 1)
            with self.assertRaises(Exception) as ctx:
                T.TossCalendarFetcher(client, budget)(date(2026, 12, 1))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(len(hits), 1)                      # the redirect target was never requested
        self.assertEqual(getattr(ctx.exception, "status_code", None), 302)

    def test_request_budget_without_cap_behaves_as_before(self):
        from auto_trader.brokers.toss.request_budget import RequestBudget
        budget = RequestBudget(5, 1)
        budget.reserve_request()
        self.assertIsNone(budget.max_requests)
        with self.assertRaises(ValueError):
            RequestBudget(5, 1, max_requests=0)


class CalendarShapeTests(unittest.TestCase):
    def test_null_regular_market_with_another_session_is_unknown_not_holiday(self):
        from auto_trader.ml import market_calendar as C
        day = date(2026, 12, 1)
        payload = {"date": day.isoformat(), "integrated": {"regularMarket": None, "preMarket": {
            "startTime": f"{day.isoformat()}T08:00:00+09:00", "endTime": f"{day.isoformat()}T08:50:00+09:00"}}}
        with self.assertRaises(C.CalendarError):
            C.parse_toss_day(payload, expect=day, received_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
        ok = {"date": day.isoformat(), "integrated": {"regularMarket": None, "preMarket": None}}
        entry = C.parse_toss_day(ok, expect=day, received_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
        self.assertFalse(entry.is_open)


class SettingsAndWiringTests(unittest.TestCase):
    def test_default_is_off_with_no_symbols(self):
        cfg = settings_module.load_settings()
        self.assertFalse(cfg.ml_daily_collection_enabled)
        self.assertEqual(cfg.ml_daily_collection_symbols, ())

    def load(self, **env):
        with patch.dict(os.environ, env):
            return settings_module.load_settings()

    def test_symbol_and_limit_validation_fails_closed(self):
        cfg = self.load(ML_DAILY_COLLECTION_SYMBOLS=" 005930 , 005930,000660 ")
        self.assertEqual(cfg.ml_daily_collection_symbols, ("005930", "000660"))
        for bad in ({"ML_DAILY_COLLECTION_SYMBOLS": ",".join(f"A{i:05d}" for i in range(31))},
                    {"ML_DAILY_COLLECTION_SYMBOLS": "005930;DROP"},
                    {"ML_DAILY_COLLECTION_LOOKBACK_DAYS": "61"},
                    {"ML_DAILY_COLLECTION_BUDGET_SECONDS": "5"},
                    {"ML_DAILY_COLLECTION_MAX_HTTP_REQUESTS": "0"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.load(**bad)

    def test_runtime_worker_is_disabled_without_switches(self):
        worker = runtime.ml_daily_collection_worker
        self.assertFalse(worker.enabled)
        self.assertIn(worker.status()["phase"], ("disabled", "stopped"))   # "stopped" after another test ran lifespan
        self.assertFalse(worker.status()["enabled"])
        asyncio.run(worker.start())
        self.assertIsNone(worker._task)

    def test_all_three_switches_are_required(self):
        def build(daily, master, symbols, isolated=False, env="1"):
            with patch.dict(os.environ, {D.ENV_SWITCH: env}), \
                 patch.object(runtime.paper_mvp_isolated, "requested", return_value=isolated):
                return D.DailyCollectionWorker(
                    None, None, None, symbols, enabled=(daily and master and not isolated)).enabled
        self.assertTrue(build(True, True, ["005930"]))
        self.assertFalse(build(False, True, ["005930"]))
        self.assertFalse(build(True, False, ["005930"]))
        self.assertFalse(build(True, True, ["005930"], isolated=True))
        self.assertFalse(build(True, True, ["005930"], env="0"))

    def test_runtime_fetchers_require_a_configured_client_and_use_the_budget(self):
        worker = runtime.ml_daily_collection_worker
        old = worker.client
        try:
            worker.client = NS(configured=False)
            with self.assertRaises(RuntimeError):
                runtime._daily_fetchers(T.CycleBudget(10, 5))
            worker.client = fake_client()
            budget = T.CycleBudget(10, 5)
            fetch_day, fetch_candles = runtime._daily_fetchers(budget)
            self.assertIs(fetch_day.budget, budget)
            self.assertIs(fetch_candles.budget, budget)
        finally:
            worker.client = old


class LifespanTests(unittest.IsolatedAsyncioTestCase):
    def patches(self, stack, daily, configured):
        worker = lambda: NS(start=AsyncMock(), stop=AsyncMock())
        recorder, candidates, collection, quality, macro = (worker() for _ in range(5))
        broker, engine = Mock(snapshot_metadata={}), Mock()
        stream = NS(close=AsyncMock())
        workspace = NS(user_id=None, broker=broker, engine=engine, quote_stream=stream)
        for name in ("acquire", "start_watchdog", "release", "ensure_owned"):          # never touch a real database lock
            stack.enter_context(patch.object(lifecycle.single_instance, name, Mock()))
        stack.enter_context(patch.object(lifecycle.single_instance, "stop_watchdog", AsyncMock()))
        stack.enter_context(patch.object(lifecycle, "initialize"))
        stack.enter_context(patch.object(lifecycle, "initialize_ownership", return_value=None))
        if configured:
            stack.enter_context(patch.object(lifecycle, "_startup_readiness", return_value={"ready": False}))
            stack.enter_context(patch.object(lifecycle, "reconcile_saved_real_orders", Mock()))

            async def idle(_task):
                return None
            stack.enter_context(patch.object(lifecycle, "long_term_candidate_worker", idle))
        client = NS(configured=configured, warm_domestic_stock_directory=Mock(return_value=(0, 0)))
        for name, value in {"legacy_workspace": workspace, "broker": broker, "engine": engine,
                            "toss_client": client, "workspaces": NS(items={}),
                            "paper_state": Mock(return_value=workspace), "ml_decision_recorder": recorder,
                            "ml_candidate_recorder": candidates, "ml_collection_worker": collection,
                            "ml_quality_worker": quality, "ml_macro_worker": macro,
                            "ml_daily_collection_worker": daily, "_stop_all_paper_engines": AsyncMock(),
                            "_restore_paper_strategy": Mock(return_value=None)}.items():
            stack.enter_context(patch.object(runtime, name, value))
        return macro

    async def test_daily_worker_starts_after_macro_and_stops_on_shutdown(self):
        order = []
        daily = NS(start=AsyncMock(side_effect=lambda: order.append("daily")), stop=AsyncMock())
        with ExitStack() as stack:
            macro = self.patches(stack, daily, configured=True)
            macro.start.side_effect = lambda: order.append("macro")
            async with main.app.router.lifespan_context(main.app):
                daily.start.assert_awaited_once()
                daily.stop.assert_not_awaited()
            daily.stop.assert_awaited_once()
        self.assertEqual(order, ["macro", "daily"])

    async def test_daily_start_failure_does_not_stop_the_app_or_other_workers(self):
        daily = NS(start=AsyncMock(side_effect=RuntimeError("boom")), stop=AsyncMock())
        with ExitStack() as stack:
            macro = self.patches(stack, daily, configured=True)
            async with main.app.router.lifespan_context(main.app):
                pass
            macro.stop.assert_awaited_once()
            daily.stop.assert_awaited_once()

    async def test_not_started_without_broker_connection(self):
        daily = NS(start=AsyncMock(), stop=AsyncMock())
        with ExitStack() as stack:
            self.patches(stack, daily, configured=False)
            async with main.app.router.lifespan_context(main.app):
                daily.start.assert_not_awaited()
            daily.stop.assert_awaited_once()

    async def test_ownership_loss_fence_stops_daily_worker_even_if_others_fail(self):
        daily = NS(stop=AsyncMock())
        failing = NS(stop=AsyncMock(side_effect=RuntimeError("x")))
        with patch.object(runtime, "ml_daily_collection_worker", daily), \
             patch.object(runtime, "ml_collection_worker", failing), \
             patch.object(runtime, "ml_quality_worker", NS(stop=AsyncMock())), \
             patch.object(runtime, "ml_macro_worker", NS(stop=AsyncMock())), \
             patch.object(runtime, "ml_candidate_recorder", NS(stop=AsyncMock())), \
             patch.object(runtime, "ml_decision_recorder", NS(stop=AsyncMock())), \
             patch.object(runtime, "_stop_all_paper_engines", AsyncMock()):
            await lifecycle._fence_workers()
        daily.stop.assert_awaited_once()


@unittest.skipUnless(DB_READY, "isolated loopback test PostgreSQL not configured")
class DailyDbTests(unittest.TestCase):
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
        self.now = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)      # 17:00 KST Thu
        patcher = patch.object(L, "DB_CLOCK_SHIFT", self.now - datetime.now(timezone.utc))      # synthetic clock -> real DB clock frame
        patcher.start()
        self.addCleanup(patcher.stop)
        self.step = 0

    def clock(self):
        self.step += 1
        return self.now + timedelta(seconds=self.step)

    def rows(self, table, where="true"):
        with self.connect() as conn:
            return conn.execute(f"SELECT * FROM {table} WHERE {where}").fetchall()

    @staticmethod
    def day_payload(day):
        return {"date": day.isoformat(), "integrated": {"regularMarket": {
            "startTime": f"{day.isoformat()}T09:00:00+09:00", "endTime": f"{day.isoformat()}T15:30:00+09:00"}}}

    # ---- whole-cycle limits
    def test_total_time_covers_the_calendar_phase_too(self):
        ticks = iter(range(0, 10_000, 40))              # every monotonic() call advances 40 seconds
        candle_calls = []
        out = D.run_daily_cycle(self.connect, lambda d: self.day_payload(d), lambda s, w: candle_calls.append(1) or [],
                                ["005930"], enabled=True, lookback_days=5, total_seconds=100, clock=self.clock,
                                monotonic_clock=lambda: float(next(ticks)))
        self.assertEqual(out["status"], "STOPPED_BUDGET")
        self.assertEqual(candle_calls, [])
        self.assertLess(out["calendar"]["requested"], 6)               # the calendar itself stopped early
        self.assertEqual(out["calendar"]["stopped"], "stop_requested")
        self.assertGreater(len(out["calendar"]["unknown"]), 0)         # unfetched days stay UNKNOWN, none guessed
        self.assertEqual(self.rows("ml_raw_candles"), [])

    def test_untried_budget_stop_returns_the_attempt_and_skips_the_other_symbols(self):
        for day in (date(2026, 12, 7), date(2026, 12, 8)):
            with self.connect() as conn:
                from auto_trader.ml import market_calendar as C
                C.write_entries(conn, [C.parse_toss_day(self.day_payload(day), expect=day, received_at=self.now)])
        seen = []

        def fetch(symbol, window):
            seen.append(symbol)
            raise T.CycleBudgetExhausted("request_budget", attempted=False)
        out = L.collect_daily(self.connect, fetch, ["AAA111", "BBB222"], market="KR", start=date(2026, 12, 7),
                              end=date(2026, 12, 8), enabled=True, clock=self.clock, require_verified=True)
        self.assertEqual(seen, ["AAA111"])
        self.assertEqual(out["stopped"], "cycle_budget")
        tasks = self.rows("ml_collection_tasks", "symbol='AAA111'")
        self.assertEqual({(r["status"], r["attempts"]) for r in tasks}, {("PENDING", 0)})   # nothing was tried
        self.assertEqual({(r["status"], r["attempts"], r["collection_run_id"])
                          for r in self.rows("ml_collection_tasks", "symbol='BBB222'")}, {("PENDING", 0, None)})

    def test_attempted_budget_stop_consumes_the_attempt(self):
        day = date(2026, 12, 8)
        from auto_trader.ml import market_calendar as C
        with self.connect() as conn:
            C.write_entries(conn, [C.parse_toss_day(self.day_payload(day), expect=day, received_at=self.now)])

        def fetch(symbol, window):
            raise T.CycleBudgetExhausted("time_budget", attempted=True)
        out = L.collect_daily(self.connect, fetch, ["AAA111"], market="KR", start=day, end=day, enabled=True,
                              clock=self.clock, require_verified=True)
        self.assertEqual(out["stopped"], "cycle_budget")
        self.assertEqual({(r["status"], r["attempts"]) for r in self.rows("ml_collection_tasks")}, {("FAILED", 1)})

    def test_should_stop_before_claiming_leaves_tasks_untouched(self):
        day = date(2026, 12, 8)
        from auto_trader.ml import market_calendar as C
        with self.connect() as conn:
            C.write_entries(conn, [C.parse_toss_day(self.day_payload(day), expect=day, received_at=self.now)])
        out = L.collect_daily(self.connect, lambda s, w: self.fail("no request after stop"), ["AAA111"], market="KR",
                              start=day, end=day, enabled=True, clock=self.clock, require_verified=True,
                              should_stop=lambda: True)
        self.assertEqual(out["requests"], 0)
        self.assertEqual({(r["status"], r["attempts"]) for r in self.rows("ml_collection_tasks")}, {("PENDING", 0)})

    def test_calendar_budget_stop_ends_the_cycle_even_if_budget_remains(self):
        def fetch_day(day):
            raise T.CycleBudgetExhausted("wait_exceeds_time_budget", attempted=True)
        out = D.run_daily_cycle(self.connect, fetch_day, lambda s, w: self.fail("no candle request"), ["005930"],
                                enabled=True, lookback_days=5, clock=self.clock, total_seconds=600)
        self.assertEqual((out["status"], out["calendar"]["stopped"]), ("STOPPED_BUDGET", "cycle_budget"))

    def test_response_in_hand_is_discarded_when_ownership_is_lost(self):
        day = date(2026, 12, 8)
        from auto_trader.ml import market_calendar as C
        with self.connect() as conn:
            C.write_entries(conn, [C.parse_toss_day(self.day_payload(day), expect=day, received_at=self.now)])
        state = {"owned": True}

        def fetch(symbol, window):
            state["owned"] = False                      # lost while the request was in flight
            return [T.LiveStockCandle(timestamp=datetime(2026, 12, 8, tzinfo=KST), open_price=Decimal(1),
                                      high_price=Decimal(2), low_price=Decimal(1), close_price=Decimal(2),
                                      volume=Decimal(5))]
        out = L.collect_daily(self.connect, fetch, ["AAA111", "BBB222"], market="KR", start=day, end=day,
                              enabled=True, clock=self.clock, require_verified=True,
                              should_stop=lambda: not state["owned"], should_abort=lambda: not state["owned"])
        self.assertEqual(self.rows("ml_raw_candles"), [])
        self.assertEqual(out["stopped"], "cycle_budget")
        self.assertEqual({(r["status"], r["attempts"]) for r in self.rows("ml_collection_tasks")}, {("PENDING", 0)})

    def test_stop_that_cannot_finish_raises_and_blocks_restart(self):
        entered, release = threading.Event(), threading.Event()

        def stuck(symbol, window):
            entered.set()
            release.wait(10)
            return []
        w = self.worker(fetch=stuck)

        async def scenario():
            first = asyncio.ensure_future(w.run_once())
            await asyncio.get_running_loop().run_in_executor(None, entered.wait, 10)
            with patch.object(D, "STOP_WAIT_SECONDS", 0.2):
                with self.assertRaises(RuntimeError):
                    await w.stop()
            self.assertEqual(w.status()["phase"], "stopping")
            await w.start()                              # must not clear the flag under the live thread
            self.assertTrue(w._stop.is_set())
            self.assertIsNone(w._task)
            release.set()
            await first
        asyncio.run(scenario())

    def test_limits_are_validated(self):
        for kw in ({"lookback_days": 0}, {"total_seconds": 0}, {"total_seconds": 901}, {"max_requests": 0},
                   {"max_requests": 61}, {"max_calendar_requests": 0}):
            with self.assertRaises(ValueError, msg=str(kw)):
                D.run_daily_cycle(self.connect, lambda d: {}, lambda s, w: [], ["005930"], enabled=True, **kw)
        with self.assertRaises(ValueError):
            D.run_daily_cycle(self.connect, lambda d: {}, lambda s, w: [], [], enabled=True)

    # ---- worker behaviour
    def worker(self, **kw):
        kw.setdefault("lookback_days", 5)
        kw.setdefault("clock", self.clock)
        return D.DailyCollectionWorker(self.connect, lambda d: self.day_payload(d), kw.pop("fetch", lambda s, w: []),
                                       ["005930"], enabled=True, **kw)

    def test_guard_loss_and_busy_skip_without_any_request(self):
        calls = []
        w = self.worker(fetch=lambda s, win: calls.append(1) or [], guard=lambda: False)
        self.assertEqual(asyncio.run(w.run_once())["status"], "SKIPPED_NOT_OWNER")
        w = self.worker(fetch=lambda s, win: calls.append(1) or [], busy=lambda: True)
        self.assertEqual(asyncio.run(w.run_once())["status"], "SKIPPED_BUSY")
        self.assertEqual((calls, self.rows("ml_collection_runs"), self.rows("market_sessions")), ([], [], []))

    def test_no_duplicate_concurrent_cycle_and_stop_ends_a_running_cycle(self):
        entered, release = threading.Event(), threading.Event()
        requests = []

        def slow_fetch(symbol, window):
            requests.append(symbol)
            entered.set()
            release.wait(10)
            return []
        w = self.worker(fetch=slow_fetch)

        async def scenario():
            first = asyncio.ensure_future(w.run_once())
            await asyncio.get_running_loop().run_in_executor(None, entered.wait, 10)
            second = await w.run_once()                       # same process, cycle already running
            stopper = asyncio.ensure_future(w.stop())
            await asyncio.sleep(0.1)
            release.set()
            await stopper
            return second, await first
        second, first = asyncio.run(scenario())
        self.assertEqual(second["status"], "SKIPPED_ALREADY_RUNNING")
        self.assertEqual(requests, ["005930"])
        self.assertEqual(w.status()["phase"], "stopped")
        self.assertFalse(w.status()["running"])

    def test_stop_flag_prevents_the_next_request_inside_a_cycle(self):
        w = D.DailyCollectionWorker(self.connect, None, None, ["AAA111", "BBB222"], enabled=True)
        seen = []

        def fetch(symbol, window):
            seen.append(symbol)
            w._stop.set()                                     # shutdown requested while the first request runs
            return []
        out = D.run_daily_cycle(self.connect, lambda d: self.day_payload(d), fetch, w.symbols, enabled=True,
                                lookback_days=5, clock=self.clock, should_stop=w._should_stop)
        self.assertEqual(seen, ["AAA111"])                       # BBB222 is never requested
        self.assertEqual(out["candles"]["stopped"], "cycle_budget")   # the response in hand was discarded, not stored

    def test_cycle_failure_is_isolated_and_next_cycle_works(self):
        attempts = []

        def fetchers(budget):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("no client")
            return (lambda d: self.day_payload(d)), (lambda s, w: [])
        w = D.DailyCollectionWorker(self.connect, None, None, ["005930"], enabled=True, fetchers=fetchers,
                                    max_http_requests=10, lookback_days=5, clock=self.clock, total_seconds=30.0)

        async def two():
            return await w.run_once(), await w.run_once()
        first, second = asyncio.run(two())
        self.assertEqual(first["status"], "FAILED")
        self.assertNotIn("FAILED", second["status"])
        self.assertIn("budget", second)
        self.assertEqual(w.status()["last_budget"]["max_http_requests"], 10)

    def test_start_without_symbols_or_switch_creates_no_task(self):
        async def go():
            for kw in ({"symbols": []}, {"symbols": ["005930"], "enabled": False}):
                w = D.DailyCollectionWorker(self.connect, None, None, kw["symbols"], enabled=kw.get("enabled", True))
                await w.start()
                self.assertIsNone(w._task)
                self.assertEqual(w.status()["phase"], "disabled")
        asyncio.run(go())

    # ---- synthetic runtime integration: real TossClient transport + real fetchers + real ledger
    def test_runtime_style_cycle_over_fake_http_stays_within_the_http_cap(self):
        client = fake_client()
        days = {date(2026, 12, 7) + timedelta(days=i) for i in range(4)}      # Mon..Thu open
        urls = []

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

        def urlopen(request, timeout=None):
            url = urlparse(request.full_url)
            urls.append(url.path)
            query = parse_qs(url.query)
            if url.path.startswith("/api/v1/market-calendar/"):
                day = date.fromisoformat(query["date"][0])
                if day in days:
                    return Resp({"result": {"today": self.day_payload(day)}})
                return Resp({"result": {"today": {"date": day.isoformat(), "integrated": None}}})
            if url.path == "/api/v1/candles":
                rows = [{"timestamp": f"{d.isoformat()}T00:00:00+09:00", "openPrice": "100", "highPrice": "110",
                         "lowPrice": "90", "closePrice": "105", "volume": "1000"} for d in sorted(days, reverse=True)]
                return Resp({"result": {"candles": rows}})
            raise http_error(404)
        cap = 12
        w = D.DailyCollectionWorker(
            self.connect, None, None, ["005930"], enabled=True, client=client, guard=lambda: True,
            fetchers=lambda budget: (T.TossCalendarFetcher(client, budget), T.TossDailyFetcher(client, budget)),
            max_http_requests=cap, lookback_days=5, clock=self.clock, total_seconds=60.0)
        with patch(OPEN, lambda request, timeout=None: urlopen(request, timeout)):
            out = asyncio.run(w.run_once())
        self.assertEqual(out["status"], "COMPLETED", out)
        self.assertEqual(len(self.rows("ml_raw_candles")), 4)
        self.assertLessEqual(len(urls), cap)
        self.assertEqual(out["budget"]["http_requests"], len(urls))
        self.assertEqual(sum(p == "/api/v1/candles" for p in urls), 1)       # one candle request per symbol
        for row in self.rows("ml_raw_candles"):
            self.assertEqual(row["interval"], "1d")
            self.assertGreater(row["available_at"], row["event_at"])

    def test_http_cap_smaller_than_needed_stops_cleanly_and_leaves_days_unknown(self):
        client = fake_client()
        urls = []

        def urlopen(request, timeout=None):
            urls.append(request.full_url)
            raise http_error(500)
        w = D.DailyCollectionWorker(
            self.connect, None, None, ["005930"], enabled=True, client=client,
            fetchers=lambda budget: (T.TossCalendarFetcher(client, budget), T.TossDailyFetcher(client, budget)),
            max_http_requests=4, lookback_days=5, clock=self.clock, total_seconds=60.0)
        with patch(OPEN, lambda request, timeout=None: urlopen(request, timeout)):
            out = asyncio.run(w.run_once())
        self.assertLessEqual(len(urls), 4)
        self.assertEqual(out["status"], "STOPPED_BUDGET")
        self.assertEqual(out["calendar"]["stopped"], "stop_requested")      # spent budget ends the calendar loop
        self.assertEqual(self.rows("market_sessions"), [])
        self.assertEqual(self.rows("ml_raw_candles"), [])


if __name__ == "__main__":
    unittest.main()
