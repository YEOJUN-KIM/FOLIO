"""FOLIO-BASELINE-02: DB-free, network-free tests of the daily-context supply (completed 1d bars, KOSPI/KOSDAQ 1d, prior-session opening
volume). Every series is SYNTHETIC; nothing proves real provider behaviour (`real_data_verified` stays False)."""
import socket
import unittest
from datetime import datetime, timedelta
from decimal import Decimal as D
from unittest.mock import patch

from auto_trader import paper_mvp_daily as pd
from auto_trader import paper_mvp_signals as sig
from auto_trader import paper_mvp_source as pms
from auto_trader import paper_mvp_toss as pt
from auto_trader.day01_scout_source import OFFICIAL_TOSS_ORIGIN
from auto_trader.models import LiveStockCandle
from auto_trader.paper_mvp_synthetic import DAY
from tests.test_paper_mvp_toss import Clock, Fx, Mono, NOW, SYMBOLS
from tests.test_paper_mvp_toss_activation import Net

KST = sig.KST
TODAY = DAY.date()                                    # Thursday 2026-11-19


def weekdays_before(day, n):
    out, d = [], day
    while len(out) < n:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            out.append(d)
    return list(reversed(out))


def candles(days, start=D(100), step=D("0.5"), volume=D(1000)):
    return [LiveStockCandle(timestamp=datetime(d.year, d.month, d.day, tzinfo=KST), open_price=start + step * i, high_price=start + step * i,
                            low_price=start + step * i, close_price=start + step * i, volume=volume) for i, d in enumerate(days)]


DAYS = weekdays_before(TODAY, 140)


class BuilderTests(unittest.TestCase):
    def test_only_prior_dates_count_and_today_is_dropped(self):
        bars, why = pd.daily_bars(candles(DAYS + [TODAY]), DAY)
        self.assertIsNone(why)
        self.assertEqual(bars[-1].day, DAYS[-1])
        self.assertLess(bars[-1].day, TODAY)

    def test_fail_closed_cases(self):
        good = candles(DAYS)
        dup = good + [good[-1]]
        bad_close = [LiveStockCandle(timestamp=good[0].timestamp, open_price=D(1), high_price=D(1), low_price=D(1), close_price=D(0), volume=D(1))]
        weekend = candles([TODAY - timedelta(days=5)])               # Saturday
        jump = candles(DAYS[:10]) + candles(DAYS[10:12], start=D(200))
        gap = candles(DAYS[:5]) + candles(DAYS[80:85], start=D("102.5"))
        for name, data, reason in (("dup", dup, "DUPLICATE_DAY"), ("zero", bad_close, "BAD_CLOSE"), ("weekend", weekend, "WEEKEND_BAR"),
                                   ("jump", jump, "CLOSE_JUMP_SPLIT_OR_ADJUSTMENT_SUSPECT"), ("gap", gap, "CALENDAR_GAP"),
                                   ("stale", candles(DAYS[:20]), "STALE_SERIES"), ("none", [], "NO_COMPLETED_BARS")):
            with self.subTest(name):
                bars, why = pd.daily_bars(data, DAY)
                self.assertIsNone(bars)
                self.assertEqual(why, reason)

    def test_misaligned_dates_drop_the_symbol_not_the_market(self):
        full, _ = pd.daily_bars(candles(DAYS), DAY)
        short, _ = pd.daily_bars(candles(DAYS[:-3] + DAYS[-2:]), DAY)           # one missing day inside the window
        ctx, notes = pd.build_context({"A": (short, None), "B": (full, None)}, {"KOSPI": (full, None)}, {"A": "KOSPI", "B": "KOSPI"}, {})
        self.assertEqual(set(ctx.stocks), {"B"})
        self.assertEqual(notes["daily:A"], "DATES_NOT_ALIGNED_WITH_BENCHMARK")
        self.assertEqual(notes["sector"], "NO_SECTOR_SERIES_CONTRACT")

    def test_unknown_market_has_no_benchmark(self):
        full, _ = pd.daily_bars(candles(DAYS), DAY)
        ctx, notes = pd.build_context({"A": (full, None)}, {"KOSPI": (full, None)}, {"A": "KONEX"}, {})
        self.assertEqual(ctx.stocks, {})
        self.assertEqual(notes["daily:A"], "NO_BENCHMARK_FOR_MARKET")

    def test_volume_history_needs_complete_prior_openings_and_no_future(self):
        def rows(days, minutes=range(5), avail=None):
            return [dict(symbol="A", event_at=datetime(d.year, d.month, d.day, 9, m, tzinfo=KST), volume=D(10 + m),
                         available_at=avail or datetime(d.year, d.month, d.day, 16, tzinfo=KST)) for d in days for m in minutes]
        prior = weekdays_before(TODAY, 14)
        ok = pd.volume_history(rows(prior), "A", NOW)
        self.assertEqual(len(ok), 14)
        self.assertEqual(ok[0], D(10 + 11 + 12 + 13 + 14))
        self.assertIsNone(pd.volume_history(rows(prior[:13]), "A", NOW))                       # 13 sessions < 14
        self.assertIsNone(pd.volume_history(rows(prior, minutes=range(4)), "A", NOW))          # opening range incomplete = no session
        late = pd.volume_history(rows(prior, avail=NOW + timedelta(hours=1)), "A", NOW)        # not yet available at as_of
        self.assertIsNone(late)
        self.assertEqual(len(pd.volume_history(rows(prior + [TODAY]), "A", NOW)), 14)         # today's own bars never count


class Provider(unittest.TestCase):
    def setUp(self):
        self.net = patch.object(socket.socket, "connect", side_effect=AssertionError("network used"))
        self.net.start()
        self.clock = Clock()
        self.fx = Fx(self.clock)
        self.log = []
        self.fail = set()
        self.history = None

    def tearDown(self):
        self.net.stop()

    def fetchers(self, **over):
        def daily(symbol, count):
            self.log.append(("daily", symbol, count))
            if "daily" in self.fail:
                raise RuntimeError("x")
            return candles(DAYS + [TODAY])

        def index(market, count):
            self.log.append(("index", market, count))
            if "index" in self.fail:
                raise RuntimeError("x")
            return candles(DAYS + [TODAY], start=D(2000), step=D(2))
        base = self.fx.fetchers()
        kw = dict(daily=daily, index_daily=index, history_rows=self.history)
        kw.update(over)
        return pt.Fetchers(base.ranking, base.facts, base.candles, base.recent_bars, base.orderbooks, base.prices, **kw)

    def source(self, **over):
        src = pt.TossScoutSource(self.fetchers(**over), clock=self.clock, clock_uncertainty=timedelta(seconds=1), monotonic=Mono())
        self.addCleanup(src.close)
        return src

    def test_default_has_no_daily_context_and_makes_no_call(self):
        src = pt.TossScoutSource(self.fx.fetchers(), clock=self.clock, clock_uncertainty=timedelta(seconds=1), monotonic=Mono())
        self.addCleanup(src.close)
        src.refresh_entry()
        self.assertIsNone(src.daily_context(NOW))
        self.assertEqual(src.coverage_report()["daily"]["available"], False)

    def test_read_is_cache_only_then_refresh_publishes_a_bounded_context(self):
        src = self.source()
        self.assertIsNone(src.daily_context(NOW))                    # nothing evaluated yet: no worker, no call
        src.refresh_entry()
        src.refresh_daily()                                          # what the worker runs
        self.assertEqual(len([c for c in self.log if c[0] == "index"]), 1)           # one market (all KOSPI)
        self.assertEqual(len([c for c in self.log if c[0] == "daily"]), 4)           # K <= 4 symbols, one page each
        self.assertTrue(all(c[2] == 200 for c in self.log))
        ctx = src.daily_context(NOW)
        self.assertIsInstance(ctx, sig.DailyContext)
        self.assertEqual(set(ctx.stocks), set(SYMBOLS[:4]))
        self.assertTrue(all(b.day < TODAY for b in ctx.stocks[SYMBOLS[0]]))            # today's forming bar excluded
        report = src.coverage_report()["daily"]
        self.assertEqual((report["adjustment"], report["sector"], report["same_time_volume"]),
                         ("UNCONFIRMED", "UNSUPPORTED_NO_ENDPOINT", "NEEDS_STORED_HISTORY_READER"))

    def test_context_is_same_date_only_and_not_from_the_future(self):
        src = self.source()
        src.refresh_entry()
        src.refresh_daily()
        self.assertIsNotNone(src.daily_context(NOW + timedelta(minutes=5)))
        self.assertIsNone(src.daily_context(NOW - timedelta(minutes=5)))                       # fetched after `now`
        self.assertIsNone(src.daily_context(NOW + timedelta(days=1)))                          # next KST date: bars incomplete/stale
        self.assertIsNone(src.daily_context(NOW + timedelta(hours=11)))                        # older than DAILY_MAX_AGE
        self.assertIsNone(src.daily_context(datetime(2026, 11, 19, 9, 30)))                    # naive

    def test_failures_degrade_to_no_context_never_raise(self):
        for what in ("daily", "index"):
            with self.subTest(what):
                self.log.clear()
                self.fail = {what}
                src = self.source()
                src.refresh_entry()
                src.refresh_daily()
                ctx = src.daily_context(NOW)
                self.assertEqual(ctx.stocks, {})
                self.assertTrue(src.coverage_report()["daily"]["notes"])

    def test_stored_history_makes_relative_volume_evaluable_and_a_sample_is_not_the_market(self):
        prior = weekdays_before(TODAY, 14)
        self.history = lambda symbol, at: [dict(symbol=symbol, event_at=datetime(d.year, d.month, d.day, 9, m, tzinfo=KST), volume=D(100),
                                                available_at=datetime(d.year, d.month, d.day, 16, tzinfo=KST)) for d in prior for m in range(5)]
        src = self.source()
        src.refresh_entry()
        src.refresh_daily()
        ctx = src.daily_context(NOW)
        self.assertEqual(ctx.volume_history[SYMBOLS[0]], [D(500)] * 14)
        self.assertFalse(src.coverage_report()["universe"]["market_wide"])

    def test_guarded_source_passes_only_a_real_context_and_cache_only_skips_budget(self):
        src = self.source()
        src.refresh_entry()
        src.refresh_daily()
        guard = pms.GuardedSource(src)
        self.assertIsInstance(guard.daily_context(NOW), sig.DailyContext)
        self.assertEqual(guard.refused, 0)
        self.assertIsNone(guard.daily_context(datetime(2026, 11, 19, 9, 30)))
        self.assertIsNone(pms.GuardedSource(object()).daily_context(NOW))                      # inner without the hook


class FetcherWiring(unittest.TestCase):
    """`toss_fetchers` daily requests through a fake client: exact GETs, one page, malformed pages rejected."""
    def setUp(self):
        self.net = patch.object(socket.socket, "connect", side_effect=AssertionError("network used"))
        self.net.start()
        self.urls, self.reply = [], None

        outer = self

        class C(Net):
            def _authorized_json_request(self, url, **k):
                outer.urls.append(url)
                return outer.reply

        self.client = C(Clock())

    def tearDown(self):
        self.net.stop()

    def page(self, n):
        rows = [dict(timestamp=f"{d.isoformat()}T00:00:00+09:00", openPrice="1", highPrice="2", lowPrice="1", closePrice="2", volume="5")
                for d in reversed(DAYS[-n:])]
        return {"result": {"candles": rows, "nextBefore": None}}

    def test_exact_urls_and_ascending_order(self):
        f = pt.toss_fetchers(self.client, Clock())
        self.reply = self.page(3)
        out = f.daily("100001", 200)
        self.assertEqual([c.timestamp.date() for c in out], DAYS[-3:])
        f.index_daily("KOSDAQ", 200)
        self.assertEqual(self.urls, [f"{OFFICIAL_TOSS_ORIGIN}/api/v1/candles?symbol=100001&interval=1d&count=200",
                                     f"{OFFICIAL_TOSS_ORIGIN}/api/v1/market-indicators/KOSDAQ/candles?interval=1d&count=200"])

    def test_bad_requests_and_pages_are_refused(self):
        f = pt.toss_fetchers(self.client, Clock())
        self.reply = self.page(3)
        for call in (lambda: f.daily("../x", 200), lambda: f.daily("100001", 5000), lambda: f.index_daily("NASDAQ", 200),
                     lambda: f.index_daily("KOSPI", 1)):
            with self.assertRaises(ValueError):
                call()
        self.assertEqual(self.urls, [])
        for bad in ({"result": {"candles": "x"}}, {"result": {"candles": [{"timestamp": "2026-11-18"}]}}, None):
            self.reply = bad
            with self.assertRaises(pt.CandlePageError):
                f.daily("100001", 200)

    def test_fence_allows_exactly_the_two_index_paths(self):
        made = []

        def factory():
            made.append(Net(Clock()))
            return made[-1]
        read, _book, _counts = pt.build_fenced_clients(factory, max_requests_per_window=10)
        for ok in ("/api/v1/market-indicators/KOSPI/candles?interval=1d&count=200", "/api/v1/market-indicators/KOSDAQ/candles?interval=1d&count=200",
                   "/api/v1/candles?symbol=100001&interval=1d&count=200"):
            try:
                read._authorized_json_request(OFFICIAL_TOSS_ORIGIN + ok)
            except PermissionError:
                self.fail(f"fence refused {ok}")
            except Exception:
                pass                                              # the fake client has no such payload; only the FENCE decision matters
        for no in ("/api/v1/market-indicators/NASDAQ/candles?interval=1d", "/api/v1/market-indicators/prices?x=1", "/api/v1/orders"):
            with self.assertRaises(PermissionError):
                read._authorized_json_request(OFFICIAL_TOSS_ORIGIN + no)


class EndToEnd(Provider):
    def test_baseline_signals_use_the_supplied_context(self):
        prior = weekdays_before(TODAY, 14)
        self.history = lambda symbol, at: [dict(symbol=symbol, event_at=datetime(d.year, d.month, d.day, 9, m, tzinfo=KST), volume=D(1),
                                                available_at=datetime(d.year, d.month, d.day, 16, tzinfo=KST)) for d in prior for m in range(5)]
        src = self.source()
        src.refresh_entry()
        src.refresh_daily()
        ctx = src.daily_context(NOW)
        data = src._input
        report = sig.evaluate(SYMBOLS[:4], data, NOW, ctx)
        self.assertNotIn("NO_DAILY_CONTEXT", report.market.reasons)
        self.assertEqual(report.market.state, sig.LONG if report.market_state == "UP" else sig.NONE)   # evaluable, not UNAVAILABLE
        self.assertNotEqual(report.swing[SYMBOLS[0]].state, sig.UNAVAILABLE)
        self.assertEqual(report.sector.state, sig.UNAVAILABLE)                                          # still no sector contract
        comp = report.scalp[SYMBOLS[0]].facts["components"]["rel_volume"]
        self.assertNotIn("NO_SAME_TIME_VOLUME_HISTORY", comp["reasons"])


if __name__ == "__main__":
    unittest.main()
