"""FOLIO-SCOUT-09: DB-free, network-free tests of candle cursor paging, provider-vs-receipt price timing, incomplete-bar exclusion and a
synthetic Scout -> PAPER candidate evaluation through a REAL fenced, separate order-book client. All data is synthetic; the shapes
mirror one measurement (2026-12-11) and no real API is called."""
import socket
import unittest
from datetime import timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch
from urllib.request import Request

from auto_trader import paper_mvp_source as pms
from auto_trader import paper_mvp_toss as pt
from auto_trader.day01_scout_orderbook import ORDERBOOK_PATH
from auto_trader.day01_scout_source import OFFICIAL_TOSS_ORIGIN, guard_toss_orderbook_client
from auto_trader.paper_mvp import PaperMvp
from auto_trader.paper_mvp_synthetic import DAY
from tests.test_paper_mvp_toss import Clock, FakeClient, Mono, NOW, SYMBOLS
from tests.test_paper_mvp_vwap_approx import FakeBroker, FakeEngine


def row(at, price="50000"):
    return {"timestamp": at.isoformat(), "openPrice": price, "highPrice": price, "lowPrice": price, "closePrice": price,
            "volume": "100"}


def page(newest, count, *, cursor="auto"):
    """`count` minute rows from `newest` (an offset in minutes from DAY) going back, newest first; nextBefore = the minute before."""
    rows = [row(DAY + timedelta(minutes=newest - i)) for i in range(count)]
    before = (DAY + timedelta(minutes=newest - count)).isoformat() if cursor == "auto" else cursor
    return {"candles": rows, "nextBefore": before}


class Pages:
    """Serves `pages` in order and records the cursors asked for."""
    def __init__(self, *pages):
        self.pages, self.asked = list(pages), []

    def __call__(self, cursor):
        self.asked.append(cursor)
        return self.pages[len(self.asked) - 1]


class PagingTests(unittest.TestCase):
    def test_two_measured_pages_make_400_unique_contiguous_bars_with_the_cursor_passed_verbatim(self):
        first, second = page(599, 200), page(399, 200, cursor=None)
        pages = Pages(first, second)
        got = pt.collect_candles(pages, 400)
        self.assertEqual(len(got), 400)
        self.assertEqual(len({c.timestamp for c in got}), 400)
        self.assertTrue(all(b.timestamp - a.timestamp == timedelta(minutes=1) for a, b in zip(got, got[1:])))
        self.assertEqual(pages.asked, [None, first["nextBefore"]])           # `before` = nextBefore, exactly as received

    def test_small_count_asks_one_page_and_keeps_the_newest(self):
        pages = Pages(page(100, 200))
        got = pt.collect_candles(pages, 5)
        self.assertEqual(len(pages.asked), 1)
        self.assertEqual([c.timestamp for c in got][-1], DAY + timedelta(minutes=100))
        self.assertEqual(len(got), 5)

    def test_page_cap_is_never_exceeded_even_if_a_cursor_keeps_coming(self):
        pages = Pages(page(1000, 150), page(850, 150), page(700, 150))        # short pages + endless cursors
        got = pt.collect_candles(pages, 400)
        self.assertEqual(len(pages.asked), pt.MAX_CANDLE_PAGES)
        self.assertEqual(len(got), 300)                                       # proven-contiguous bars only

    def test_end_of_data_without_cursor_returns_what_exists(self):
        self.assertEqual(len(pt.collect_candles(Pages(page(30, 31, cursor=None)), 400)), 31)

    def test_contract_violations_fail_closed(self):
        overlap = Pages(page(599, 200), page(400, 200))                       # next page starts AT the previous oldest bar
        gap = Pages(page(599, 200), page(390, 200))                           # a missing stretch at the seam
        loop = Pages(page(599, 200, cursor=(DAY + timedelta(minutes=500)).isoformat()), page(399, 200))   # cursor does not move back
        empty = Pages(page(599, 200), {"candles": [], "nextBefore": "2026-11-19T09:00:00+09:00"})
        junk_cursor = Pages(page(599, 200, cursor="not-a-time"))
        for name, pages in dict(overlap=overlap, gap=gap, loop=loop, empty_with_cursor=empty, junk_cursor=junk_cursor).items():
            with self.subTest(name), self.assertRaises(pt.CandlePageError):
                pt.collect_candles(pages, 400)

    def test_bad_rows_fail_closed(self):
        good = row(DAY)
        cases = dict(
            naive={**good, "timestamp": "2026-11-19T09:00:00"},
            seconds={**good, "timestamp": "2026-11-19T09:00:30+09:00"},
            nan={**good, "openPrice": "NaN"}, zero={**good, "closePrice": "0"}, boolean={**good, "volume": True},
            negative_volume={**good, "volume": "-1"}, inverted={**good, "highPrice": "49999"}, not_a_dict="x")
        for name, bad in cases.items():
            with self.subTest(name), self.assertRaises(pt.CandlePageError):
                pt.parse_candle_page({"candles": [bad], "nextBefore": None})
        with self.assertRaises(pt.CandlePageError):                           # duplicate / not strictly newest-first
            pt.parse_candle_page({"candles": [good, good], "nextBefore": None})
        with self.assertRaises(pt.CandlePageError):                           # oversized page (> measured 200)
            pt.parse_candle_page(page(300, 201))
        with self.assertRaises(pt.CandlePageError):
            pt.parse_candle_page({"candles": "x"})
        with self.assertRaises(ValueError):
            pt.collect_candles(Pages(), 0)

    def test_timestamps_with_other_offsets_are_compared_as_instants(self):
        utc = {"candles": [row((DAY + timedelta(minutes=1)).astimezone(timezone.utc)), row(DAY)], "nextBefore": None}
        got, _ = pt.parse_candle_page(utc)
        self.assertEqual(len(got), 2)


class CompletedBarTests(unittest.TestCase):
    def candles(self, *minutes):
        return [SimpleNamespace(timestamp=DAY + timedelta(minutes=m)) for m in minutes]

    def test_forming_bar_is_excluded_under_both_label_readings(self):
        cutoff = DAY + timedelta(minutes=25, seconds=5)
        got = pt.completed(self.candles(23, 24, 25, 26), cutoff, timedelta(seconds=1))
        self.assertEqual([c.timestamp for c in got], [DAY + timedelta(minutes=m) for m in (23, 24)])   # 25 (forming) and 26 (future) out

    def test_bars_before_the_open_or_from_another_day_are_excluded(self):
        cutoff = DAY + timedelta(minutes=25)
        early = SimpleNamespace(timestamp=DAY - timedelta(minutes=1))
        yesterday = SimpleNamespace(timestamp=DAY - timedelta(days=1) + timedelta(minutes=5))
        got = pt.completed([early, yesterday, *self.candles(0, 1)], cutoff, None)
        self.assertEqual([c.timestamp for c in got], [DAY, DAY + timedelta(minutes=1)])


class PriceTimingTests(unittest.TestCase):
    def test_provider_timestamp_is_judged_against_receipt_not_request_start(self):
        received = NOW
        cases = {"fresh": (timedelta(seconds=3), pt.QUOTE_FRESH), "stale": (timedelta(seconds=574), "PROVIDER_TS_STALE"),
                 "future": (timedelta(seconds=-30), "PROVIDER_TS_FUTURE")}
        for name, (age, want) in cases.items():
            with self.subTest(name):
                status, seconds = pt.judge_quote(pt.Quote(D(1), received - age, "KRW"), received, timedelta(seconds=1))
                self.assertEqual((status, seconds), (want, age.total_seconds()))
        self.assertEqual(pt.judge_quote(pt.Quote(D(1), None, "KRW"), received, None), ("PROVIDER_TS_INVALID", None))

    def test_price_rows_are_validated(self):
        ok = {"symbol": "100001", "timestamp": NOW.isoformat(), "lastPrice": "50000", "currency": "KRW"}
        got = pt.parse_price_quotes([ok, {**ok, "symbol": "100002", "currency": "USD"}, {**ok, "symbol": "100003", "lastPrice": "0"},
                                     {**ok, "symbol": "100004"}, {**ok, "symbol": "100004"}, {**ok, "symbol": "999999"},
                                     {**ok, "symbol": "100005", "timestamp": "2026-11-19T09:00:00"}],
                                    ("100001", "100002", "100003", "100004", "100005"))
        self.assertEqual(set(got), {"100001", "100005"})                       # USD, zero, duplicate and unrequested dropped
        self.assertIsNone(got["100005"].provider_ts)                           # a naive provider time is never trusted
        with self.assertRaises(ValueError):
            pt.parse_price_quotes({"x": 1}, ("100001",))


class PricedClient(FakeClient):
    """FakeClient whose /prices rows carry a provider timestamp `lag` seconds before the local clock."""
    lag = 3

    def _authorized_json_request(self, url):
        out = super()._authorized_json_request(url)
        if "/api/v1/prices?" in url:
            stamp = (self.clock() - timedelta(seconds=self.lag)).isoformat()
            for item in out["result"]:
                item["timestamp"] = stamp
        elif "/api/v1/stocks?" in url:
            for item in out["result"]:
                item.update(isCommonShare=True, koreanMarketDetail={"krxTradingSuspended": False, "liquidationTrading": False})
        return out


class BookClient:
    """Stands in for a SEPARATE order-book client; the REAL fence (`guard_toss_orderbook_client`) is installed on it and the fake
    transport answers synthetic order books. No socket is ever opened."""
    base_url = OFFICIAL_TOSS_ORIGIN

    def __init__(self, clock):
        self.clock, self.urls = clock, []

    def _json_request_once(self, request):
        self.urls.append(request.full_url)
        at = self.clock().isoformat()
        return {"result": {"timestamp": at, "currency": "KRW", "asks": [{"price": "50000", "volume": "100"}],
                           "bids": [{"price": "49995", "volume": "100"}]}}

    def _json_request(self, *a, **k):                    # the fence records every transport entry point it wrapped
        raise AssertionError("not used")

    def access_token(self):
        raise AssertionError("not used")

    def _authorized_json_request(self, url, *, headers=None, method="GET", body=None):
        return self._json_request_once(Request(url, method=method))


class Wired(unittest.TestCase):
    def setUp(self):
        self.net = patch.object(socket.socket, "connect", side_effect=AssertionError("network used"))
        self.net.start()
        self.sources = []

    def tearDown(self):
        for s in self.sources:
            s.close()
        self.net.stop()

    def build(self, lag=3):
        clock = Clock()
        read = PricedClient(clock)
        read.lag = lag
        book = BookClient(clock)
        guard_toss_orderbook_client(book)
        src = pt.TossScoutSource(pt.toss_fetchers(read, clock, orderbook_client=book), clock=clock,
                                 clock_uncertainty=timedelta(seconds=1), monotonic=Mono())
        self.sources.append(src)
        mono = src._mono()
        src._last.update(entry=mono, watch=mono, bars=mono)                    # reads must not start background refreshes here
        return read, book, src

    def paper(self, src, mode):
        m = object.__new__(PaperMvp)
        m.broker, m.engine, m._clock, m.last_pipeline = FakeBroker(), FakeEngine(), Clock(), None
        m.source = pms.GuardedSource(src)
        m.settings = lambda: SimpleNamespace(budget=1_000_000)
        m._record_equity = lambda *a, **k: None
        m.vwap_mode = "exact"
        m.set_vwap_mode(mode)
        return m


class EndToEndTests(Wired):
    def test_scout_to_paper_candidate_with_explicit_approximation_through_the_fenced_book_client(self):
        read, book, src = self.build()
        src.refresh_entry()
        self.assertEqual(len(book.urls), 4)                                     # one order book per evaluated symbol, none for others
        self.assertTrue(all(ORDERBOOK_PATH in u for u in book.urls))
        self.assertFalse(any("orderbook" in u for u in read.urls))              # the read client never asks for order books
        chosen = self.paper(src, "typical_approximation")._select(NOW)
        self.assertTrue(chosen)
        m = self.paper(src, "exact")
        self.assertEqual(m._select(NOW), [])                                   # no turnover: exact VWAP keeps holding
        self.assertEqual(m.last_pipeline.passed, ())
        self.assertEqual(src.quote_info(SYMBOLS[0])[1], pt.QUOTE_FRESH)
        detail = src.quote_detail(SYMBOLS[0])
        self.assertEqual(detail["provider_age_seconds"], 3.0)
        self.assertEqual(detail["request_started"], NOW)
        self.assertEqual(detail["provider_ts_meaning"], "UNCONFIRMED")

    def test_stale_provider_quote_blocks_new_entries_but_not_the_held_lot_price(self):
        _, _, src = self.build(lag=574)                                         # measured: provider timestamp ~574 s old
        src.refresh_entry()
        m = self.paper(src, "typical_approximation")
        self.assertEqual(m._select(NOW), [])                                   # fail closed for NEW entries
        self.assertEqual(m.last_pipeline.passed, ())
        report = src.coverage_report()
        self.assertEqual(set(report["universe"]["entry_excluded"].values()), {"PROVIDER_TS_STALE"})
        self.assertEqual(report["candle_label_semantics"], "UNCONFIRMED_START_OR_END")
        self.assertEqual(src.price(SYMBOLS[0], NOW), D(50000))                 # exits / valuation keep a receipt-fresh price
        self.assertEqual(src.quote_info(SYMBOLS[0])[1], "PROVIDER_TS_STALE")   # ...and the label says what it is

    def test_unfenced_book_client_means_no_books_and_a_hold(self):
        clock = Clock()
        src = pt.TossScoutSource(pt.toss_fetchers(PricedClient(clock), clock, orderbook_client=BookClient(clock)), clock=clock,
                                 clock_uncertainty=timedelta(seconds=1), monotonic=Mono())
        self.sources.append(src)
        src.refresh_entry()
        self.assertEqual(src._input.orderbooks, ())
        mono = src._mono()
        src._last.update(entry=mono, watch=mono, bars=mono)
        self.assertEqual(self.paper(src, "typical_approximation")._select(NOW), [])

    def test_paging_violation_for_one_symbol_excludes_only_that_symbol(self):
        read, _, src = self.build()
        original = read._authorized_json_request

        def broken(url):
            if "symbol=100002" in url and "/api/v1/candles?" in url:
                return {"result": {"candles": [row(DAY), row(DAY)], "nextBefore": None}}      # duplicate bar
            return original(url)
        read._authorized_json_request = broken
        src.refresh_entry()
        self.assertNotIn("100002", {r["symbol"] for r in src._input.candle_rows})
        self.assertIn("100001", {r["symbol"] for r in src._input.candle_rows})


if __name__ == "__main__":
    unittest.main()
