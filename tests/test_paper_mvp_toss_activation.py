"""FOLIO-SCOUT-11: DB-free, network-free tests of the explicit (default OFF) Toss Scout opt-in, receipt-based provider-time checks,
fence/quota behaviour, honest scope and shutdown. Synthetic data only; every socket connect is turned into a failure."""
import socket
import unittest
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch
from urllib.request import Request

from auto_trader import paper_mvp_source as pms
from auto_trader import paper_mvp_toss as pt
from auto_trader.day01_scout_orderbook import fetch_orderbook_results
from auto_trader.day01_scout_source import OFFICIAL_TOSS_ORIGIN, guard_toss_orderbook_client
from auto_trader.paper_mvp import PaperMvp, SourceFeed
from tests.test_paper_mvp_toss import Clock, Mono, NOW, SYMBOLS
from tests.test_paper_mvp_toss_pages import BookClient, PricedClient
from tests.test_paper_mvp_vwap_approx import FakeBroker, FakeEngine

ENV = {pt.OPT_IN_ENV: "ENABLED", pt.CLOCK_UNCERTAINTY_ENV: "1000", pt.WINDOW_REQUESTS_ENV: "60", pt.RENEWALS_ENV: "30"}


class Net(PricedClient):
    """A fake Toss client that is compatible with both real fences (everything goes through `_json_request_once`)."""
    base_url = OFFICIAL_TOSS_ORIGIN
    last_price = "50000"

    def __init__(self, clock):
        super().__init__(clock)
        self.sent = []

    def _json_request_once(self, request):
        self.sent.append(request.full_url)
        if "/api/v1/orderbook?" in request.full_url:
            return {"result": {"timestamp": self.clock().isoformat(), "currency": "KRW",
                               "asks": [{"price": "50000", "volume": "100"}], "bids": [{"price": "49995", "volume": "100"}]}}
        out = PricedClient._authorized_json_request(self, request.full_url)
        if "/api/v1/prices?" in request.full_url:
            for item in out["result"]:
                item["lastPrice"] = self.last_price
        return out

    def _authorized_json_request(self, url, *, headers=None, method="GET", body=None):
        return self._json_request_once(Request(url, method=method))

    def _json_request(self, *a, **k):
        raise AssertionError("not used")

    def access_token(self):
        raise AssertionError("not used")


class Base(unittest.TestCase):
    def setUp(self):
        self.net = patch.object(socket.socket, "connect", side_effect=AssertionError("network used"))
        self.net.start()
        pms.clear_provider()
        pt._registered = False
        self.clock = Clock()
        self.made = []

    def tearDown(self):
        pms.clear_provider()
        pt._registered = False
        self.net.stop()

    def factory(self):
        client = Net(self.clock)
        self.made.append(client)
        return client

    def activate(self, **kw):
        return pt.register_from_environment(ENV, client_factory=self.factory, clock=self.clock, **kw)

    def paper(self, source, mode):
        m = object.__new__(PaperMvp)
        m.broker, m.engine, m._clock, m.last_pipeline = FakeBroker(), FakeEngine(), Clock(), None
        m.source = source
        m.settings = lambda: SimpleNamespace(budget=1_000_000)
        m._record_equity = lambda *a, **k: None
        m.vwap_mode = "exact"
        m.set_vwap_mode(mode)
        return m


class OptInTests(Base):
    def test_default_is_off_and_incomplete_declarations_register_nothing(self):
        for env in ({}, {pt.OPT_IN_ENV: "ENABLED"}, {**ENV, pt.CLOCK_UNCERTAINTY_ENV: "6000"}, {**ENV, pt.CLOCK_UNCERTAINTY_ENV: "0"},
                    {**ENV, pt.RENEWALS_ENV: "0"}, {**ENV, pt.WINDOW_REQUESTS_ENV: "x"}, {**ENV, pt.OPT_IN_ENV: "1"}):
            with self.subTest(env=env):
                self.assertFalse(pt.register_from_environment(env, client_factory=self.factory, clock=self.clock))
                self.assertIsNone(pms._provider)
        self.assertEqual(self.made, [])

    def test_registration_is_lazy_idempotent_and_needs_the_second_switch(self):
        self.assertTrue(self.activate())
        self.assertFalse(self.activate())
        self.assertEqual(self.made, [])                                         # registering builds no client
        with patch.dict("os.environ", {}, clear=False):
            self.assertIsNone(pms.resolve_source())                             # FOLIO_MVP_SCOUT_SOURCE not set: still OFF
        self.assertEqual(self.made, [])
        with patch.dict("os.environ", {pms.ENABLE_ENV: pms.ENABLED}):
            guard = pms.resolve_source()
            self.assertIs(pms.resolve_source(), guard)
        self.assertIsInstance(guard, pms.GuardedSource)
        self.assertEqual(len(self.made), 2)                                     # read client + SEPARATE order-book client
        self.assertEqual(self.made[0].sent + self.made[1].sent, [])             # resolving sends nothing
        pms.clear_provider()
        self.assertTrue(guard._inner._closed)

    def test_bad_declarations_in_activate_are_refused(self):
        with self.assertRaises(ValueError):
            pt.activate_toss_scout(clock_uncertainty=timedelta(seconds=6), max_requests_per_window=10, max_renewals_per_minute=1)
        with self.assertRaises(ValueError):
            pt.activate_toss_scout(clock_uncertainty=timedelta(seconds=1), max_requests_per_window=2, max_renewals_per_minute=1)
        self.assertIsNone(pms._provider)


class FenceTests(Base):
    def test_fences_allow_only_reads_pin_the_origin_and_stop_at_the_declared_cap(self):
        read, book, counters = pt.build_fenced_clients(self.factory, max_requests_per_window=6)
        base = OFFICIAL_TOSS_ORIGIN
        read._authorized_json_request(f"{base}/api/v1/prices?symbols=100001")
        for url in (f"{base}/api/v1/orders", f"{base}/api/v1/orderbook?symbol=100001", "https://evil.example/api/v1/prices?symbols=100001"):
            with self.subTest(url=url), self.assertRaises(PermissionError):
                read._authorized_json_request(url)
        for url in (f"{base}/api/v1/prices?symbols=100001", f"{base}/api/v1/candles?symbol=100001"):
            with self.subTest(url=url), self.assertRaises(PermissionError):
                book._authorized_json_request(url)
        sent = 0
        for _ in range(20):
            try:
                read._authorized_json_request(f"{base}/api/v1/prices?symbols=100001")
                sent += 1
            except PermissionError:
                break
        self.assertLessEqual(sent + 1, 6)                                       # never more than the declared per-window ceiling
        mono = Mono()
        window = pt.FenceWindow(counters, max_renewals_per_minute=1, monotonic=mono)
        self.assertTrue(window.renew())
        read._authorized_json_request(f"{base}/api/v1/prices?symbols=100001")   # a renewed window sends again
        self.assertFalse(window.renew())                                        # budget used: refused, nothing resets
        self.assertEqual(window.refused, 1)


class ReceiptTimingTests(Base):
    def test_book_time_after_request_start_is_fine_only_if_not_after_the_response_completed(self):
        class Slow(BookClient):
            ahead = timedelta(seconds=0.5)

            def _json_request_once(self, request):
                started = self.clock.now
                out = super()._json_request_once(request)
                out["result"]["timestamp"] = (started + self.ahead).isoformat()
                self.clock.now = started + timedelta(seconds=0.8)               # the response completes 0.8 s after the request began
                return out
        for ahead, status, reasons in ((0.5, "OK", ()), (0.8, "OK", ()), (0.9, "UNKNOWN", ("TIMESTAMP_IN_FUTURE",)),
                                       (1.1, "UNKNOWN", ("TIMESTAMP_IN_FUTURE",))):
            with self.subTest(ahead=ahead):
                clock = Clock()
                book = Slow(clock)
                book.ahead = timedelta(seconds=ahead)
                guard_toss_orderbook_client(book)
                results, stopped = fetch_orderbook_results(book, ("100001",), clock=clock)
                self.assertEqual((results[0].status, results[0].reasons, stopped), (status, reasons, None))
                self.assertEqual(results[0].received_at, NOW + timedelta(seconds=0.8))

    def test_price_time_is_judged_at_completion_with_monotonic_provenance(self):
        for ahead, want in ((0.5, pt.QUOTE_FRESH), (0.8, pt.QUOTE_FRESH), (0.9, "PROVIDER_TS_FUTURE")):
            with self.subTest(ahead=ahead):
                clock, mono = Clock(), Mono()

                def quotes(symbols):
                    started = clock.now
                    clock.now = started + timedelta(seconds=0.8)
                    mono.t += 0.8
                    return {s: pt.Quote(D(50000), started + timedelta(seconds=ahead), "KRW") for s in symbols}
                src = pt.TossScoutSource(pt.Fetchers(None, None, None, None, None, None, quotes=quotes), clock=clock,
                                         clock_uncertainty=timedelta(seconds=1), monotonic=mono)
                _, details = src._read_prices(("100001",))
                d = details["100001"]
                self.assertEqual(d["provenance"], want)
                self.assertEqual(d["request_started"], NOW)
                self.assertEqual(d["received_at"], NOW + timedelta(seconds=0.8))
                self.assertAlmostEqual(d["monotonic_elapsed_seconds"], 0.8)

    def test_wall_clock_going_backwards_during_a_request_is_not_trusted(self):
        clock, mono = Clock(), Mono()

        def quotes(symbols):
            clock.now -= timedelta(seconds=2)
            return {s: pt.Quote(D(50000), clock.now, "KRW") for s in symbols}
        src = pt.TossScoutSource(pt.Fetchers(None, None, None, None, None, None, quotes=quotes), clock=clock,
                                 clock_uncertainty=timedelta(seconds=1), monotonic=mono)
        _, details = src._read_prices(("100001",))
        self.assertEqual(details["100001"]["provenance"], "LOCAL_CLOCK_INVALID")


class EndToEndTests(Base):
    """Opt-in -> real fences on fake transports -> Scout candidate -> PAPER selection -> held-lot feed -> shutdown."""

    def source(self):
        self.assertTrue(self.activate())
        with patch.dict("os.environ", {pms.ENABLE_ENV: pms.ENABLED}):
            guard = pms.resolve_source()
        inner = guard._inner
        mark = inner._mono()
        inner._last.update(entry=mark, watch=mark, bars=mark)                    # reads must not start background refreshes here
        return guard, inner

    def test_candidate_then_held_lot_prices_follow_the_source_and_nothing_goes_outside_the_fences(self):
        guard, inner = self.source()
        inner.refresh_entry()
        read, book = self.made
        self.assertEqual(len(book.sent), 4)
        self.assertTrue(all("/api/v1/orderbook?symbol=" in u for u in book.sent))
        self.assertFalse(any("orderbook" in u or "/orders" in u for u in read.sent))
        self.assertTrue(self.paper(guard, "typical_approximation")._select(NOW))
        self.assertEqual(self.paper(guard, "exact")._select(NOW), [])            # exact VWAP: no turnover -> still holds
        feed = SourceFeed(guard, self.clock)                                    # what the engine uses for a held lot
        prices, candles = feed.read([SYMBOLS[0]], [SYMBOLS[0]], 3, NOW)
        self.assertEqual(prices[SYMBOLS[0]], D(50000))
        self.assertTrue(candles[SYMBOLS[0]])
        read.last_price = "47500"                                               # the price falls: the exit path must see it
        self.clock.now = NOW + timedelta(seconds=6)
        inner.refresh_watch()
        prices, _ = feed.read([SYMBOLS[0]], [SYMBOLS[0]], 3, self.clock.now)
        self.assertEqual(prices[SYMBOLS[0]], D(47500))
        scope = self.paper(guard, "exact")._scout_scope()
        self.assertEqual((scope["scope"], scope["ranking_type"], scope["market_wide"]), (pt.UNIVERSE_SCOPE, "MARKET_TRADING_AMOUNT", False))
        self.assertIn("NOT_SUPPORTED", scope["volume_ranking"])

    def test_provider_outage_keeps_new_entries_off_and_held_price_ages_out(self):
        guard, inner = self.source()
        inner.refresh_entry()
        m = self.paper(guard, "typical_approximation")
        self.assertTrue(m._select(NOW))
        self.clock.now = NOW + pt.PRICE_MAX_AGE + timedelta(seconds=1)           # nothing refreshed since: everything ages out
        self.assertEqual(m._select(self.clock.now), [])
        self.assertIsNone(guard.price(SYMBOLS[0], self.clock.now))
        self.assertEqual(guard.bars(SYMBOLS[0], self.clock.now + pt.BARS_MAX_AGE, 3), [])

    def test_stop_and_provider_removal_drop_caches_and_block_late_work(self):
        guard, inner = self.source()
        inner.refresh_entry()
        self.assertEqual(guard.price(SYMBOLS[0], NOW), D(50000))
        pms.clear_provider()                                                     # what disabling / replacing the provider does
        self.assertIsNone(guard.price(SYMBOLS[0], NOW))
        self.assertIsNone(guard.pipeline_input(NOW))
        self.assertEqual(self.paper(guard, "typical_approximation")._select(NOW), [])
        sent = sum(len(c.sent) for c in self.made)
        inner.refresh_watch()                                                    # a late job after close publishes nothing
        self.assertIsNone(guard.price(SYMBOLS[0], NOW))
        self.assertGreaterEqual(sum(len(c.sent) for c in self.made), sent)


if __name__ == "__main__":
    unittest.main()
