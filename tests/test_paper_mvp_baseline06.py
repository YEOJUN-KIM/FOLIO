"""FOLIO-BASELINE-06 tests (residual defects of BASELINE-05): DB-free, no network, no server. One decision snapshot for the daily/benchmark
context, a precise mixed-market summary, a trailing high-water mark that survives a restart (existing lot context, atomic), tagged forced
exits judged only on a verified-fresh price, early-close handling of the same-day scalp window, and a SYNTHETIC end-to-end check of the swing
`exit_daily` path. Every series is synthetic: nothing here proves real provider behaviour (the swing exit-data path is still UNMEASURED)."""
import asyncio
import dataclasses
import json
import socket
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from auto_trader import paper_mvp as pm
from auto_trader import paper_mvp_exits as ex
from auto_trader import paper_mvp_signals as s
from auto_trader import paper_mvp_source as pms
from auto_trader import paper_mvp_toss as pt
from auto_trader import paper, risk
from auto_trader.models import LiveStockCandle, OrderRequest
from auto_trader.risk import AutoLimits
from auto_trader.strategy import MovingAverageEngine
from auto_trader.paper_mvp import PaperMvp
from tests.test_paper_mvp import MvpBase
from tests.test_paper_mvp_baseline05 import THURSDAY_10, bar, make_trader
from tests.test_paper_mvp_daily import DAYS, TODAY, candles as daily_candles
from tests.test_paper_mvp_toss import Clock, Fx, Mono, NOW, SYMBOLS

KST = s.KST


def status_for(day, opens="09:00", closes="15:30", **over):
    d = day.date() if isinstance(day, datetime) else day
    at = lambda hhmm: datetime.combine(d, time.fromisoformat(hhmm), tzinfo=KST).isoformat()
    return {"state": "open", "holiday": False, "calendar_date": d.isoformat(), "opens_at": at(opens), "closes_at": at(closes), **over}


def with_calendar(engine, now_ref, status, *, checked=None):
    engine.market_hours_provider = lambda at: status
    engine._market_status = status
    engine._market_checked_at = checked or now_ref[0]


# ----------------------------------------------------------------------------------------------------------- (1) one decision snapshot
class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.net = patch.object(socket.socket, "connect", side_effect=AssertionError("network used"))
        self.net.start()
        self.addCleanup(self.net.stop)
        self.clock = Clock()
        fx = Fx(self.clock)
        base = fx.fetchers()
        daily = lambda symbol, count: daily_candles(DAYS + [TODAY])
        index = lambda market, count: daily_candles(DAYS + [TODAY], start=D(2000), step=D(2))
        self.src = pt.TossScoutSource(pt.Fetchers(base.ranking, base.facts, base.candles, base.recent_bars, base.orderbooks, base.prices,
                                                  daily=daily, index_daily=index),
                                      clock=self.clock, clock_uncertainty=timedelta(seconds=1), monotonic=Mono())
        self.addCleanup(self.src.close)
        self.src.refresh_entry()
        self.src.refresh_daily()
        self.old = self.src._input

    def newer_input(self, market):
        facts = tuple(dataclasses.replace(f, market=market) for f in self.old.instruments)
        return dataclasses.replace(self.old, instruments=facts)

    def test_a_newer_published_input_cannot_change_which_context_an_older_decision_gets(self):
        self.assertIsNotNone(self.src.daily_context(NOW))
        newer = self.newer_input("KOSDAQ")                                   # a refresh publishes a different benchmark mapping meanwhile
        with self.src._lock:
            self.src._input, self.src._markets = newer, {f.symbol: f.market for f in newer.instruments}
        self.assertIsNone(self.src.daily_context(NOW))                       # "latest input" view: mapping changed -> no context (unchanged)
        self.assertIsNotNone(self.src.daily_context(NOW, self.old))          # the decision that read `old` is judged against `old`'s own facts
        self.assertIsNone(self.src.daily_context(NOW, newer))                # a decision on the newer input does not get the older build

    def test_the_guard_forwards_the_decisions_input_only_to_a_hook_that_declares_it(self):
        seen = []

        class Takes:
            def daily_context(self, now, data=None):
                seen.append(data)
                return None

        class Plain:
            def daily_context(self, now):
                seen.append("plain")
                return None
        guard_takes, guard_plain = pms.GuardedSource(Takes()), pms.GuardedSource(Plain())
        marker = object()
        guard_takes.daily_context(NOW, marker)
        guard_plain.daily_context(NOW, marker)                               # no error: the plain hook is called the old way
        self.assertEqual(seen, [marker, "plain"])

    def controller(self, hook, facts):
        m = PaperMvp.__new__(PaperMvp)
        m.source = SimpleNamespace(daily_context=hook)
        return m, SimpleNamespace(as_of=NOW, instruments=tuple(SimpleNamespace(symbol=k, market=v) for k, v in facts.items()))

    def ctx(self):
        return s.DailyContext(benchmarks={"KOSPI": ()}, market_of={"A": "KOSPI", "B": "KOSPI"}, stocks={"A": (), "B": ()})

    def test_controller_drops_only_symbols_whose_benchmark_differs_from_the_decisions_facts(self):
        m, data = self.controller(lambda now: self.ctx(), {"A": "KOSPI", "B": "KOSDAQ"})
        got = m._daily_for(data)
        self.assertEqual((set(got.market_of), set(got.stocks)), ({"A"}, {"A"}))      # B: the decision judged it KOSDAQ, the context says KOSPI
        m, data = self.controller(lambda now: self.ctx(), {"A": "KOSPI", "B": "KOSPI"})
        self.assertIs(m._daily_for(data).__class__, s.DailyContext)
        self.assertEqual(set(m._daily_for(data).market_of), {"A", "B"})
        m, data = self.controller(lambda now: self.ctx(), {})                         # no facts to compare with: unchanged (older contract)
        self.assertEqual(set(m._daily_for(data).market_of), {"A", "B"})
        m, data = self.controller(lambda now: None, {"A": "KOSPI"})
        self.assertIsNone(m._daily_for(data))

    def test_controller_hands_the_input_to_a_hook_that_declares_data(self):
        got = []

        def hook(now, data=None):
            got.append(data)
            return None
        m, data = self.controller(hook, {"A": "KOSPI"})
        m._daily_for(data)
        self.assertEqual(got, [data])


class MixedSummaryTests(unittest.TestCase):
    def summary(self, states):
        per = {sym: (s.Signal(s.NONE, ("X",), {"state": st}) if st else s.Signal(s.UNAVAILABLE, ("MARKET_BENCHMARK_UNKNOWN",)))
               for sym, st in states.items()}
        rep = s.SignalReport(s.Signal(s.UNAVAILABLE, ()), s.Signal(s.UNAVAILABLE, ()), {}, {}, None, None, None, market_by_symbol=per)
        return s.summary(rep)["market"]

    def test_mixed_means_judged_symbols_disagree(self):
        self.assertTrue(self.summary({"A": "UP", "B": "DOWN"})["mixed"])
        self.assertFalse(self.summary({"A": "UP", "B": "UP"})["mixed"])
        only_one = self.summary({"A": "UP", "B": None})                           # one judged + one unknown is NOT a disagreement
        self.assertFalse(only_one["mixed"])
        self.assertEqual((only_one["judged_states"], only_one["unjudged"]), (["UP"], ["B"]))
        self.assertEqual(self.summary({"A": None})["judged_states"], [])


# ------------------------------------------------------------------------------------------------- (2) trailing high-water mark persisted
class PeakPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.now = [THURSDAY_10]
        self.market, self.broker, self.engine = make_trader(self.now)
        self.engine._fresh_prices = {"005930"}
        self.engine.entry_tagger = lambda sym: dict(ex.scalp_tag({"orb_high": D(60000), "atr_1m": D(100)}, THURSDAY_10))
        self.assertTrue(self.engine._buy("005930", self.market.quote("005930").price))
        self.engine.entry_tagger = None

    def quote(self, price, market=None):
        (market or self.market)._prices["005930"] = D(price)

    def stored(self, broker=None):
        broker = broker or self.broker
        return [lot["context"].get("peak_price") for lot in broker.managed_lots()], [lot["context"].get("peak_price") for lot in broker._auto_lots]

    def test_a_raised_mark_is_stored_in_the_existing_lot_context_and_never_lowered(self):
        self.quote(70500)
        self.engine._manage_exits({})
        self.assertEqual(self.stored(), (["70500"], ["70500"]))
        self.assertFalse(self.broker.raise_lot_peak(self.broker.managed_lots()[0]["id"], D(70400)))
        self.assertFalse(self.broker.raise_lot_peak(self.broker.managed_lots()[0]["id"], D(70500)))
        self.assertEqual(self.stored(), (["70500"], ["70500"]))

    def test_bad_requests_change_nothing(self):
        lot_id = self.broker.managed_lots()[0]["id"]
        for who, price in ((lot_id, D("NaN")), (lot_id, D(0)), (lot_id, D(-1)), (lot_id, 70000), ("nope", D(80000))):
            with self.subTest(who=who, price=price):
                self.assertFalse(self.broker.raise_lot_peak(who, price))
        self.assertEqual(self.stored(), ([None], [None]))
        plain = self.broker.submit(__import__("auto_trader.models", fromlist=["OrderRequest"]).OrderRequest(symbol="000660", side="BUY", quantity=1),
                                   source="STRATEGY")
        self.assertEqual(plain.status.value, "FILLED")
        untagged = next(x for x in self.broker.managed_lots() if x["symbol"] == "000660")
        self.assertFalse(self.broker.raise_lot_peak(untagged["id"], D(999999)))      # an untagged lot never gets a mark
        self.assertNotIn("peak_price", next(x for x in self.broker.managed_lots() if x["symbol"] == "000660")["context"])

    def test_restart_resumes_the_trail_from_the_stored_mark(self):
        self.quote(70500)
        self.engine._manage_exits({})
        saved = json.loads(json.dumps(self.broker._state()))                           # exactly what the state row holds
        self.now[0] = THURSDAY_10 + timedelta(minutes=5)
        market2, broker2, engine2 = make_trader(self.now)
        broker2._restore_state(saved)
        engine2.configure(interval_seconds=10, short_period=2, long_period=3, order_quantity=1, target_symbols=[], strategy_name="PAPER-MVP Scout")
        engine2._fresh_prices = {"005930"}
        self.assertEqual(engine2._lot_peaks, {})                                        # nothing in memory after the restart
        market2._prices["005930"] = D(70290)                                           # 70500 - 2 x 100 = 70300: below the STORED trail
        engine2._manage_exits({})
        self.assertEqual(broker2.holding_quantity("005930"), 0)
        self.assertIn("SCALP_TRAILING", broker2.orders()[0].reason)

    def test_without_the_stored_mark_the_same_price_would_not_exit(self):
        """The control of the test above: a restart that forgot the mark restarts the trail from the current price (the BASELINE-05 gap)."""
        self.quote(70500)
        self.engine._manage_exits({})
        saved = json.loads(json.dumps(self.broker._state()))
        for row in saved["auto_lots"]:
            row["context"].pop("peak_price", None)
        market2, broker2, engine2 = make_trader(self.now)
        broker2._restore_state(saved)
        engine2.configure(interval_seconds=10, short_period=2, long_period=3, order_quantity=1, target_symbols=[], strategy_name="PAPER-MVP Scout")
        engine2._fresh_prices = {"005930"}
        market2._prices["005930"] = D(70290)
        engine2._manage_exits({})
        self.assertEqual(broker2.holding_quantity("005930"), 1)

    def test_saves_are_rate_limited_and_retried_after_the_interval(self):
        calls = []
        real = self.broker.raise_lot_peak
        self.broker.raise_lot_peak = lambda *a: (calls.append(a), real(*a))[1]
        clock = [1000.0]
        with patch("time.monotonic", lambda: clock[0]):
            for price in (70100, 70200, 70300):
                self.quote(price)
                self.engine._manage_exits({})
            self.assertEqual(len(calls), 1)                                             # one write for three rises inside the interval
            self.assertEqual(self.engine._lot_peaks[self.broker.managed_lots()[0]["id"]], D(70300))     # memory is always current
            clock[0] += 16
            self.quote(70400)
            self.engine._manage_exits({})
        self.assertEqual((len(calls), self.stored()[0]), (2, ["70400"]))

    def test_a_failed_save_rolls_back_atomically_and_does_not_stop_monitoring(self):
        self.quote(70500)
        self.engine._manage_exits({})
        lot_id = self.broker.managed_lots()[0]["id"]
        with patch.object(self.broker, "_save_state", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.broker.raise_lot_peak(lot_id, D(71000))
            self.assertEqual(self.stored(), (["70500"], ["70500"]))                     # neither copy of the lot was left half-updated
            self.quote(71000)
            with patch("time.monotonic", lambda: 10 ** 6):
                self.engine._manage_exits({})                                           # the engine swallows the failure: still monitored
            self.assertEqual(self.engine._lot_peaks[lot_id], D(71000))
            self.assertEqual(self.broker.holding_quantity("005930"), 1)
        with patch("time.monotonic", lambda: 10 ** 7):
            self.quote(71100)
            self.engine._manage_exits({})
        self.assertEqual(self.stored(), (["71100"], ["71100"]))                         # retried and stored once the save works again

    def test_stale_prices_never_raise_the_mark(self):
        self.engine._fresh_prices = set()
        self.quote(90000)
        self.engine._manage_exits({})
        self.assertEqual(self.stored(), ([None], [None]))


class PeakDatabaseRoundTripTests(MvpBase):
    """Same as above against the REAL storage path, but only in the isolated test database (MvpBase refuses anything else)."""

    def setUp(self):
        super().setUp()
        self.broker.risk_manager.auto_limits = AutoLimits(Decimal(10 ** 7))
        self.symbol = self.market.stocks()[0].symbol
        self.engine.configure(interval_seconds=10, short_period=2, long_period=3, order_quantity=1, target_symbols=[],
                              strategy_name="PAPER-MVP Scout", take_profit_rate=D(1000), stop_loss_rate=D(90), max_holding_days=20)
        self.engine._fresh_prices = {self.symbol}
        tag = ex.scalp_tag({"orb_high": D(1), "atr_1m": D(1)}, self.clock())
        order = self.broker.submit(OrderRequest(symbol=self.symbol, side="BUY", quantity=1), source="STRATEGY", lot_tag=tag)
        self.assertEqual(order.status.value, "FILLED")

    def restored(self):
        broker = paper.PaperBroker(self.market, self.CASH, account_name="mvp-test")           # what a server restart does
        broker.initialize()
        return broker

    def test_the_mark_survives_a_reconstruction_from_the_database(self):
        self.market._prices[self.symbol] = self.market.quote(self.symbol).price * 2
        self.engine._manage_exits({})
        mark = self.broker.managed_lots()[0]["context"]["peak_price"]
        self.assertEqual([lot["context"].get("peak_price") for lot in self.restored()._auto_lots], [mark])

    def test_a_failed_database_save_leaves_the_stored_mark_unchanged(self):
        self.market._prices[self.symbol] = self.market.quote(self.symbol).price * 2
        self.engine._manage_exits({})
        mark = self.broker.managed_lots()[0]["context"]["peak_price"]
        with patch.object(self.broker, "_save_state", side_effect=OSError("db down")):
            with self.assertRaises(OSError):
                self.broker.raise_lot_peak(self.broker.managed_lots()[0]["id"], D(10 ** 9))
        self.assertEqual(self.broker.managed_lots()[0]["context"]["peak_price"], mark)
        self.assertEqual([lot["context"].get("peak_price") for lot in self.restored()._auto_lots], [mark])


# ------------------------------------------------------------------------------------- (3) tagged forced exits need a verified-fresh price
class ForcedExitFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.now = [THURSDAY_10]
        self.market, self.broker, self.engine = make_trader(self.now)

    def hold(self, tag):
        self.engine.entry_tagger = (lambda sym: dict(tag)) if tag is not None else None
        self.assertTrue(self.engine._buy("005930", self.market.quote("005930").price))
        self.engine.entry_tagger = None

    def test_a_stale_price_never_fills_a_tagged_forced_stop_even_with_bars(self):
        self.hold(ex.swing_tag({"catr": D(100)}, THURSDAY_10))
        self.market._prices["005930"] = D(60000)                                         # far below the forced 5 % stop
        self.engine._fresh_prices = set()                                                # the provider did not vouch for this price
        self.engine._manage_exits({"005930": [bar(60000)] * 5})
        self.assertEqual(self.broker.holding_quantity("005930"), 1)
        self.engine._fresh_prices = {"005930"}
        self.engine._manage_exits({"005930": [bar(60000)] * 5})
        self.assertEqual(self.broker.holding_quantity("005930"), 0)
        self.assertIn("손절률", self.broker.orders()[0].reason)

    def test_untagged_lots_keep_the_legacy_gate_exactly(self):
        self.hold(None)
        self.market._prices["005930"] = D(60000)
        self.engine._fresh_prices = set()
        self.engine._manage_exits({"005930": [bar(60000)] * 5})
        self.assertEqual(self.broker.holding_quantity("005930"), 0)                      # legacy lots still follow bars + quote, as before
        self.assertIn("손절률", self.broker.orders()[0].reason)

    def test_through_a_poll_only_the_feeds_fresh_symbols_may_exit(self):
        self.hold(ex.swing_tag({"catr": D(100)}, THURSDAY_10))
        market, price = self.market, [D(60000)]

        class Feed:
            prices_requested_at = None
            unavailable = {}
            fresh = set()

            def read(self, symbols, valuation, period, at):
                return {"005930": price[0]}, {"005930": [bar(price[0], at=THURSDAY_10 - timedelta(minutes=1))] * 5}
        self.engine.price_feed, self.engine.candidate_provider = Feed(), (lambda at: [])
        asyncio.run(self.engine.poll_market())
        self.assertEqual(self.broker.holding_quantity("005930"), 1)                      # price + bars arrived, but not judged fresh
        Feed.fresh = {"005930"}
        asyncio.run(self.engine.poll_market())
        self.assertEqual(self.broker.holding_quantity("005930"), 0)

    def test_missing_data_leaves_the_holding_to_the_existing_stop_and_recovery_contract(self):
        self.hold(ex.scalp_tag({"orb_high": D(60000), "atr_1m": None}, THURSDAY_10))
        self.now[0] = datetime(2026, 12, 10, 15, 12, tzinfo=KST)                        # same-day flat time passed, but no fresh price at all
        self.engine._fresh_prices = set()
        self.engine._manage_exits({})
        self.assertEqual(self.broker.holding_quantity("005930"), 1)                      # no invented fill; the lot stays, the emergency stop still works
        self.assertFalse(self.broker.emergency_active())


# ------------------------------------------------------------------------------------------------------ (4) early close / session deadline
class EarlyCloseTests(unittest.TestCase):
    def setUp(self):
        self.now = [datetime(2026, 12, 10, 12, 0, tzinfo=KST)]
        self.market, self.broker, self.engine = make_trader(self.now)

    def calendar(self, **kw):
        with_calendar(self.engine, self.now, status_for(self.now[0], **kw))

    def test_trusted_close_needs_the_same_checks_as_the_operating_state(self):
        self.assertIsNone(self.engine.trusted_session_close(self.now[0]))                # no market-hours provider at all
        self.calendar(closes="14:00")
        self.assertEqual(self.engine.trusted_session_close(self.now[0]), datetime(2026, 12, 10, 14, 0, tzinfo=KST))
        self.calendar(closes="16:00")
        self.assertEqual(self.engine.trusted_session_close(self.now[0]).time(), time(15, 20))      # capped by the engine's own end
        for name, kw, checked in (("holiday", dict(holiday=True), None), ("closed", dict(state="closed"), None),
                                  ("unknown", dict(state="unknown"), None), ("other date", dict(calendar_date="2026-12-09"), None),
                                  ("bad close", dict(closes_at="soon"), None), ("naive close", dict(closes_at="2026-12-10T14:00:00"), None),
                                  ("close before open", dict(closes_at="2026-12-10T08:00:00+09:00"), None),
                                  ("stale check", {}, self.now[0] - timedelta(seconds=91))):
            with self.subTest(name):
                status = {**status_for(self.now[0], closes="14:00"), **kw}
                with_calendar(self.engine, self.now, status, checked=checked)
                self.assertIsNone(self.engine.trusted_session_close(self.now[0]))

    def mvp(self, close="14:00"):
        m = PaperMvp.__new__(PaperMvp)
        m.engine, m._clock = self.engine, lambda: self.now[0]
        m._entry_tags = dict(tags={"005930": ex.scalp_tag({"orb_high": D(60000), "atr_1m": None}, self.now[0])}, caps={}, as_of=self.now[0])
        m.allocation, m.signal_params = object(), object()
        if close:
            self.calendar(closes=close)
        return m

    def test_an_early_close_pulls_the_last_entry_and_the_flat_time_earlier(self):
        m = self.mvp("14:00")                                                           # flat 13:50, last entry 13:30
        got = m._tag_for("005930")
        self.assertEqual(round(got["_valid_for"]), 90)                                  # decision age limit, not the 13:30 limit, is the smaller one
        self.now[0] = datetime(2026, 12, 10, 13, 29, 30, tzinfo=KST)
        with_calendar(self.engine, self.now, status_for(self.now[0], closes="14:00"))
        m._entry_tags["as_of"] = self.now[0]
        self.assertEqual(round(m._tag_for("005930")["_valid_for"]), 30)                 # ends exactly at 13:30
        self.now[0] = datetime(2026, 12, 10, 13, 31, tzinfo=KST)
        with_calendar(self.engine, self.now, status_for(self.now[0], closes="14:00"))
        m._entry_tags["as_of"] = self.now[0]
        self.assertIsNone(m._tag_for("005930"))                                          # the 14:50 default would still have allowed this

    def test_a_normal_day_keeps_the_fixed_times_and_an_unconfirmed_calendar_holds_the_entry(self):
        m = self.mvp("15:30")
        self.assertIsNotNone(m._tag_for("005930"))
        self.now[0] = datetime(2026, 12, 10, 14, 49, 30, tzinfo=KST)
        with_calendar(self.engine, self.now, status_for(self.now[0], closes="15:30"))
        m._entry_tags["as_of"] = self.now[0]
        self.assertEqual(round(m._tag_for("005930")["_valid_for"]), 30)
        self.now[0] = datetime(2026, 12, 10, 12, 0, tzinfo=KST)
        m._entry_tags["as_of"] = self.now[0]
        with_calendar(self.engine, self.now, status_for(self.now[0], closes="15:30"), checked=self.now[0] - timedelta(minutes=5))
        self.assertIsNone(m._tag_for("005930"))                                          # calendar provider present but not trusted: no new scalp
        self.engine._market_status = {"state": "unknown"}
        self.engine._market_checked_at = self.now[0]
        self.assertIsNone(m._tag_for("005930"))

    def test_without_a_calendar_provider_the_engine_end_rule_is_unchanged(self):
        m = self.mvp(None)
        self.assertIsNotNone(m._tag_for("005930"))
        self.engine.trading_end = time(15, 5)                                            # engine ends before the flat time: still no scalp
        self.assertIsNone(m._tag_for("005930"))

    def test_deadlines_helper(self):
        day = datetime(2026, 12, 10, 12, 0, tzinfo=KST)
        self.assertEqual(ex.scalp_deadlines(day, None), (day.replace(hour=14, minute=50), day.replace(hour=15, minute=10)))
        self.assertEqual(ex.scalp_deadlines(day, day.replace(hour=14, minute=0)), (day.replace(hour=13, minute=30), day.replace(hour=13, minute=50)))
        self.assertEqual(ex.scalp_deadlines(day, day.replace(hour=15, minute=30)), (day.replace(hour=14, minute=50), day.replace(hour=15, minute=10)))
        other = day + timedelta(days=1)
        self.assertEqual(ex.scalp_deadlines(day, other.replace(hour=11)), ex.scalp_deadlines(day, None))     # a close of another date is ignored

    def hold_scalp(self):
        self.engine.entry_tagger = lambda sym: dict(ex.scalp_tag({"orb_high": D(60000), "atr_1m": None}, self.now[0]))
        self.assertTrue(self.engine._buy("005930", self.market.quote("005930").price))
        self.engine.entry_tagger = None
        self.engine._fresh_prices = {"005930"}

    def test_the_open_scalp_lot_is_flattened_before_an_early_close(self):
        self.calendar(closes="14:00")
        self.hold_scalp()
        self.now[0] = datetime(2026, 12, 10, 13, 49, tzinfo=KST)
        with_calendar(self.engine, self.now, status_for(self.now[0], closes="14:00"))
        self.engine._manage_exits({})
        self.assertEqual(self.broker.holding_quantity("005930"), 1)
        self.now[0] = datetime(2026, 12, 10, 13, 51, tzinfo=KST)
        with_calendar(self.engine, self.now, status_for(self.now[0], closes="14:00"))
        self.engine._manage_exits({})
        self.assertEqual(self.broker.holding_quantity("005930"), 0)
        self.assertIn("SCALP_EOD_FLAT", self.broker.orders()[0].reason)

    def test_without_a_trusted_close_the_fixed_flat_time_still_applies(self):
        self.calendar(closes="14:00")
        self.hold_scalp()
        self.now[0] = datetime(2026, 12, 10, 13, 55, tzinfo=KST)
        with_calendar(self.engine, self.now, status_for(self.now[0], closes="14:00"), checked=self.now[0] - timedelta(seconds=60))
        self.engine._manage_exits({})                                                   # trusted (60 s old): flat at 13:50 -> sells
        self.assertEqual(self.broker.holding_quantity("005930"), 0)


# ---------------------------------------------------------------------------- (5) swing exit_daily: synthetic end to end, real data unmeasured
class SwingExitDailySyntheticTests(unittest.TestCase):
    def setUp(self):
        self.net = patch.object(socket.socket, "connect", side_effect=AssertionError("network used"))
        self.net.start()
        self.addCleanup(self.net.stop)
        self.now = [NOW]
        self.market, self.broker, self.engine = make_trader(self.now)
        closes = [D(100)] * 100 + [D(100) - i for i in range(1, 21)]                    # flat, then -1 per day: last close 80 << 50-day mean
        days = DAYS[-len(closes):]
        self.series = [LiveStockCandle(timestamp=datetime(d.year, d.month, d.day, tzinfo=KST), open_price=c, high_price=c, low_price=c,
                                       close_price=c, volume=D(1000)) for d, c in zip(days, closes)]
        self.calls = []
        clock, fx = Clock(), None
        fx = Fx(clock)
        base = fx.fetchers()

        def daily(symbol, count):
            self.calls.append((symbol, count))
            return self.series
        self.src = pt.TossScoutSource(pt.Fetchers(base.ranking, base.facts, base.candles, base.recent_bars, base.orderbooks, base.prices, daily=daily),
                                      clock=clock, clock_uncertainty=timedelta(seconds=1), monotonic=Mono())
        self.addCleanup(self.src.close)
        self.mvp = PaperMvp.__new__(PaperMvp)
        self.mvp.source = pms.GuardedSource(self.src)
        self.engine.exit_data = self.mvp._exit_data
        self.engine._fresh_prices = {"005930"}
        self.engine.entry_tagger = lambda sym: dict(ex.swing_tag({"catr": D(1000)}, NOW))
        self.assertTrue(self.engine._buy("005930", self.market.quote("005930").price))
        self.engine.entry_tagger = None

    def test_trend_invalidation_flows_from_the_provider_cache_to_a_sell(self):
        self.engine._manage_exits({})                                                    # first read: nothing cached, the worker would be woken
        self.assertEqual(self.broker.holding_quantity("005930"), 1)
        self.src.refresh_exit_daily()                                                    # what the worker runs (fake fetcher, no network)
        self.assertEqual(self.calls, [("005930", 200)])                                  # one 1d page for the one held symbol
        self.engine._manage_exits({})
        self.assertEqual(self.broker.holding_quantity("005930"), 0)
        self.assertIn("SWING_TREND_INVALIDATED", self.broker.orders()[0].reason)

    def test_without_a_daily_fetcher_the_path_is_honestly_absent_and_the_label_says_unmeasured(self):
        self.assertEqual(self.src.coverage_report()["daily"]["swing_exit_daily"], "SYNTHETIC_VERIFIED_REAL_UNMEASURED")
        f = Fx(Clock()).fetchers()
        bare = pt.TossScoutSource(f, clock=Clock(), clock_uncertainty=timedelta(seconds=1), monotonic=Mono())
        self.addCleanup(bare.close)
        self.assertEqual(bare.coverage_report()["daily"]["swing_exit_daily"], "NO_DAILY_FETCHER")
        self.assertFalse(pms.GuardedSource(bare).supports_exit_daily)

    def test_swing_stays_off_unless_explicitly_enabled(self):
        self.assertFalse(PaperMvp.swing_execution)
        self.assertFalse(ex.swing_enabled({}))
        self.assertFalse(ex.swing_enabled({ex.SWING_ENV: "1"}))
        self.assertTrue(ex.swing_enabled({ex.SWING_ENV: "ENABLED"}))


if __name__ == "__main__":
    unittest.main()
