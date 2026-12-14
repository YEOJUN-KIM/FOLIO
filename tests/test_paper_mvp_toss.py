"""FOLIO-SCOUT-03: DB-free, network-free tests of the Toss-shaped provider (synthetic fixtures / fake client only)."""
import socket
import threading
import time
import unittest
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch

from auto_trader import day01_scout as sc
from auto_trader import paper_mvp_source as pms
from auto_trader import paper_mvp_toss as pt
from auto_trader.day01_scout import FetchResult
from auto_trader.day01_scout_link import portfolio_limits_for
from auto_trader.day01_scout_orderbook import parse_orderbook
from auto_trader.day01_scout_pipeline import PROCEED, run_scout_pipeline
from auto_trader.ml.day01 import Config as Day01Config
from auto_trader.models import LiveStockCandle
from auto_trader.paper_mvp import NO_SEPARATE_LIMIT_ORDERS, NO_SEPARATE_LIMIT_POSITIONS
from auto_trader.paper_mvp_synthetic import DAY

NOW = DAY + timedelta(minutes=25, seconds=5)
SYMBOLS = ("100001", "100002", "100003", "100004", "100005")


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


class Mono:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def candle(i, with_turnover=False):
    p = D(50000)
    if with_turnover:
        return SimpleNamespace(timestamp=DAY + timedelta(minutes=i), open_price=p, high_price=p, low_price=p,
                               close_price=p, volume=D(100), turnover=p * 100)
    return LiveStockCandle(timestamp=DAY + timedelta(minutes=i), open_price=p, high_price=p, low_price=p, close_price=p,
                           volume=D(100))


class Fx:
    """Synthetic fetchers + call log. Nothing here is real market data."""
    def __init__(self, clock, *, turnover=False):
        self.clock, self.turnover, self.calls = clock, turnover, []
        self.fail = set()

    def _do(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise RuntimeError("synthetic failure")

    def ranking(self):
        self._do("ranking")
        at = self.clock()
        rows = [{"rank": n, "symbol": s, "tradingAmount": "20000000000", "tradingVolume": "400000",
                 "price": {"lastPrice": "50000", "changeRate": "1"}} for n, s in enumerate(SYMBOLS, 1)]
        return FetchResult((at.isoformat(), rows), at)

    def facts(self, symbols, rows, at):
        self._do("facts")
        return tuple(sc.InstrumentFacts(s, at, name="합성" + s, market="KOSPI", currency="KRW", security_type="STOCK",
                                        is_common_share=True, status="ACTIVE", krx_trading_suspended=False,
                                        liquidation_trading=False) for s in symbols), ()

    def candles(self, symbol, count):
        self._do("candles")
        last = int((self.clock() - DAY).total_seconds() // 60)
        return [candle(i, self.turnover) for i in range(max(0, last - count + 1), last + 1)]   # newest may be unfinished

    def orderbooks(self, symbols):
        self._do("orderbooks")
        at = self.clock()
        body = {"result": {"timestamp": at.isoformat(), "currency": "KRW", "asks": [{"price": "50000", "volume": "100"}],
                           "bids": [{"price": "49995", "volume": "100"}]}}
        return [parse_orderbook(s, body, received_at=at) for s in symbols], None

    def prices(self, symbols):
        self._do("prices")
        return {s: D(50000) for s in symbols if s in SYMBOLS}

    def fetchers(self):
        return pt.Fetchers(self.ranking, self.facts, self.candles, self.candles, self.orderbooks, self.prices)


def make(turnover=False, uncertainty=timedelta(seconds=1), mono=None, **kw):
    clock = Clock()
    fx = Fx(clock, turnover=turnover)
    src = pt.TossScoutSource(fx.fetchers(), clock=clock, clock_uncertainty=uncertainty, monotonic=mono or Mono(), **kw)
    return clock, fx, src


def day01_config():
    total = D(10_000_000)
    return Day01Config(execution="research_estimated_open", vwap_mode="exact", sizing="AFFORDABLE_UP_TO_CAP",
                       order_quantity=1000, initial_cash=total, fee_rate=D("0.00015"), sell_tax_rate=D("0.0018"),
                       slippage_rate=D("0.0005"), max_order_amount=total, max_symbol_amount=total, max_total_investment=total,
                       max_positions=NO_SEPARATE_LIMIT_POSITIONS, min_cash_ratio=D(0), daily_loss_limit=total,
                       daily_order_limit=NO_SEPARATE_LIMIT_ORDERS)


def run_pipeline(data):
    cfg = day01_config()
    portfolio = sc.Portfolio(data.as_of, cash=cfg.initial_cash, total_asset=cfg.initial_cash, positions=(), **portfolio_limits_for(cfg))
    return run_scout_pipeline(as_of=data.as_of, snapshot=data.snapshot, candle_rows=data.candle_rows,
                              orderbook_results=data.orderbooks, instruments=data.instruments, portfolio=portfolio,
                              day01_config=cfg, clock_uncertainty=data.clock_uncertainty)


class Guarded(unittest.TestCase):
    def setUp(self):
        self.net = patch.object(socket.socket, "connect", side_effect=AssertionError("network used"))
        self.net.start()
        self.sources = []

    def tearDown(self):
        for s in self.sources:
            s.close()
        self.net.stop()

    def make(self, **kw):
        clock, fx, src = make(**kw)
        self.sources.append(src)
        return clock, fx, src


class AssemblyTests(Guarded):
    def test_assembles_pipeline_input_from_adapters(self):
        clock, fx, src = self.make()
        src.refresh_entry()
        data = src._input
        self.assertEqual(data.as_of, NOW)
        self.assertEqual({r["symbol"] for r in data.candle_rows}, set(SYMBOLS[:4]))          # top 4 only (order-book cap)
        self.assertEqual(len(data.orderbooks), 4)
        self.assertEqual(data.clock_uncertainty, timedelta(seconds=1))
        self.assertTrue(all("turnover" not in r for r in data.candle_rows))                  # Toss candles carry none
        last_event = max(r["event_at"] for r in data.candle_rows)
        self.assertLessEqual(last_event + timedelta(minutes=1, seconds=1), NOW)              # unfinished/uncertain bar dropped
        self.assertLessEqual(len(fx.calls), 3 * 4 + 3)                                       # documented request ceiling
        self.assertEqual(src.name("100001"), "합성100001")

    def test_exact_vwap_unavailable_means_hold_not_a_silent_loosening(self):
        _, _, src = self.make()
        src.refresh_entry()
        result = run_pipeline(src._input)
        self.assertNotEqual(result.decision, PROCEED)
        self.assertEqual(result.passed, ())

    def test_with_turnover_the_same_assembly_can_proceed(self):
        _, _, src = self.make(turnover=True)
        src.refresh_entry()
        result = run_pipeline(src._input)
        self.assertEqual(result.decision, PROCEED, result.hold_reasons)
        self.assertTrue(result.passed)

    def test_undeclared_clock_uncertainty_holds(self):
        _, _, src = self.make(turnover=True, uncertainty=None)
        src.refresh_entry()
        result = run_pipeline(src._input)
        self.assertNotEqual(result.decision, PROCEED)
        self.assertIn("CLOCK_UNCERTAINTY_UNDECLARED", result.hold_reasons)

    def test_clock_uncertainty_drops_borderline_bar(self):
        got = [candle(23), candle(24)]
        rows = pt.candle_rows("100001", got, NOW, timedelta(seconds=5))     # bar 24 ends at 25:00, +5 s = 25:05 <= 25:05 ok
        self.assertEqual(len(rows), 2)
        rows = pt.candle_rows("100001", got, NOW, timedelta(seconds=6))
        self.assertEqual(len(rows), 1)
        naive = SimpleNamespace(timestamp=DAY.replace(tzinfo=None), open_price=D(1), high_price=D(1), low_price=D(1),
                                close_price=D(1), volume=D(1))
        self.assertEqual(pt.candle_rows("100001", [naive], NOW, None), [])

    def test_bad_max_symbols_rejected(self):
        for bad in (0, 5, True, "4"):
            with self.assertRaises(ValueError):
                pt.TossScoutSource(Fx(Clock()).fetchers(), clock=Clock(), max_symbols=bad)


class FreshnessAndFailureTests(Guarded):
    def test_reads_are_cache_only_and_fail_closed_when_old_or_future(self):
        clock, fx, src = self.make()
        src.refresh_entry()
        self.assertEqual(src.price("100001", NOW), D(50000))
        self.assertIsNone(src.price("100001", NOW + timedelta(seconds=21)))                  # older than PRICE_MAX_AGE
        self.assertIsNone(src.price("100001", NOW - timedelta(seconds=1)))                   # stamp in the future
        self.assertEqual(src.bars("100001", NOW, 3)[-1].timestamp, DAY + timedelta(minutes=24))   # minute 25 is still running
        self.assertEqual(src.bars("100001", NOW - timedelta(seconds=1), 3), [])                   # cache stamp in the future
        self.assertEqual(src.bars("100001", NOW + timedelta(seconds=91), 3), [])
        self.assertIsNone(src.pipeline_input(NOW - timedelta(seconds=1)))                    # as_of after caller's now
        self.assertIsNone(src.price("999999", NOW))                                          # unknown symbol

    def test_guarded_wrapper_accepts_and_ages_out_the_input(self):
        _, _, src = self.make(turnover=True)
        src.refresh_entry()
        guard = pms.GuardedSource(src)
        self.assertIsNotNone(guard.pipeline_input(NOW + timedelta(seconds=1)))
        self.assertIsNone(guard.pipeline_input(NOW + timedelta(seconds=120)))               # > STALE_AFTER

    def test_failed_refresh_never_publishes_and_never_raises(self):
        clock, fx, src = self.make()
        fx.fail.add("ranking")
        with self.assertRaises(RuntimeError):
            src.refresh_entry()
        self.assertIsNone(src._input)

    def test_failed_orderbooks_and_candles_degrade_to_hold(self):
        _, fx, src = self.make(turnover=True)
        fx.fail.update({"orderbooks", "candles"})
        src.refresh_entry()
        result = run_pipeline(src._input)
        self.assertNotEqual(result.decision, PROCEED)

    def test_slow_refresh_is_abandoned_not_published(self):
        mono = Mono()
        clock, fx, src = self.make(mono=mono)
        slow = fx.facts

        def facts(*a):
            mono.t += pt.ENTRY_DEADLINE + 1
            return slow(*a)
        src._f = pt.Fetchers(fx.ranking, facts, fx.candles, fx.candles, fx.orderbooks, fx.prices)
        with self.assertRaises(TimeoutError):
            src.refresh_entry()
        self.assertIsNone(src._input)


class NonBlockingTests(Guarded):
    def wait(self, cond, seconds=3.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def test_slow_network_never_blocks_the_caller_and_exits_are_independent(self):
        mono = Mono()
        clock, fx, src = self.make(mono=mono, turnover=True)
        release, started = threading.Event(), threading.Event()
        fast = fx.ranking

        def blocked_ranking():
            started.set()
            release.wait(5)
            return fast()
        src._f = pt.Fetchers(blocked_ranking, fx.facts, fx.candles, fx.candles, fx.orderbooks, fx.prices)
        t0 = time.monotonic()
        self.assertIsNone(src.pipeline_input(NOW))               # kicks the entry worker, returns at once
        src.price("100001", NOW)                                  # held-lot price path: its own worker, returns at once
        self.assertLess(time.monotonic() - t0, 1.0)              # the entry fetch is blocked for up to 5 s: we did not wait for it
        self.assertTrue(started.wait(2))
        self.assertTrue(self.wait(lambda: src._prices.get("100001")))      # watch worker finished while entry worker is stuck
        self.assertEqual(src.price("100001", NOW), D(50000))
        self.assertIsNone(src._input)
        release.set()
        self.assertTrue(self.wait(lambda: src._input is not None))

    def test_refresh_is_throttled_and_single_flight(self):
        mono = Mono()
        _, fx, src = self.make(mono=mono)
        for _ in range(20):
            src.pipeline_input(NOW)
        self.assertTrue(self.wait(lambda: not src._busy["entry"] and src._input is not None))
        for _ in range(20):
            src.pipeline_input(NOW)                                # same monotonic instant: still inside the interval
        self.assertEqual(fx.calls.count("ranking"), 1)
        mono.t += 61
        src.pipeline_input(NOW)
        self.assertTrue(self.wait(lambda: fx.calls.count("ranking") == 2))

    def test_unwatched_symbol_expires_and_failures_are_counted_not_raised(self):
        mono = Mono()
        _, fx, src = self.make(mono=mono)
        fx.fail.add("prices")
        src.price("100001", NOW)
        self.assertTrue(self.wait(lambda: src.refresh_failures == 0 and not src._busy["watch"] and fx.calls))
        self.assertIsNone(src.price("100001", NOW))
        mono.t += pt.WATCH_TTL + 1
        src.refresh_watch()
        self.assertEqual(src._watch, {})


class FakeClient:
    """Stands in for an authorised Toss client; records what the existing adapters would ask for. No sockets."""
    base_url = "https://toss.invalid"

    def __init__(self, clock):
        self.clock, self.urls, self.candle_calls, self.price_calls = clock, [], [], []

    def _domestic_trading_amount_rankings(self):
        rows = [{"rank": n, "symbol": s, "tradingAmount": "20000000000", "tradingVolume": "400000",
                 "price": {"lastPrice": "50000", "changeRate": "1"}} for n, s in enumerate(SYMBOLS, 1)]
        return self.clock().isoformat(), rows

    def _authorized_json_request(self, url):
        self.urls.append(url)
        if "/api/v1/candles?" in url:
            self.candle_calls.append(url)
            newest = int((self.clock() - DAY).total_seconds() // 60)
            rows = [{"timestamp": (DAY + timedelta(minutes=i)).isoformat(), "openPrice": "50000", "highPrice": "50000",
                     "lowPrice": "50000", "closePrice": "50000", "volume": "100"} for i in range(newest, max(newest - 200, -1), -1)]
            return {"result": {"candles": rows, "nextBefore": None}}
        if "/api/v1/prices?" in url:
            self.price_calls.append(url)
            symbols = url.split("symbols=")[1].split("%2C")
            stamp = (self.clock() - timedelta(seconds=3)).isoformat()
            return {"result": [{"symbol": s, "timestamp": stamp, "lastPrice": "50000", "currency": "KRW"} for s in symbols]}
        symbols = url.split("symbols=")[1].split("%2C")
        return {"result": [{"symbol": s, "name": "합성" + s, "market": "KOSPI", "currency": "KRW", "securityType": "STOCK",
                            "status": "ACTIVE"} for s in symbols]}

    def current_prices(self, symbols):                       # legacy path: no provider timestamp
        self.price_calls.append(tuple(symbols))
        return {s: D(50000) for s in symbols}


class TossWiringTests(Guarded):
    def test_existing_adapters_wiring_uses_only_read_calls_and_bypasses_candle_cache(self):
        clock = Clock()
        client = FakeClient(clock)
        src = pt.TossScoutSource(pt.toss_fetchers(client, clock), clock=clock, clock_uncertainty=timedelta(seconds=1),
                                 monotonic=Mono())      # no orderbook_client given
        self.sources.append(src)
        src.refresh_entry()                                     # unfenced client: order books degrade, nothing else breaks
        self.assertEqual(len(client.candle_calls), 4)                # one page per symbol (no cursor needed)
        self.assertTrue(all("interval=1m" in c and "count=200" in c and "before" not in c for c in client.candle_calls))
        self.assertEqual(len(client.urls), 1 + 4 + 1)
        self.assertIn("/api/v1/stocks?symbols=", client.urls[0])    # no /stocks/all directory request
        self.assertEqual(len(client.price_calls), 1)
        self.assertIn("/api/v1/prices?symbols=", client.price_calls[0])
        self.assertEqual(src._input.orderbooks, ())                  # no (fenced) order-book client -> spread UNKNOWN
        self.assertNotEqual(run_pipeline(src._input).decision, PROCEED)

    def test_order_books_use_their_own_fenced_client_never_the_read_client(self):
        clock = Clock()
        client, book_client = FakeClient(clock), object()
        seen = []

        def fake_fetch(c, symbols, *, clock):
            seen.append(c)
            return [], None
        with patch("auto_trader.day01_scout_orderbook.fetch_orderbook_results", fake_fetch):
            fetchers = pt.toss_fetchers(client, clock, orderbook_client=book_client)
            fetchers.orderbooks(("100001",))
        self.assertEqual(seen, [book_client])


class ReviewFixTests(Guarded):
    def test_partial_bar_is_never_cached_as_complete(self):
        _, _, src = self.make()
        src.refresh_entry()                                      # fetched at 25:05: the 25th-minute bar is still running
        stamp, cached = src._bars["100001"]
        self.assertEqual(stamp, NOW)
        self.assertEqual(cached[-1].timestamp, DAY + timedelta(minutes=24))
        self.assertNotIn(DAY + timedelta(minutes=25), {r["event_at"] for r in src._input.candle_rows})

    def test_slow_bars_cannot_delay_prices_and_late_bars_are_dropped(self):
        mono = Mono()
        clock, fx, src = self.make(mono=mono, entry_interval=1e9, watch_interval=1e9)
        src._watch["100001"] = (mono(), 5)
        src.refresh_watch()                                            # prices have their own worker and job
        self.assertEqual(src._prices["100001"], (NOW, D(50000)))

        def slow_bars(symbol, count):
            mono.t += pt.WATCH_DEADLINE + 1
            return [candle(1)]
        src._f = pt.Fetchers(fx.ranking, fx.facts, fx.candles, slow_bars, fx.orderbooks, fx.prices)
        src.refresh_bars()
        self.assertNotIn("100001", src._bars)
        self.assertEqual(src._prices["100001"], (NOW, D(50000)))

    def test_bar_that_closed_while_the_request_was_in_flight_is_not_complete(self):
        clock, fx, src = self.make()
        late = fx.candles

        def candles(symbol, count):
            got = late(symbol, count)
            clock.now = DAY + timedelta(minutes=26, seconds=2)          # the response arrives after minute 25 has closed
            return got + [candle(25)]                                   # ... but it was built before
        src._f = pt.Fetchers(fx.ranking, fx.facts, candles, candles, fx.orderbooks, fx.prices)
        src.refresh_entry()
        first = {r["event_at"] for r in src._input.candle_rows if r["symbol"] == "100001"}   # only its request straddled the close
        self.assertNotIn(DAY + timedelta(minutes=25), first)
        self.assertEqual(src._bars["100001"][1][-1].timestamp, DAY + timedelta(minutes=24))

    def test_empty_answer_does_not_replace_usable_bars(self):
        _, _, src = self.make()
        src._put_bars({"100001": (NOW, [candle(1)])})
        src._put_bars({"100001": (NOW + timedelta(seconds=1), [])})
        self.assertEqual(len(src._bars["100001"][1]), 1)

    def test_close_between_check_and_submit_does_not_wedge_or_raise(self):
        _, _, src = self.make()
        src.close()
        self.assertIsNone(src.pipeline_input(NOW))
        self.assertEqual(src.price("100001", NOW), None)

    def test_raising_cache_only_property_cannot_escape_the_guard(self):
        class Weird:
            @property
            def cache_only(self):
                raise RuntimeError("boom")

            def price(self, symbol, now):
                return D(1)
        self.assertEqual(pms.GuardedSource(Weird()).price("100001", NOW), D(1))

    def test_provider_replaced_while_building_is_not_published(self):
        import os
        with patch.dict(os.environ, {pms.ENABLE_ENV: "ENABLED"}):
            def first():
                pms.register_provider(lambda: None)                    # replaced mid-build
                return make()[2]
            pms.register_provider(first)
            try:
                self.assertIsNone(pms.resolve_source())
                self.assertIsNone(pms._resolved)
            finally:
                pms.clear_provider()

    def test_older_result_cannot_replace_newer_quote(self):
        _, _, src = self.make()
        src._put_prices({"100001": (NOW, D(50000))})
        src._put_prices({"100001": (NOW - timedelta(seconds=30), D(1))})
        self.assertEqual(src._prices["100001"], (NOW, D(50000)))

    def test_cached_input_older_than_input_max_age_is_not_served(self):
        _, _, src = self.make(turnover=True)
        src.refresh_entry()
        self.assertIsNotNone(src.pipeline_input(NOW + pt.INPUT_MAX_AGE))
        self.assertIsNone(src.pipeline_input(NOW + pt.INPUT_MAX_AGE + timedelta(seconds=1)))

    def test_watch_set_evicts_oldest_instead_of_refusing_a_held_lot(self):
        mono = Mono()
        _, _, src = self.make(mono=mono, entry_interval=1e9, watch_interval=1e9)
        for n in range(pt.MAX_WATCH):
            mono.t += 1
            src._touch(f"{200000 + n}", 0)
        mono.t += 1
        src._touch("100001", 5)
        self.assertEqual(len(src._watch), pt.MAX_WATCH)
        self.assertIn("100001", src._watch)
        self.assertNotIn("200000", src._watch)

    def test_cache_only_reads_are_not_starved_by_the_per_minute_budget(self):
        _, _, src = self.make()
        src.refresh_entry()
        guard = pms.GuardedSource(src)
        for _ in range(pms.DEFAULT_PRICE_CALLS_PER_MIN * 3):          # a long poll burst for held lots
            self.assertEqual(guard.price("100001", NOW), D(50000))
        self.assertEqual(guard.refused, 0)
        self.assertIsNone(guard.price("100001", NOW.replace(tzinfo=None)))   # the time check still applies

    def test_budgeted_non_cache_provider_is_still_limited(self):
        from auto_trader.paper_mvp_synthetic import SyntheticSource, VirtualClock
        guard = pms.GuardedSource(SyntheticSource(VirtualClock(NOW)), price_calls_per_min=2)
        guard.price("100001", NOW), guard.price("100001", NOW)
        self.assertIsNone(guard.price("100001", NOW))

    def test_resolve_source_builds_one_provider_under_concurrency(self):
        import os
        built = []

        def factory():
            built.append(1)
            time.sleep(0.05)
            return make()[2]
        with patch.dict(os.environ, {pms.ENABLE_ENV: "ENABLED"}):
            pms.register_provider(factory)
            try:
                results = []
                threads = [threading.Thread(target=lambda: results.append(pms.resolve_source())) for _ in range(6)]
                [t.start() for t in threads]
                [t.join() for t in threads]
                self.assertEqual(len(built), 1)
                self.assertEqual(len({id(r) for r in results}), 1)
                results[0]._inner.close()
            finally:
                pms.clear_provider()


if __name__ == "__main__":
    unittest.main()


class Scout07Tests(unittest.TestCase):
    """FOLIO-SCOUT-07: coverage, provenance, fence window, close. Synthetic, no network."""

    def test_session_coverage_reports_gaps_and_late_start(self):
        clock = Clock()
        full = [candle(i) for i in range(0, 25)]
        cov = pt.session_coverage(full, clock(), timedelta(0))
        self.assertTrue(cov["complete"])
        self.assertEqual((cov["expected"], cov["present"]), (25, 25))
        short = [candle(i) for i in range(10, 25)]                       # first page lost: starts late
        cov = pt.session_coverage(short, clock(), timedelta(0))
        self.assertFalse(cov["complete"])
        self.assertEqual((cov["missing"], cov["contiguous_from_open"]), (10, 0))
        gap = [candle(i) for i in range(25) if i != 7]
        self.assertEqual(pt.session_coverage(gap, clock(), timedelta(0))["contiguous_from_open"], 7)

    def test_universe_is_ranking_sample_not_market_wide(self):
        clock, fx, src = make()
        src.refresh_entry()
        rep = src.coverage_report()
        self.assertFalse(rep["universe"]["market_wide"])
        self.assertEqual(rep["universe"]["scope"], pt.UNIVERSE_SCOPE)
        self.assertEqual(rep["universe"]["ranking_rows"], len(SYMBOLS))
        self.assertLess(len(rep["universe"]["evaluated"]), len(SYMBOLS))
        self.assertTrue(all(c["present"] > 0 for c in rep["coverage"].values()))

    def test_price_stamp_is_request_start_with_receipt_only_provenance(self):
        clock = Clock()
        fx = Fx(clock)
        ticks = [NOW, NOW + timedelta(seconds=9)]

        def slow_prices(symbols):
            clock.now = ticks[1]                                          # the response arrives 9 s after the request began
            return {s: D(50000) for s in symbols}
        f = fx.fetchers().__class__(fx.ranking, fx.facts, fx.candles, fx.candles, fx.orderbooks, slow_prices)
        src = pt.TossScoutSource(f, clock=clock, clock_uncertainty=timedelta(seconds=1), monotonic=Mono())
        src._watch[SYMBOLS[0]] = (src._mono(), 0)                          # no read here: reads would start a background refresh
        src.refresh_watch()
        stamp, why = src.quote_info(SYMBOLS[0])
        self.assertEqual((stamp, why), (NOW, pt.PRICE_PROVENANCE))
        self.assertEqual(src._prices[SYMBOLS[0]][0], NOW)
        self.assertEqual(src.price(SYMBOLS[0], NOW + timedelta(seconds=20)), D(50000))
        src.close()                                                       # no further background refresh while probing age
        src._prices[SYMBOLS[0]] = (NOW, D(50000))
        self.assertIsNone(src.price(SYMBOLS[0], NOW + timedelta(seconds=21)))      # latency counted against the age

    def test_close_clears_caches_and_blocks_late_publish(self):
        clock, fx, src = make()
        src.refresh_entry()
        self.assertIsNotNone(src.pipeline_input(NOW))
        gate = threading.Event()
        original = fx.prices

        def blocked(symbols):
            gate.wait(2)
            return original(symbols)
        src._f = pt.Fetchers(fx.ranking, fx.facts, fx.candles, fx.candles, fx.orderbooks, blocked)
        src._watch[SYMBOLS[0]] = (src._mono(), 0)
        worker = threading.Thread(target=src.refresh_watch)
        worker.start()
        src.close()
        gate.set()
        worker.join(3)
        self.assertIsNone(src.pipeline_input(NOW))
        self.assertIsNone(src.price(SYMBOLS[0], NOW))                      # nothing published after close
        self.assertEqual(src.coverage_report()["coverage"], {})

    def test_fence_window_renews_within_budget_then_refuses(self):
        counts = {"total": 6, "paths": {"/x": 6}}
        mono = Mono()
        w = pt.FenceWindow([counts], max_renewals_per_minute=2, monotonic=mono)
        self.assertTrue(w.renew())
        self.assertEqual(counts, {"total": 0, "paths": {}})
        counts["total"] = 3
        self.assertTrue(w.renew())
        counts["total"] = 3
        self.assertFalse(w.renew())                                       # budget used up: counters are NOT reset
        self.assertEqual(counts["total"], 3)
        mono.t += 61
        self.assertTrue(w.renew())
        self.assertFalse(pt.FenceWindow([{"total": 1}], max_renewals_per_minute=1).renew())   # wrong shape refused
        with self.assertRaises(ValueError):
            pt.FenceWindow([counts], max_renewals_per_minute=0)

    def test_refused_window_skips_refresh_and_does_not_stick_busy(self):
        clock, fx, src = make(mono=Mono())
        src._window = pt.FenceWindow([{"total": 0, "paths": {}}], max_renewals_per_minute=1, monotonic=Mono())
        src._window._at.append(src._mono())                               # budget already used
        self.assertIsNone(src.pipeline_input(NOW))
        self.assertFalse(src._busy["entry"])
        self.assertEqual(fx.calls, [])

    def test_factory_refuses_unfenced_clients_and_builds_nothing(self):
        unfenced = SimpleNamespace()
        with self.assertRaises(ValueError):
            pt.toss_provider_factory(unfenced, SimpleNamespace(), Clock(), clock_uncertainty=timedelta(seconds=1))
        fenced_read = SimpleNamespace(_day01_fence_installed={"counts": {}})
        with self.assertRaises(ValueError):                                # same instance / unfenced order-book client
            pt.toss_provider_factory(fenced_read, fenced_read, Clock(), clock_uncertainty=None)
        with self.assertRaises(ValueError):
            pt.toss_provider_factory(fenced_read, SimpleNamespace(), Clock(), clock_uncertainty=None)

    def test_replacing_or_clearing_provider_closes_it(self):
        closed = []

        class P:
            def close(self): closed.append(1)
        with patch.dict("os.environ", {pms.ENABLE_ENV: pms.ENABLED}):
            pms.register_provider(lambda: P())
            self.assertIsNotNone(pms.resolve_source())
            pms.clear_provider()
        self.assertEqual(closed, [1])
