"""FOLIO-STRATEGY-BASELINE-V1 tests: DB-free, no network, pure functions + the allocation hook (stubbed broker)."""
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

from auto_trader import paper_mvp_allocation as a
from auto_trader import paper_mvp_signals as s
from auto_trader.paper_mvp import MvpSettings, PaperMvp
from auto_trader.risk import AutoLimits

KST = s.KST
UNC = timedelta(seconds=1)
P = s.BASELINE_V1
AS_OF = datetime(2026, 12, 10, 9, 8, tzinfo=KST)
BOOK = SimpleNamespace(symbol="005930", status="OK", spread_pct=D("0.2"))
DAILY_AS = datetime(2026, 12, 10, 10, 0, tzinfo=KST)


def row(sym, minute, o, h, l, c, v):
    ev = datetime(2026, 12, 10, 9, minute, tzinfo=KST)
    return dict(symbol=sym, event_at=ev, available_at=ev + timedelta(minutes=1, seconds=2), open_price=D(o), high_price=D(h),
                low_price=D(l), close_price=D(c), volume=D(v))


def day_rows(sym="005930", last_close="105"):
    return [row(sym, m, 100, 101, 99, 100, 1000) for m in range(5)] + [row(sym, 5, 100, 106, 100, last_close, 3000)]


def bars(closes, start):
    return [s.DailyBar(start + timedelta(days=i), D(str(c))) for i, c in enumerate(closes)]


class OffTests(unittest.TestCase):
    def test_off_by_default(self):
        self.assertIsNone(s.from_environment({}))
        self.assertIsNone(s.from_environment({"FOLIO_MVP_SIGNALS": "ON"}))
        self.assertIs(s.from_environment({"FOLIO_MVP_SIGNALS": "BASELINE_V1"}), P)
        self.assertIsNone(PaperMvp.signal_params)


class ScalpTests(unittest.TestCase):
    def test_orb_vwap_spread_real_but_relvolume_unavailable(self):
        sig = s.scalp_signal("005930", day_rows(), BOOK, AS_OF, UNC)
        self.assertEqual((sig.state, sig.reasons), (s.UNAVAILABLE, ("REL_VOLUME_UNAVAILABLE",)))
        comp = sig.facts["components"]
        self.assertEqual((comp["orb"]["state"], comp["vwap"]["state"], comp["spread"]["state"]), (s.LONG,) * 3)

    def test_long_with_history(self):
        ctx = s.DailyContext(volume_history={"005930": [D(4000)] * 14})
        self.assertEqual(s.scalp_signal("005930", day_rows(), BOOK, AS_OF, UNC, ctx).state, s.LONG)

    def test_low_relative_volume_none(self):
        ctx = s.DailyContext(volume_history={"005930": [D(9000)] * 14})
        self.assertEqual(s.scalp_signal("005930", day_rows(), BOOK, AS_OF, UNC, ctx).state, s.NONE)

    def test_no_breakout(self):
        ctx = s.DailyContext(volume_history={"005930": [D(4000)] * 14})
        sig = s.scalp_signal("005930", day_rows(last_close="100"), BOOK, AS_OF, UNC, ctx)
        self.assertEqual(sig.state, s.NONE)
        self.assertIn("NO_BREAKOUT", sig.reasons)

    def test_no_lookahead_unfinished_and_late_bars(self):
        early = s.scalp_signal("005930", day_rows(), BOOK, datetime(2026, 12, 10, 9, 5, 30, tzinfo=KST), UNC)
        self.assertEqual(early.facts["components"]["orb"]["reasons"], ("OPENING_RANGE_STILL_FORMING",))
        late = day_rows()
        late[-1]["available_at"] = AS_OF + timedelta(seconds=5)       # received after as_of: ignored
        got = s.scalp_signal("005930", late, BOOK, AS_OF, UNC)
        self.assertEqual(got.facts["components"]["orb"]["reasons"], ("OPENING_RANGE_STILL_FORMING",))

    def test_clock_undeclared_and_missing_book_unavailable(self):
        self.assertEqual(s.scalp_signal("005930", day_rows(), BOOK, AS_OF, None).reasons, ("CLOCK_UNCERTAINTY_UNDECLARED",))
        self.assertIn("SPREAD_UNAVAILABLE", s.scalp_signal("005930", day_rows(), None, AS_OF, UNC).reasons)

    def test_incomplete_opening_range(self):
        rows = [r for r in day_rows() if r["event_at"].minute != 2]
        self.assertEqual(s.scalp_signal("005930", rows, BOOK, AS_OF, UNC).facts["components"]["orb"]["state"], s.UNAVAILABLE)

    def test_exact_turnover_basis(self):
        rows = [dict(r, turnover=r["close_price"] * r["volume"]) for r in day_rows()]
        vw = s.scalp_signal("005930", rows, BOOK, AS_OF, UNC).facts["components"]["vwap"]
        self.assertEqual(vw["state"], s.LONG)


class DailyTests(unittest.TestCase):
    def test_market_up_down_and_short_history(self):
        up = bars([100 + i * 0.1 + (0.2 if i % 2 else 0) for i in range(200)], date(2026, 5, 1))
        self.assertEqual(s.market_signal(up, DAILY_AS).facts["state"], "UP")
        down = bars([200 - i * 0.5 for i in range(200)], date(2026, 5, 1))
        self.assertEqual(s.market_signal(down, DAILY_AS).facts["state"], "DOWN")
        self.assertEqual(s.market_signal(up[:50], DAILY_AS).reasons, ("MARKET_HISTORY_SHORT",))
        self.assertEqual(s.market_signal(None, DAILY_AS).state, s.UNAVAILABLE)

    def test_today_bar_never_used(self):
        series = bars([100] * 199, date(2026, 5, 1)) + [s.DailyBar(DAILY_AS.date(), D(1))]
        self.assertEqual(s._closes(series, DAILY_AS)[-1], D(100))

    def test_bad_data_unavailable(self):
        dup = bars([100] * 200, date(2026, 5, 1)) + [s.DailyBar(date(2026, 5, 1), D(100))]
        self.assertEqual(s.market_signal(dup, DAILY_AS).reasons, ("MARKET_DATA_INVALID",))
        nan = bars([100] * 199, date(2026, 5, 1)) + [s.DailyBar(date(2026, 11, 20), D("nan"))]
        self.assertEqual(s.market_signal(nan, DAILY_AS).state, s.UNAVAILABLE)

    def test_swing_pullback_in_uptrend(self):
        stock = [100 + i for i in range(70)] + [165, 164, 163, 162, 161]
        bench = [100 + i * 0.1 for i in range(75)]
        ctx = s.DailyContext(benchmarks={"KOSPI": bars(bench, date(2026, 9, 1))}, stocks={"005930": bars(stock, date(2026, 9, 1))},
                             market_of={"005930": "KOSPI"})
        self.assertEqual(s.swing_signal("005930", ctx, DAILY_AS).state, s.LONG)
        chase = s.DailyContext(benchmarks=ctx.benchmarks, stocks={"005930": bars(stock[:70] + [170] * 5, date(2026, 9, 1))},
                               market_of=ctx.market_of)
        self.assertEqual(s.swing_signal("005930", chase, DAILY_AS).reasons, ("NO_PULLBACK",))

    def test_swing_unavailable_without_context(self):
        self.assertEqual(s.swing_signal("005930", s.DailyContext(), DAILY_AS).state, s.UNAVAILABLE)


class AggregateTests(unittest.TestCase):
    def test_nothing_connected_means_no_invented_signals(self):
        pi = SimpleNamespace(orderbooks=(BOOK,), candle_rows=tuple(day_rows()), clock_uncertainty=UNC)
        rep = s.evaluate(("005930",), pi, AS_OF, None)
        self.assertIsNone(rep.market_state)
        self.assertEqual((rep.scalp_score, rep.swing_score, rep.sector.state), (None, None, s.UNAVAILABLE))
        base = a.AllocationSignals(candidates=1, checked=4)
        out = s.to_allocation(base, rep)
        self.assertEqual((out.market, out.scalp_score, out.swing_score, out.scalp_symbols, out.swing_symbols), (None, None, None, (), ()))

    def test_scores_only_as_pair(self):
        rep = s.SignalReport(s.Signal(s.LONG), s.Signal(s.UNAVAILABLE), {}, {}, "UP", 1.0, None)
        out = s.to_allocation(a.AllocationSignals(candidates=1, checked=4), rep)
        self.assertEqual((out.market, out.scalp_score, out.swing_score), ("UP", None, None))


class HookTests(unittest.TestCase):
    CFG = a.AllocationExperiment(D("60"), 4, True)

    def mvp(self, params, hook=None):
        m = PaperMvp.__new__(PaperMvp)
        m.broker = SimpleNamespace(risk_manager=SimpleNamespace(auto_limits=AutoLimits(D(1000))), risk_value=lambda: D(0),
                                    account=lambda: SimpleNamespace(positions=[]))
        m.engine = SimpleNamespace(candidate_message="")
        m.logs, m.allocation, m.last_allocation, m.signal_params = [], self.CFG, None, params
        m.source = SimpleNamespace(daily_context=hook) if hook else SimpleNamespace()
        m._log = lambda kind, title, reason, **kw: m.logs.append((kind, kw.get("code")))
        return m

    def data(self):
        return SimpleNamespace(as_of=AS_OF, orderbooks=(BOOK,), candle_rows=tuple(day_rows()), clock_uncertainty=UNC)

    def result(self):
        return SimpleNamespace(passed=("005930",), symbols=("S",))

    def test_off_means_unchanged_behaviour(self):
        m = self.mvp(None)
        self.assertFalse(m._allocate(self.result(), MvpSettings(budget=1000), self.data()))   # require_market: still cash
        self.assertIsNone(m.last_allocation["signals"])

    def test_on_without_source_contract_stays_cash_and_reports_unavailable(self):
        m = self.mvp(P)
        self.assertFalse(m._allocate(self.result(), MvpSettings(budget=1000), self.data()))
        sig = m.last_allocation["signals"]
        self.assertEqual((sig["market"]["state"], sig["scalp"]["005930"]["state"], sig["swing"]["005930"]["state"]),
                         (None, s.UNAVAILABLE, s.UNAVAILABLE))
        self.assertFalse(sig["real_data_verified"])
        self.assertEqual(m.broker.risk_manager.auto_limits.max_total_investment, 0)

    def test_market_up_allows_only_a_lower_cap(self):
        up = bars([100 + i * 0.1 + (0.2 if i % 2 else 0) for i in range(200)], date(2026, 5, 1))
        ctx = s.DailyContext(benchmarks={"KOSPI": up}, market_of={"005930": "KOSPI"})
        m = self.mvp(P, hook=lambda now: ctx)
        # market UP but neither strategy has a LONG symbol (no volume history / no stock bars): nothing may be entered
        self.assertFalse(m._allocate(self.result(), MvpSettings(budget=1000), self.data()))
        self.assertEqual(m.broker.risk_manager.auto_limits.max_total_investment, 0)
        self.assertIn("NO_STRATEGY_OPPORTUNITY", m.last_allocation["reasons"])
        self.assertEqual(m.last_allocation["signals"]["market"]["state"], "UP")

    def test_failing_hook_is_unavailable_not_entry(self):
        def boom(now):
            raise RuntimeError("x")
        m = self.mvp(P, hook=boom)
        self.assertFalse(m._allocate(self.result(), MvpSettings(budget=1000), self.data()))


if __name__ == "__main__":
    unittest.main()
