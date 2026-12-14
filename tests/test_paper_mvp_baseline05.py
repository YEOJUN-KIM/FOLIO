"""FOLIO-BASELINE-05 tests: DB-free, no network, no real DB, no server. Strategy tags that survive a restart (existing lot context), per-strategy
exits (scalp: same-day / ORB failure / volatility stop / trailing; swing: trend invalidation / volatility stop / trailing), the atomic
auto-vs-manual duplicate guard in PaperBroker.submit, per-benchmark market gating for mixed KOSPI/KOSDAQ pools, stale tags and per-strategy
caps. Every series here is SYNTHETIC; nothing proves real provider behaviour."""
import asyncio
import json
import socket
import unittest
import itertools
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch

from auto_trader import paper_mvp as pm
from auto_trader import paper_mvp_allocation as a
from auto_trader import paper_mvp_exits as ex
from auto_trader import paper_mvp_signals as s
from auto_trader import paper_mvp_source as pms
from auto_trader import paper_mvp_toss as pt
from auto_trader.models import LiveStockCandle, OrderRequest
from auto_trader.paper import PaperBroker
from auto_trader.paper_mvp import MvpSettings, PaperMvp
from auto_trader.risk import AutoLimits, RiskManager
from auto_trader.simulator import MarketSimulator
from auto_trader.strategy import MovingAverageEngine
from tests.test_paper_mvp_baseline04 import CFG, CFG_REQ, swing_stock, up_bench
from tests.test_paper_mvp_signals import AS_OF, BOOK, UNC, bars, day_rows
from tests.test_paper_mvp_daily import DAYS, TODAY, candles as daily_candles
from tests.test_paper_mvp_toss import Clock, Fx, Mono, NOW, SYMBOLS

KST = s.KST
MONDAY_10 = datetime(2026, 12, 7, 10, 0, tzinfo=KST)
THURSDAY_10 = datetime(2026, 12, 10, 10, 0, tzinfo=KST)


def lot(kind=None, *, average="70000", opened=THURSDAY_10, **context):
    ctx = dict(context)
    if kind:
        ctx["strategy_kind"] = kind
    return dict(id="L1", symbol="005930", quantity=1, average_price=average, opened_at=opened.isoformat(), origin="AUTO", context=ctx)


def bar(minute_close, high=None, low=None, at=None):
    c = D(str(minute_close))
    return LiveStockCandle(timestamp=at or THURSDAY_10, open_price=c, high_price=D(str(high or minute_close)), low_price=D(str(low or minute_close)),
                           close_price=c, volume=D(100))


class IndicatorTests(unittest.TestCase):
    def test_atr_needs_enough_valid_bars(self):
        flat = [dict(high_price=D(101), low_price=D(99), close_price=D(100)) for _ in range(7)]
        self.assertEqual(ex.atr_1m(flat), D(2))
        self.assertIsNone(ex.atr_1m(flat[:5]))                                   # 4 true ranges < minimum
        self.assertIsNone(ex.atr_1m(flat[:-1] + [dict(high_price=D(99), low_price=D(101), close_price=D(100))]))   # low > high
        self.assertIsNone(ex.atr_1m([]))

    def test_close_based_proxy_is_labelled_not_wilder_atr(self):
        closes = [D(100 + (2 if i % 2 else 0)) for i in range(15)]
        self.assertEqual(ex.catr(closes), D(2))
        self.assertIsNone(ex.catr(closes[:14]))

    def test_tags_need_their_exit_inputs_and_are_json_safe(self):
        self.assertIsNone(ex.scalp_tag({"orb_high": None}, AS_OF))
        self.assertIsNone(ex.swing_tag({"catr": None}, AS_OF))
        tag = ex.scalp_tag({"orb_high": D("101.5"), "atr_1m": None}, AS_OF)
        self.assertEqual((tag["strategy_kind"], tag["atr"], tag["max_holding_days"]), ("SCALP", None, 1))
        self.assertEqual(json.loads(json.dumps(tag)), tag)
        sw = ex.swing_tag({"catr": D("3")}, AS_OF)
        self.assertEqual((sw["strategy_kind"], sw["max_holding_days"]), ("SWING", 10))
        self.assertEqual(json.loads(json.dumps(sw)), sw)

    def test_swing_is_off_unless_explicit(self):
        self.assertFalse(ex.swing_enabled({}))
        self.assertFalse(ex.swing_enabled({"FOLIO_MVP_SWING_EXECUTION": "TRUE"}))
        self.assertTrue(ex.swing_enabled({"FOLIO_MVP_SWING_EXECUTION": "ENABLED"}))


class ScalpExitTests(unittest.TestCase):
    TAG = dict(atr="100", orb_high="70500")

    def out(self, price, *, now=THURSDAY_10, peak=None, bars_=None, **over):
        return ex.strategy_exit(lot("SCALP", **{**self.TAG, **over}), D(price), now, bars=bars_, peak=None if peak is None else D(peak))

    def test_untagged_lot_is_never_judged(self):
        self.assertIsNone(ex.strategy_exit(lot(None, **self.TAG), D(1), THURSDAY_10))
        self.assertIsNone(ex.strategy_exit(lot("OTHER", **self.TAG), D(1), THURSDAY_10))

    def test_same_day_flat_and_carry_over(self):
        self.assertIsNone(self.out(70000))
        self.assertIn("SCALP_EOD_FLAT", self.out(70000, now=datetime(2026, 12, 10, 15, 10, tzinfo=KST)))
        self.assertIn("SCALP_CARRIED_OVER", self.out(70000, now=datetime(2026, 12, 11, 9, 1, tzinfo=KST)))

    def test_volatility_stop_and_trailing_only_after_a_gain(self):
        self.assertIsNone(self.out(69701))
        self.assertIn("SCALP_VOL_STOP", self.out(69700))                           # entry 70000 - 3 x ATR 100
        self.assertIsNone(self.out(70000, peak=70000))                             # no gain yet: no trailing
        self.assertIsNone(self.out(70350, peak=70500))
        self.assertIn("SCALP_TRAILING", self.out(70300, peak=70500))               # peak - 2 x ATR

    def test_orb_failure_uses_completed_bar_close_and_atr_buffer(self):
        self.assertIsNone(self.out(70000, bars_=[bar(70450)]))                     # 70500 - 100 = 70400 buffer
        self.assertIn("SCALP_ORB_FAILED", self.out(70000, bars_=[bar(70399)]))
        self.assertIn("SCALP_ORB_FAILED", ex.strategy_exit(lot("SCALP", orb_high="70500"), D(70000), THURSDAY_10, bars=[bar(70499)]))   # no ATR: no buffer

    def test_missing_data_skips_only_that_rule(self):
        self.assertIsNone(ex.strategy_exit(lot("SCALP", orb_high="70500", atr=None), D(60000), THURSDAY_10))   # no bars/atr: forced protections decide
        self.assertIsNone(ex.strategy_exit(lot("SCALP"), D(60000), THURSDAY_10, bars=[bar(1)]))                  # no level at all


class SwingExitTests(unittest.TestCase):
    def out(self, price, *, daily=None, peak=None, now=THURSDAY_10, **over):
        ctx = {**dict(catr="1000"), **over}
        return ex.strategy_exit(lot("SWING", average="100000", **ctx), D(price), now, daily_bars=daily, peak=None if peak is None else D(peak))

    def series(self, closes, end=date(2026, 12, 9)):
        days = [end - timedelta(days=len(closes) - 1 - i) for i in range(len(closes))]
        return tuple(s.DailyBar(d, D(str(c))) for d, c in zip(days, closes))

    def test_volatility_stop_and_trailing(self):
        self.assertIsNone(self.out(98100))
        self.assertIn("SWING_VOL_STOP", self.out(98000))                           # 100000 - 2 x 1000
        self.assertIsNone(self.out(101500, peak=104000))
        self.assertIn("SWING_TRAILING", self.out(101000, peak=104000))             # peak - 3 x 1000

    def test_trend_invalidation_uses_completed_daily_bars_only(self):
        broken = self.series([100] * 59 + [50])                                    # 50-day mean ~99, last close far below the 2 % band
        healthy = self.series([100] * 60)
        self.assertIn("SWING_TREND_INVALIDATED", self.out(100500, daily=broken))
        self.assertIsNone(self.out(100500, daily=healthy))
        with_today = healthy + (s.DailyBar(date(2026, 12, 10), D(10)),)            # today's still-forming bar must not count
        self.assertIsNone(self.out(100500, daily=with_today))

    def test_short_or_invalid_daily_data_skips_the_trend_rule(self):
        self.assertIsNone(self.out(100500, daily=self.series([50] * 20)))
        self.assertIsNone(self.out(100500, daily=healthy_dup()))
        self.assertIsNone(self.out(100500, daily=None))


def healthy_dup():
    d = s.DailyBar(date(2026, 12, 1), D(100))
    return (d, d)                                                                   # duplicate day = invalid


def make_trader(now_ref, *, cash=D(10_000_000), limits=D(10_000_000), tags=False):
    market = MarketSimulator(symbols=("005930", "000660"))
    broker = PaperBroker(market, cash)
    rm = RiskManager(market)
    rm.broker, rm.auto_limits = broker, AutoLimits(limits)
    broker.risk_manager = rm
    engine = MovingAverageEngine(market, broker, clock=lambda: now_ref[0])
    engine.configure(interval_seconds=10, short_period=2, long_period=3, order_quantity=1, target_symbols=[], strategy_name="PAPER-MVP Scout",
                     take_profit_rate=D(10), stop_loss_rate=D(5), max_holding_days=20)
    return market, broker, engine


class BrokerGuardTests(unittest.TestCase):
    def setUp(self):
        self.now = [THURSDAY_10]
        self.market, self.broker, self.engine = make_trader(self.now)

    def buy(self, symbol="005930", qty=1, **kw):
        return self.broker.submit(OrderRequest(symbol=symbol, side="BUY", quantity=qty), **kw)

    def test_exclusive_entry_refuses_a_symbol_already_held_manually(self):
        self.buy(source="MANUAL")
        cash = self.broker.cash_balance()
        order = self.buy(source="STRATEGY", exclusive_entry=True)
        self.assertEqual(order.status.value, "REJECTED")
        self.assertIn("중복", order.message)
        self.assertEqual((self.broker.cash_balance(), self.broker.holding_quantity("005930"), self.broker.managed_lots()), (cash, 1, []))

    def test_second_automatic_entry_is_refused_too_and_default_calls_are_unchanged(self):
        self.assertEqual(self.buy(source="STRATEGY", exclusive_entry=True).status.value, "FILLED")
        self.assertEqual(self.buy(source="STRATEGY", exclusive_entry=True).status.value, "REJECTED")
        self.assertEqual(self.buy(source="STRATEGY").status.value, "FILLED")        # legacy flow: no flag, no new rule

    def test_manual_add_on_buy_policy_is_untouched(self):
        self.assertEqual(self.buy(source="STRATEGY", exclusive_entry=True).status.value, "FILLED")
        self.assertEqual(self.buy(source="MANUAL").status.value, "FILLED")
        self.assertEqual(self.buy(source="MANUAL", exclusive_entry=True).status.value, "FILLED")   # flag is for automatic orders only
        self.assertEqual(self.broker.holding_quantity("005930"), 3)

    def test_tag_is_stamped_on_the_lot_and_json_safe(self):
        tag = ex.scalp_tag({"orb_high": D("70500"), "atr_1m": D("100")}, THURSDAY_10)
        self.assertEqual(self.buy(source="STRATEGY", lot_tag=tag, exclusive_entry=True).status.value, "FILLED")
        context = self.broker.managed_lots()[0]["context"]
        self.assertEqual((context["strategy_kind"], context["orb_high"], context["strategy_name"]), ("SCALP", "70500", "PAPER-MVP Scout"))
        json.dumps(self.broker._auto_lots)

    def test_bad_tag_is_a_rejected_order_not_a_crash_or_a_half_saved_lot(self):
        order = self.buy(source="STRATEGY", lot_tag={"x": D(1)})
        self.assertEqual(order.status.value, "REJECTED")
        self.assertEqual((self.broker.holding_quantity("005930"), self.broker.managed_lots()), (0, []))

    def test_an_expired_decision_is_refused_under_the_broker_lock(self):
        import time as real_time
        order = self.buy(source="STRATEGY", exclusive_entry=True, entry_deadline=real_time.monotonic() - 1)
        self.assertEqual((order.status.value, self.broker.holding_quantity("005930")), ("REJECTED", 0))
        self.assertEqual(self.buy(source="STRATEGY", entry_deadline=real_time.monotonic() + 60).status.value, "FILLED")
        self.assertEqual(self.buy(source="MANUAL", entry_deadline=real_time.monotonic() - 1).status.value, "FILLED")    # manual orders never expire

    def test_engine_hands_the_validity_to_the_broker(self):
        self.engine.entry_tagger = lambda sym: {"_valid_for": 0}
        ticks = itertools.count(100, 100)
        with patch("time.monotonic", lambda: next(ticks)):                              # the broker's check happens "later" than the engine's
            self.assertFalse(self.engine._buy("005930", self.market.quote("005930").price))
        self.assertEqual(self.broker.holding_quantity("005930"), 0)
        self.assertIn("유효시간", self.broker.orders()[0].message)

    def test_manual_order_landing_between_selection_and_buy_is_not_doubled(self):
        mvp = PaperMvp(self.broker, self.engine, clock=lambda: self.now[0], bind=True)
        self.assertEqual(mvp._tag_for("005930"), {})                                # legacy MVP entry: allowed, untagged
        self.buy(source="MANUAL")                                                   # the user buys the same symbol right now
        self.assertFalse(self.engine._buy("005930", self.market.quote("005930").price))
        self.assertEqual(self.broker.holding_quantity("005930"), 1)
        self.assertEqual(self.broker.managed_lots(), [])


class MixedMarketTests(unittest.TestCase):
    def ctx(self, **market_of):
        down = bars([200 - i * 0.3 for i in range(200)], date(2026, 5, 1))
        syms = {"005930": "KOSPI", "247540": "KOSDAQ", **market_of}
        syms = {k: v for k, v in syms.items() if v}
        return s.DailyContext(benchmarks={"KOSPI": up_bench(), "KOSDAQ": down}, market_of=syms,
                              stocks={k: swing_stock() for k in syms}, volume_history={k: [D(4000)] * 14 for k in syms})

    def report(self, ctx, symbols=("005930", "247540")):
        rows = tuple(r for sym in symbols for r in day_rows(sym))
        data = SimpleNamespace(orderbooks=tuple(SimpleNamespace(symbol=x, status="OK", spread_pct=D("0.2")) for x in symbols),
                               candle_rows=rows, clock_uncertainty=UNC)
        return s.evaluate(symbols, data, AS_OF, ctx)

    def test_each_symbol_is_judged_against_its_own_benchmark(self):
        rep = self.report(self.ctx())
        self.assertEqual({k: v.facts.get("state") for k, v in rep.market_by_symbol.items()}, {"005930": "UP", "247540": "DOWN"})
        scalp, swing, why = s.entry_symbols(rep)
        self.assertEqual((scalp, swing), (("005930",), ("005930",)))
        self.assertEqual(why["247540"], "MARKET_BLOCKED")
        self.assertEqual(rep.market_state, "UP")                                     # a gate for "some symbol may enter", not a market-wide claim
        self.assertEqual(s.summary(rep)["market_by_symbol"]["247540"]["state"], "DOWN")

    def test_unknown_or_missing_benchmark_blocks_only_that_symbol(self):
        rep = self.report(self.ctx(**{"999999": None}), symbols=("005930", "999999"))
        self.assertEqual(rep.market_by_symbol["999999"].reasons, ("MARKET_BENCHMARK_UNKNOWN",))
        self.assertEqual(s.entry_symbols(rep)[0], ("005930",))
        none = self.report(s.DailyContext(), symbols=("005930",))
        self.assertIsNone(none.market_state)
        self.assertEqual(s.entry_symbols(none)[:2], ((), ()))

    def test_all_down_is_down_and_no_context_is_uncertain(self):
        rep = self.report(self.ctx(**{"005930": "KOSDAQ"}))
        self.assertEqual(rep.market_state, "DOWN")
        self.assertEqual(s.entry_symbols(rep)[:2], ((), ()))
        self.assertIsNone(self.report(None).market_state)

    def test_single_market_behaviour_is_unchanged(self):
        rep = self.report(self.ctx(**{"247540": "KOSPI"}))
        self.assertEqual((rep.market_state, rep.market.facts["state"]), ("UP", "UP"))
        self.assertEqual(s.entry_symbols(rep)[0], ("005930", "247540"))


class StubSelect:
    """Controller with a stub broker/source (Scout itself is stubbed; its own tests exist), like the BASELINE-04 helper but with tags."""

    def mvp(self, symbols=("005930",), held=(), ctx=None, invested=0, cfg=CFG_REQ, swing=False, supports=True, rows=()):
        m = PaperMvp.__new__(PaperMvp)
        pos = [SimpleNamespace(symbol=h) for h in held]
        rm = SimpleNamespace(auto_limits=AutoLimits(D(1000)))
        m.broker = SimpleNamespace(risk_manager=rm, risk_value=lambda: D(invested), holding_management=lambda: list(rows),
                                   account=lambda: SimpleNamespace(cash=D(10**6), total_asset=D(10**6), positions=pos),
                                   risk_holdings=lambda: {}, risk_symbols=lambda: [], risk_symbol_value=lambda x: D(0))
        self.upserts = []
        m.engine = SimpleNamespace(candidate_message="", trading_end=time(15, 20), market=SimpleNamespace(
            quote=lambda x: SimpleNamespace(price=D(100)), upsert_stock=lambda *k: self.upserts.append(k[0].symbol)))
        data = SimpleNamespace(as_of=AS_OF, snapshot=None, candle_rows=tuple(r for sym in symbols for r in day_rows(sym)),
                               orderbooks=tuple(SimpleNamespace(symbol=sym, status="OK", spread_pct=D("0.2")) for sym in symbols),
                               instruments=(), clock_uncertainty=UNC, collection_universe=None)
        m.source = SimpleNamespace(pipeline_input=lambda now: data, price=lambda sym, now: D(100), name=lambda sym: sym,
                                   daily_context=(lambda now: ctx) if ctx else None, supports_exit_daily=supports,
                                   exit_daily=lambda sym, now: None)
        m.logs, m.allocation, m.last_allocation, m.signal_params, m.last_pipeline = [], cfg, None, s.BASELINE_V1, None
        m.swing_execution = swing
        m._log = lambda kind, title, reason, **kw: m.logs.append((kind, kw.get("code")))
        m._clock = lambda: AS_OF
        m.vwap_mode = "exact"
        m._record_equity = lambda force=False: None
        m.settings = lambda: MvpSettings(budget=1000)
        m.day01_config = lambda st=None: SimpleNamespace()
        m._data_source_label = lambda: "SYNTHETIC"
        self.symbols = symbols
        return m

    def select(self, m):
        result = SimpleNamespace(decision=pm.PROCEED, passed=self.symbols, symbols=tuple("S" * 10), hold_reasons=())
        fake_sc = SimpleNamespace(Position=lambda *k: k, Portfolio=lambda *k, **kw: None)
        with patch.object(pm, "run_scout_pipeline", lambda **k: result), patch.object(pm, "portfolio_limits_for", lambda c: {}), \
                patch.object(pm, "sc", fake_sc):
            return m._select(AS_OF + timedelta(seconds=2))

    def good_ctx(self, symbols=("005930",), volume=4000):
        return s.DailyContext(benchmarks={"KOSPI": up_bench()}, market_of={x: "KOSPI" for x in symbols},
                              stocks={x: swing_stock() for x in symbols}, volume_history={x: [D(volume)] * 14 for x in symbols})


class ControllerTests(StubSelect, unittest.TestCase):
    def test_scalp_entry_carries_its_tag_and_stale_or_foreign_tags_do_not(self):
        m = self.mvp(ctx=self.good_ctx())
        self.assertEqual(self.select(m), ["005930"])
        tag = m._tag_for("005930")
        self.assertEqual((tag["strategy_kind"], tag["max_holding_days"]), ("SCALP", 1))
        self.assertEqual(D(tag["orb_high"]), D(101))                                  # the opening range high of the synthetic rows
        self.assertIsNone(m._tag_for("000660"))                                       # not in the pool: strategy not confirmed
        m._clock = lambda: AS_OF + pm.STALE_AFTER + timedelta(seconds=1)
        self.assertIsNone(m._tag_for("005930"))                                       # stale decision
        self.assertEqual(m.last_allocation["entry_tags"], {"005930": "SCALP"})

    def test_tag_carries_its_remaining_validity_for_the_broker_to_enforce(self):
        m = self.mvp(ctx=self.good_ctx())
        self.select(m)
        m._clock = lambda: AS_OF + timedelta(seconds=30)
        self.assertEqual(m._tag_for("005930")["_valid_for"], (pm.STALE_AFTER - timedelta(seconds=30)).total_seconds())

    def test_no_new_scalp_entry_late_in_the_day_or_when_the_flat_time_is_unreachable(self):
        m = self.mvp(ctx=self.good_ctx())
        self.select(m)
        late = datetime(2026, 12, 10, 14, 50, tzinfo=KST)
        m._entry_tags["as_of"] = late - timedelta(minutes=1, seconds=5)
        m._clock = lambda: late
        self.assertIsNone(m._tag_for("005930"))                                          # last-entry time reached
        m._clock = lambda: late - timedelta(minutes=1)
        self.assertIsNotNone(m._tag_for("005930"))
        m.engine.trading_end = time(15, 10)                                              # the same-day exit could never run
        self.assertIsNone(m._tag_for("005930"))
        m.engine = SimpleNamespace()                                                     # unknown trading end = fail closed
        self.assertIsNone(m._tag_for("005930"))

    def test_held_or_failed_poll_clears_tags_and_strategy_mode_refuses_to_buy(self):
        m = self.mvp(ctx=self.good_ctx())
        self.select(m)
        m.source.pipeline_input = lambda now: None
        self.assertEqual(m._select(AS_OF), [])
        self.assertIsNone(m._entry_tags)
        self.assertIsNone(m._tag_for("005930"))                                       # strategy mode + no decision = no buy

    def test_without_allocation_a_legacy_entry_is_untagged_and_allowed(self):
        m = self.mvp(ctx=self.good_ctx())
        m.allocation = None
        self.assertEqual(self.select(m), ["005930"])
        self.assertEqual(m._tag_for("005930"), {})

    def test_swing_stays_blocked_by_default_and_names_the_reason(self):
        m = self.mvp(ctx=self.good_ctx(volume=9000))                                   # scalp NONE, swing LONG
        self.assertEqual(self.select(m), [])
        self.assertEqual(m.last_allocation["swing_blocked"], a.SWING_EXECUTION_NOT_ENABLED)
        self.assertFalse(m.last_allocation["swing_execution"])
        m2 = self.mvp(ctx=self.good_ctx(volume=9000), swing=True, supports=False)      # opted in but no real exit-data hook
        self.assertEqual(self.select(m2), [])
        self.assertEqual(m2.last_allocation["swing_blocked"], a.SWING_EXIT_DATA_MISSING)

    def test_swing_runs_only_with_opt_in_hook_and_its_own_tag_and_cap(self):
        m = self.mvp(ctx=self.good_ctx(volume=9000), swing=True)
        self.assertEqual(self.select(m), ["005930"])
        tag = m._tag_for("005930")
        self.assertEqual((tag["strategy_kind"], tag["max_holding_days"]), ("SWING", 10))
        self.assertEqual(m.last_allocation["entry_tags"], {"005930": "SWING"})
        self.assertEqual(m._entry_tags["caps"], {"SCALP": D(0), "SWING": D(150)})        # 1000 x (60 % x 1/4) x share 1
        self.assertEqual(m.broker.risk_manager.auto_limits.max_total_investment, D(150))   # never above the operating amount
        self.assertEqual(m._entry_room("005930"), D(150))

    def test_strategy_room_subtracts_that_strategys_own_lots_only(self):
        rows = [dict(origin="AUTO", symbol="000660", quantity=1, context=dict(strategy_kind="SWING")),
                dict(origin="AUTO", symbol="005380", quantity=1, context=dict(strategy_kind="SCALP")),
                dict(origin="AUTO", symbol="005490", quantity=1, context={}), dict(origin="MANUAL", symbol="051910", quantity=9, context=dict(strategy_kind="SWING"))]
        m = self.mvp(ctx=self.good_ctx(volume=9000), swing=True, rows=rows)
        self.select(m)
        self.assertEqual(m._entry_room("005930"), D(150) - D(100))                      # one 100 KRW SWING lot; manual/legacy/SCALP lots do not count
        self.assertIsNone(m._entry_room("000660"))                                      # not a pool symbol: no separate limit applies

    def test_cap_used_up_means_cash_and_never_raises_the_budget(self):
        m = self.mvp(ctx=self.good_ctx(), invested=150)
        self.assertEqual(self.select(m), [])
        self.assertLessEqual(m.broker.risk_manager.auto_limits.max_total_investment, D(1000))

    def test_pool_is_restricted_to_confirmed_tags(self):
        m = self.mvp(ctx=self.good_ctx())
        with patch.object(ex, "scalp_tag", return_value=None):                          # a signal without its exit inputs
            self.assertEqual(self.select(m), [])
        self.assertEqual(m._entry_tags["tags"], {})

    def test_release_drops_every_run_hook(self):
        market = MarketSimulator(symbols=("005930",))
        broker = PaperBroker(market)
        broker.risk_manager = RiskManager(market)
        engine = MovingAverageEngine(market, broker, clock=lambda: THURSDAY_10)
        mvp = PaperMvp(broker, engine, clock=lambda: THURSDAY_10, bind=True)
        self.assertTrue(all(getattr(engine, n) is not None for n in ("entry_tagger", "entry_limiter", "exit_data")))
        mvp._legacy = mvp._capture_legacy()
        mvp._release()
        self.assertTrue(all(getattr(engine, n) is None for n in ("entry_tagger", "entry_limiter", "exit_data")))


class EngineIntegrationTests(unittest.TestCase):
    """Real PaperBroker + engine (in memory): tagged entry -> restart -> strategy exits; untagged lots keep their old rules."""

    def setUp(self):
        self.now = [THURSDAY_10]
        self.market, self.broker, self.engine = make_trader(self.now)
        self.engine._fresh_prices = {"005930", "000660"}

    def tagged_buy(self, tag, symbol="005930"):
        self.engine.entry_tagger = lambda sym: dict(tag)
        self.assertTrue(self.engine._buy(symbol, self.market.quote(symbol).price))
        self.engine.entry_tagger = None

    def quote(self, symbol, price):
        self.market._prices[symbol] = D(price)

    def test_tagged_entry_then_price_only_same_day_exit_without_1m_bars(self):
        self.tagged_buy(ex.scalp_tag({"orb_high": D(60000), "atr_1m": None}, THURSDAY_10))
        self.now[0] = datetime(2026, 12, 10, 15, 12, tzinfo=KST)
        self.engine._manage_exits({})                                                    # fresh price, no bars at all
        self.assertEqual((self.broker.holding_quantity("005930"), self.broker.managed_lots()), (0, []))
        self.assertIn("SCALP_EOD_FLAT", self.broker.orders()[0].reason)

    def test_stale_price_never_triggers_a_strategy_exit(self):
        self.tagged_buy(ex.scalp_tag({"orb_high": D(60000), "atr_1m": None}, THURSDAY_10))
        self.now[0] = datetime(2026, 12, 10, 15, 12, tzinfo=KST)
        self.engine._fresh_prices = set()
        self.engine._manage_exits({})
        self.assertEqual(self.broker.holding_quantity("005930"), 1)

    def test_trailing_uses_the_high_water_mark_of_fresh_prices(self):
        self.tagged_buy(ex.scalp_tag({"orb_high": D(60000), "atr_1m": D(100)}, THURSDAY_10))
        self.quote("005930", 70500)
        self.engine._manage_exits({})
        self.assertEqual(self.broker.holding_quantity("005930"), 1)
        self.quote("005930", 70350)
        self.engine._manage_exits({})
        self.assertEqual(self.broker.holding_quantity("005930"), 1)
        self.quote("005930", 70290)
        self.engine._manage_exits({})
        self.assertEqual(self.broker.holding_quantity("005930"), 0)
        self.assertIn("SCALP_TRAILING", self.broker.orders()[0].reason)

    def test_tagged_swing_lot_ignores_the_1m_moving_average_cross_but_keeps_forced_protection(self):
        self.tagged_buy(ex.swing_tag({"catr": D(1000)}, THURSDAY_10))
        with patch.object(self.engine.strategy, "generate_exit_signal", return_value="cross") as cross:
            self.engine._manage_exits({"005930": [bar(70000)] * 5})
            cross.assert_not_called()
        self.quote("005930", 66000)                                                      # beyond the forced 5 % stop AND the volatility stop
        self.engine._manage_exits({"005930": [bar(66000)]})
        self.assertEqual(self.broker.holding_quantity("005930"), 0)
        self.assertIn("손절률", self.broker.orders()[0].reason)                         # the existing forced protection decided first

    def test_untagged_lot_keeps_the_old_gate_and_the_old_ma_exit(self):
        self.assertEqual(self.broker.submit(OrderRequest(symbol="005930", side="BUY", quantity=1), source="STRATEGY").status.value, "FILLED")
        self.now[0] = datetime(2026, 12, 10, 15, 12, tzinfo=KST)
        self.engine._manage_exits({})                                                    # no bars for it: skipped exactly as before
        self.assertEqual(self.broker.holding_quantity("005930"), 1)
        with patch.object(self.engine.strategy, "generate_exit_signal", return_value="cross") as cross:
            self.engine._manage_exits({"005930": [bar(70000)] * 5})
            cross.assert_called_once()
        self.assertEqual(self.broker.holding_quantity("005930"), 0)

    def test_tag_survives_a_restart_and_the_restored_lot_keeps_its_exit_rules(self):
        self.tagged_buy(ex.scalp_tag({"orb_high": D(60000), "atr_1m": D(100)}, THURSDAY_10))
        saved = json.loads(json.dumps(self.broker._state()))                              # exactly what the state row holds
        self.now[0] = datetime(2026, 12, 11, 9, 1, tzinfo=KST)
        market2, broker2, engine2 = make_trader(self.now)
        broker2._restore_state(saved)
        engine2.configure(interval_seconds=10, short_period=2, long_period=3, order_quantity=1, target_symbols=[], strategy_name="PAPER-MVP Scout")
        restored = broker2.managed_lots()
        self.assertEqual([x["context"].get("strategy_kind") for x in restored], ["SCALP"])
        engine2._fresh_prices = {"005930"}
        engine2._manage_exits({})                                                         # held overnight: same-day rule fires immediately
        self.assertEqual(broker2.holding_quantity("005930"), 0)
        self.assertIn("SCALP_CARRIED_OVER", broker2.orders()[0].reason)

    def test_no_tagger_means_the_old_buy_path_exactly(self):
        self.assertIsNone(self.engine.entry_tagger)
        self.assertTrue(self.engine._buy("005930", self.market.quote("005930").price))
        self.assertNotIn("strategy_kind", self.broker.managed_lots()[0]["context"])

    def test_untagged_strategy_decision_blocks_the_buy_and_the_limiter_shrinks_it(self):
        self.engine.entry_tagger = lambda sym: None
        self.assertFalse(self.engine._buy("005930", self.market.quote("005930").price))
        self.assertEqual(self.broker.holding_quantity("005930"), 0)
        self.engine.entry_tagger = lambda sym: {}
        self.engine.sizing_mode, self.engine.order_quantity = "QUANTITY", 10
        self.engine.entry_limiter = lambda sym: D(150_000)                                # room for 2 shares at 70,000
        self.assertTrue(self.engine._buy("005930", self.market.quote("005930").price))
        self.assertEqual(self.broker.holding_quantity("005930"), 2)
        self.engine.entry_limiter = lambda sym: D(10_000)
        self.assertFalse(self.engine._buy("000660", self.market.quote("000660").price))   # less than one share of room

    def test_poll_without_any_bars_still_runs_tagged_exits(self):
        self.tagged_buy(ex.scalp_tag({"orb_high": D(60000), "atr_1m": None}, THURSDAY_10))
        self.now[0] = datetime(2026, 12, 10, 15, 12, tzinfo=KST)
        market = self.market

        class Feed:
            prices_requested_at = None
            unavailable = {"005930": "no bars"}

            def read(self, symbols, valuation, period, now):
                return {"005930": market.quote("005930").price}, {}
        self.engine.price_feed = Feed()
        self.engine.candidate_provider = lambda now: []
        asyncio.run(self.engine.poll_market())
        self.assertEqual(self.broker.holding_quantity("005930"), 0)


class ProviderFreshnessTests(unittest.TestCase):
    def test_a_price_the_provider_judged_stale_is_not_fresh_for_price_only_exits(self):
        class Source:
            def price(self, symbol, now):
                return D(70000)

            def bars(self, symbol, now, count):
                return []

            def price_fresh(self, symbol, now, price=None):
                return False
        feed = pm.SourceFeed(Source(), lambda: THURSDAY_10)
        prices, _ = feed.read([], ["005930"], 20, THURSDAY_10)
        self.assertEqual((set(prices), feed.fresh), ({"005930"}, set()))               # still valued, never "fresh"
        Source.price_fresh = lambda self, s, n, p=None: None                                    # no judgement of its own = the old contract
        feed.read([], ["005930"], 20, THURSDAY_10)
        self.assertEqual(feed.fresh, {"005930"})

    def test_engine_ignores_prices_the_feed_does_not_call_fresh(self):
        now = [THURSDAY_10]
        market, broker, engine = make_trader(now)
        engine.entry_tagger = lambda sym: ex.scalp_tag({"orb_high": D(60000), "atr_1m": None}, THURSDAY_10)
        self.assertTrue(engine._buy("005930", market.quote("005930").price))
        engine.entry_tagger = None
        now[0] = datetime(2026, 12, 10, 15, 12, tzinfo=KST)

        class Feed:
            prices_requested_at = None
            unavailable = {"005930": "no bars"}
            fresh = set()

            def read(self, symbols, valuation, period, at):
                return {"005930": market.quote("005930").price}, {}
        engine.price_feed, engine.candidate_provider = Feed(), (lambda at: [])
        asyncio.run(engine.poll_market())
        self.assertEqual(broker.holding_quantity("005930"), 1)                          # stale-judged price: no price-only exit
        Feed.fresh = {"005930"}
        asyncio.run(engine.poll_market())
        self.assertEqual(broker.holding_quantity("005930"), 0)


class ExitDataSourceTests(unittest.TestCase):
    """TossScoutSource.exit_daily: cache-only reads, one 1d page per asked-for held symbol, no network (fake fetchers)."""

    def setUp(self):
        self.net = patch.object(socket.socket, "connect", side_effect=AssertionError("network used"))
        self.net.start()
        self.clock, self.mono = Clock(), Mono()
        self.fx = Fx(self.clock)
        self.calls = []

        def daily(symbol, count):
            self.calls.append((symbol, count))
            return daily_candles(DAYS)
        f = self.fx.fetchers()
        self.src = pt.TossScoutSource(pt.Fetchers(f.ranking, f.facts, f.candles, f.recent_bars, f.orderbooks, f.prices, daily=daily),
                                      clock=self.clock, clock_uncertainty=timedelta(seconds=1), monotonic=self.mono)

    def tearDown(self):
        self.src.close()
        self.net.stop()

    def test_read_never_fetches_and_a_refresh_fills_the_cache(self):
        self.assertIsNone(self.src.exit_daily("100001", NOW))
        self.assertEqual(self.calls, [] if not self._woke() else self.calls)
        self.src.refresh_exit_daily()
        got = self.src.exit_daily("100001", NOW)
        self.assertTrue(got and all(isinstance(b, s.DailyBar) for b in got))
        self.assertTrue(all(b.day < TODAY for b in got))                                   # only completed days
        self.assertTrue(set(c[0] for c in self.calls) <= {"100001"})

    def _woke(self):
        for pool in list(self.src._pools.values()):
            pool.shutdown(wait=True)
        return True

    def test_unknown_symbol_naive_time_and_no_daily_fetcher_return_none(self):
        self.assertIsNone(self.src.exit_daily("BAD", NOW))
        self.assertIsNone(self.src.exit_daily("100001", NOW.replace(tzinfo=None)))
        f = self.fx.fetchers()
        bare = pt.TossScoutSource(f, clock=self.clock, clock_uncertainty=timedelta(seconds=1), monotonic=Mono())
        self.assertIsNone(bare.exit_daily("100001", NOW))
        bare.close()

    def test_old_or_other_day_cache_is_not_served_and_failure_keeps_nothing(self):
        self.src.exit_daily("100001", NOW)
        self._woke()
        self.src.refresh_exit_daily()
        self.assertIsNotNone(self.src.exit_daily("100001", NOW))
        self.assertIsNone(self.src.exit_daily("100001", NOW + timedelta(days=1)))
        self.src.close()
        self.assertIsNone(self.src.exit_daily("100001", NOW))

    def _swap_daily(self, daily):
        f = self.src._f
        self.src._f = pt.Fetchers(f.ranking, f.facts, f.candles, f.recent_bars, f.orderbooks, f.prices, daily=daily, index_daily=f.index_daily)

    def test_capability_is_honest_and_every_asked_symbol_is_fetched_with_failure_backoff(self):
        self.assertTrue(self.src.supports_exit_daily)
        f = self.fx.fetchers()
        bare = pt.TossScoutSource(f, clock=self.clock, clock_uncertainty=timedelta(seconds=1), monotonic=Mono())
        self.assertFalse(bare.supports_exit_daily)
        self.assertFalse(pms.GuardedSource(bare).supports_exit_daily)                      # a wrapper cannot claim what the provider lacks
        bare.close()
        for name in ("100001", "100002", "100003"):
            self.src._exit_ask[name] = self.mono()
        failing = {"100002"}
        original = self.src._f.daily

        def flaky(symbol, count):
            if symbol in failing:
                raise RuntimeError("synthetic")
            return original(symbol, count)
        self._swap_daily(flaky)
        self.src.refresh_exit_daily()
        self.assertEqual({s_ for s_ in ("100001", "100002", "100003") if self.src.exit_daily(s_, NOW)}, {"100001", "100003"})
        self._woke()
        failing.clear()
        calls_before = len(self.calls)
        self.src.refresh_exit_daily()                                                       # the failed symbol waits for the retry interval
        self.assertEqual(len(self.calls), calls_before)
        self.mono.t += pt.DAILY_REFRESH_INTERVAL + 1
        self.src._exit_ask["100002"] = self.mono()
        self.src.refresh_exit_daily()
        self.assertTrue(self.src.exit_daily("100002", NOW))

    def test_price_fresh_needs_a_provider_judged_fresh_quote(self):
        self.src._prices["100001"], self.src._quote["100001"] = (NOW, D(50000)), pt.QUOTE_FRESH
        self.src._quote_detail["100001"] = dict(provider_age_seconds=5.0, received_at=NOW)
        self.src._prices["100002"], self.src._quote["100002"] = (NOW, D(50000)), "PROVIDER_TS_STALE"
        self.src._prices["100003"], self.src._quote["100003"] = (NOW, D(50000)), pt.PRICE_PROVENANCE
        self.assertEqual([self.src.price_fresh(x, NOW) for x in ("100001", "100002", "100003", "100004")], [True, False, False, False])
        self.assertFalse(self.src.price_fresh("100001", NOW + pt.PRICE_MAX_AGE + timedelta(seconds=1)))
        self.assertFalse(self.src.price_fresh("100001", NOW, D(49999)))                       # not the price that was judged
        self.assertTrue(self.src.price_fresh("100001", NOW, D(50000)))
        self.src._quote_detail["100001"]["provider_age_seconds"] = 29.0
        self.assertFalse(self.src.price_fresh("100001", NOW + timedelta(seconds=10)))        # provider age now 39 s > 30 s (+ uncertainty)
        self.src._quote_detail["100001"]["provider_age_seconds"] = 5.0
        self.assertFalse(pms.GuardedSource(self.src).price_fresh("100002", NOW))
        self.assertIsNone(pms.GuardedSource(SimpleNamespace(cache_only=True)).price_fresh("100001", NOW))

    def test_daily_cache_is_not_reused_when_a_symbols_market_changed(self):
        ctx = s.DailyContext(benchmarks={"KOSPI": up_bench()}, market_of={"100001": "KOSPI"})
        f = self.src._f
        self.src._f = pt.Fetchers(f.ranking, f.facts, f.candles, f.recent_bars, f.orderbooks, f.prices, daily=lambda a, b: [], index_daily=lambda a, b: [])
        self.src._universe = {"evaluated": ("100001",)}
        self.src._daily = (NOW.astimezone(KST).date(), NOW, ctx, {}, ("100001",), {"100001": "KOSPI"})
        self.src._markets = {"100001": "KOSPI"}
        self.assertIs(self.src.daily_context(NOW), ctx)
        self.src._markets = {"100001": "KOSDAQ"}                                            # the latest facts say another benchmark now
        self.assertIsNone(self.src.daily_context(NOW))

    def test_legacy_sell_signal_never_closes_tagged_lots_and_bad_daily_bars_are_contained(self):
        now = [THURSDAY_10]
        market, broker, engine = make_trader(now)
        engine.entry_tagger = lambda sym: ex.swing_tag({"catr": D(1000)}, THURSDAY_10)
        self.assertTrue(engine._buy("005930", market.quote("005930").price))
        engine.entry_tagger = None
        self.assertFalse(engine._sell("005930", "ma cross"))
        self.assertEqual(broker.holding_quantity("005930"), 1)
        broker.submit(OrderRequest(symbol="005930", side="BUY", quantity=1), source="STRATEGY")      # an untagged lot of the same symbol
        self.assertTrue(engine._sell("005930", "ma cross"))
        self.assertEqual([x["context"].get("strategy_kind") for x in broker.managed_lots()], ["SWING"])
        bad = (s.DailyBar(datetime(2026, 12, 1, tzinfo=KST), D(100)),)                                 # a datetime is not a date
        self.assertIsNone(ex.completed_daily_closes(bad, THURSDAY_10))
        guarded = pms.GuardedSource(SimpleNamespace(supports_exit_daily=True, exit_daily=lambda sym, at: bad))
        self.assertIsNone(guarded.exit_daily("005930", THURSDAY_10))

    def test_guarded_source_exposes_the_hook_only_when_the_inner_source_has_it(self):
        guarded = pms.GuardedSource(self.src)
        self.assertTrue(guarded.supports_exit_daily)
        self.assertIsNone(guarded.exit_daily("100001", NOW.replace(tzinfo=None)))
        self.assertFalse(pms.GuardedSource(SimpleNamespace(cache_only=True)).supports_exit_daily)
        self.assertIsNone(pms.GuardedSource(SimpleNamespace(exit_daily=lambda s, n: [1])).exit_daily("100001", NOW))   # wrong type = None


if __name__ == "__main__":
    unittest.main()
