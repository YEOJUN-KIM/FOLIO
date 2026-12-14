"""FOLIO-BASELINE-04 tests: DB-free, no network, no real DB. Per-strategy (scalp / swing) entry pools and the opportunity-count
allocation formula; the Scout -> allocation -> candidate path with a stubbed broker; the stored-history reader through a MOCK query."""
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch

from auto_trader import paper_mvp as pm
from auto_trader import paper_mvp_allocation as a
from auto_trader import paper_mvp_daily as daily
from auto_trader import paper_mvp_signals as s
from auto_trader import paper_mvp_toss as toss
from auto_trader.paper_mvp import MvpSettings, PaperMvp
from auto_trader.risk import AutoLimits
from tests.test_paper_mvp_signals import AS_OF, UNC, day_rows, bars

CFG = a.AllocationExperiment(D(60), 4, False)
CFG_REQ = a.AllocationExperiment(D(60), 4, True)


def sig(scalp, swing, **kw):
    return a.AllocationSignals(candidates=4, checked=10, scalp_symbols=tuple(scalp), swing_symbols=tuple(swing), **kw)


class FormulaTests(unittest.TestCase):
    def test_swing_share_stays_cash_and_is_not_given_to_scalp(self):
        d = a.decide(CFG, sig("AB", "CD", market="UP"))
        self.assertTrue(d.entry)
        self.assertEqual((d.plan_fraction, d.scalp, d.swing, d.invest_fraction), (D("0.6"), D("0.5"), D("0.5"), D("0.3")))
        self.assertEqual((d.scalp_symbols, d.swing_symbols, d.swing_blocked), (("A", "B"), (), a.SWING_EXIT_NOT_DISTINGUISHED))
        self.assertIn("SWING_EXECUTION_BLOCKED:SWING_EXIT_NOT_DISTINGUISHED", d.reasons)

    def test_same_symbol_is_allocated_once_to_scalp(self):
        d = a.decide(CFG, sig(["A", "B"], ["B", "C"], market="UP"))
        self.assertEqual((d.scalp, d.swing), (D(2) / 3, D(1) / 3))
        self.assertEqual(d.plan_fraction, D("0.6") * 3 / 4)
        self.assertEqual(d.scalp_symbols, ("A", "B"))

    def test_swing_only_or_nothing_is_cash(self):
        for scalp, swing, why in (([], ["C", "D"], "NO_EXECUTABLE_OPPORTUNITY"), ([], [], "NO_STRATEGY_OPPORTUNITY")):
            d = a.decide(CFG, sig(scalp, swing, market="UP"))
            self.assertFalse(d.entry, why)
            self.assertEqual((d.invest_fraction, d.scalp_symbols, d.swing_symbols), (0, (), ()))
            self.assertIn(why, d.reasons)

    def test_swing_executable_only_when_a_caller_declares_it(self):
        d = a.decide(CFG, sig("A", "BC", market="UP"), swing_executable=True)
        self.assertEqual((d.invest_fraction, d.swing_symbols, d.swing_blocked), (D("0.45"), ("B", "C"), None))

    def test_market_gates_still_apply_before_strategy_pools(self):
        self.assertIn("MARKET_DOWN", a.decide(CFG, sig("AB", "", market="DOWN")).reasons)
        self.assertIn("MARKET_SIGNAL_NOT_CONNECTED", a.decide(CFG_REQ, sig("AB", "")).reasons)
        self.assertTrue(a.decide(CFG_REQ, sig("AB", "", market="UP")).entry)

    def test_unavailable_market_is_cash_in_strategy_mode_even_if_not_required(self):
        self.assertIn("MARKET_SIGNAL_UNAVAILABLE", a.decide(CFG, sig("AB", "")).reasons)
        self.assertFalse(a.decide(CFG, sig("AB", "")).entry)

    def test_cap_is_never_above_budget_and_never_negative(self):
        for n in (1, 4, 40):
            d = a.decide(a.AllocationExperiment(D(100), 4, False), sig([str(i) for i in range(n)], [], market="UP"))
            self.assertLessEqual(a.capped_limit(D(1000), d), D(1000))
        self.assertEqual(a.capped_limit(D(1000), a.decide(CFG, sig("", "", market="UP"))), 0)

    def test_old_path_is_unchanged_without_pools(self):
        d = a.decide(CFG, a.AllocationSignals(candidates=2, checked=10))
        self.assertEqual((d.invest_fraction, d.scalp_symbols), (D("0.30"), None))


class EntrySymbolTests(unittest.TestCase):
    def test_only_long_and_not_held(self):
        L, N, U = s.Signal(s.LONG), s.Signal(s.NONE), s.Signal(s.UNAVAILABLE)
        rep = s.SignalReport(L, U, {"A": L, "B": L, "C": U, "D": N}, {"A": N, "B": L, "C": L, "D": U}, "UP", None, None)
        scalp, swing, why = s.entry_symbols(rep, held={"B"})
        self.assertEqual((scalp, swing), (("A",), ("C",)))
        self.assertEqual((why["B"], why["D"]), ("ALREADY_HELD", "SCALP_NONE/SWING_UNAVAILABLE"))


def up_bench():
    return bars([100 + i * 0.1 + (0.2 if i % 2 else 0) for i in range(200)], date(2026, 5, 1))


def swing_stock():
    return bars([100 + i for i in range(195)] + [290, 289, 288, 287, 286], date(2026, 5, 1))


class SelectTests(unittest.TestCase):
    """Scout -> (signals) -> allocation -> candidate list, with a stub broker/source; Scout itself is stubbed (its own tests exist)."""

    def mvp(self, symbols=("005930",), held=(), ctx=None, invested=0, cfg=CFG_REQ):
        m = PaperMvp.__new__(PaperMvp)
        pos = [SimpleNamespace(symbol=h) for h in held]
        rm = SimpleNamespace(auto_limits=AutoLimits(D(1000)))
        m.broker = SimpleNamespace(risk_manager=rm, risk_value=lambda: D(invested), account=lambda: SimpleNamespace(
            cash=D(10**6), total_asset=D(10**6), positions=pos), risk_holdings=lambda: {}, risk_symbols=lambda: [],
            risk_symbol_value=lambda x: D(0))
        self.upserts = []
        m.engine = SimpleNamespace(candidate_message="", market=SimpleNamespace(
            quote=lambda x: None, upsert_stock=lambda *k: self.upserts.append(k[0].symbol)))
        data = SimpleNamespace(as_of=AS_OF, snapshot=None, candle_rows=tuple(r for sym in symbols for r in day_rows(sym)),
                               orderbooks=tuple(SimpleNamespace(symbol=sym, status="OK", spread_pct=D("0.2")) for sym in symbols),
                               instruments=(), clock_uncertainty=UNC, collection_universe=None)
        m.source = SimpleNamespace(pipeline_input=lambda now: data, price=lambda sym, now: D(100), name=lambda sym: sym,
                                   daily_context=(lambda now: ctx) if ctx else None)
        m.logs, m.allocation, m.last_allocation, m.signal_params, m.last_pipeline = [], cfg, None, s.BASELINE_V1, None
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

    def good_ctx(self, symbols=("005930",)):
        return s.DailyContext(benchmarks={"KOSPI": up_bench()}, market_of={x: "KOSPI" for x in symbols},
                              stocks={x: swing_stock() for x in symbols}, volume_history={x: [D(4000)] * 14 for x in symbols})

    def test_scalp_symbol_is_entered_with_a_cap_below_the_budget_and_swing_share_is_cash(self):
        m = self.mvp(ctx=self.good_ctx())
        self.assertEqual(self.select(m), ["005930"])
        la = m.last_allocation
        self.assertEqual(la["entry_symbols"], dict(scalp=["005930"], swing=[]))
        self.assertEqual(la["swing_blocked"], a.SWING_EXECUTION_NOT_ENABLED)
        # LONG for scalp AND swing -> allocated once (scalp); plan = 60% * 1/4 = 15% of 1000 = 150, all of it the scalp share (n=1)
        self.assertEqual(m.broker.risk_manager.auto_limits.max_total_investment, D(150))
        self.assertFalse(la["real_data_verified"])

    def test_swing_only_symbol_is_never_entered(self):
        c = self.good_ctx()
        ctx = s.DailyContext(c.benchmarks, c.stocks, c.market_of, {"005930": [D(9000)] * 14})   # relative volume low -> scalp NONE
        m = self.mvp(ctx=ctx)
        self.assertEqual(self.select(m), [])
        self.assertEqual(m.broker.risk_manager.auto_limits.max_total_investment, 0)
        self.assertIn("NO_EXECUTABLE_OPPORTUNITY", m.last_allocation["reasons"])
        self.assertEqual(self.upserts, [])

    def test_uncertain_scalp_is_no_entry_even_when_scout_passed(self):
        m = self.mvp(ctx=s.DailyContext(benchmarks={"KOSPI": up_bench()}, market_of={"005930": "KOSPI"}))   # no volume history
        self.assertEqual(self.select(m), [])
        self.assertEqual(m.broker.risk_manager.auto_limits.max_total_investment, 0)

    def test_no_daily_context_at_all_is_cash(self):
        self.assertEqual(self.select(self.mvp(ctx=None)), [])

    def test_held_symbol_is_not_allocated_or_ordered_again_automatic_or_manual(self):
        two = ("005930", "000660")
        m = self.mvp(symbols=two, held=("005930",), ctx=self.good_ctx(two))
        self.assertEqual(self.select(m), ["000660"])
        self.assertEqual(m.last_allocation["entry_symbols"]["scalp"], ["000660"])      # a held symbol is not counted as an opportunity
        self.assertEqual(self.select(self.mvp(held=("005930",), ctx=self.good_ctx())), [])

    def test_signal_layer_failure_is_cash_not_scout_pool(self):
        m = self.mvp(ctx=self.good_ctx())
        with patch.object(s, "evaluate", side_effect=RuntimeError("x")), self.assertLogs("auto_trader.paper_mvp", "ERROR"):
            self.assertEqual(self.select(m), [])
        self.assertEqual(m.broker.risk_manager.auto_limits.max_total_investment, 0)

    def test_cap_already_used_is_cash_and_budget_is_never_raised(self):
        m = self.mvp(ctx=self.good_ctx(), invested=150)
        self.assertEqual(self.select(m), [])
        self.assertLessEqual(m.broker.risk_manager.auto_limits.max_total_investment, D(1000))

    def test_declining_market_is_cash(self):
        down = bars([200 - i * 0.3 for i in range(200)], date(2026, 5, 1))
        ctx = s.DailyContext(benchmarks={"KOSPI": down}, market_of={"005930": "KOSPI"}, volume_history={"005930": [D(4000)] * 14})
        m = self.mvp(ctx=ctx)
        self.assertEqual(self.select(m), [])
        self.assertIn("MARKET_DOWN", m.last_allocation["reasons"])

    def test_held_poll_clears_previous_pool_and_decision(self):
        m = self.mvp(ctx=self.good_ctx())
        self.assertEqual(self.select(m), ["005930"])
        m.source.pipeline_input = lambda now: None
        self.assertEqual(m._select(AS_OF), [])
        self.assertEqual((m._entry_symbols, m.last_allocation), (None, None))

    def test_allocation_off_means_scout_pool_as_before(self):
        m = self.mvp(ctx=self.good_ctx())
        m.allocation = None
        self.assertEqual(self.select(m), ["005930"])
        self.assertIsNone(m._entry_symbols)


class MockRepositoryLinkTests(unittest.TestCase):
    """The stored 1m reader -> volume history -> DailyContext -> scalp signal, through an injected MOCK query (no DB is opened)."""

    def stored(self, sessions, volume=800):
        rows, d = [], AS_OF.date()
        while len({r["event_at"].date() for r in rows}) < sessions:
            d -= timedelta(days=1)
            if d.weekday() < 5:
                for m in range(5):
                    ev = datetime(d.year, d.month, d.day, 9, m, tzinfo=s.KST)
                    rows.append({"symbol": "005930", "event_at": ev, "available_at": ev + timedelta(minutes=1, seconds=2),
                                 "collected_at": ev + timedelta(minutes=2), "volume": D(volume)})
        return rows

    def signal(self, rows):
        calls = []
        read = toss.stored_history_reader(lambda sql, params: calls.append(sql) or list(rows))
        hist = daily.volume_history(read("005930", AS_OF), "005930", AS_OF)
        ctx = s.DailyContext(volume_history={} if hist is None else {"005930": hist})
        return s.scalp_signal("005930", day_rows(), SimpleNamespace(status="OK", spread_pct=D("0.2")), AS_OF, UNC, ctx), calls

    def test_enough_stored_sessions_gives_a_real_scalp_signal_with_one_select(self):
        out, calls = self.signal(self.stored(14))
        self.assertEqual(out.state, s.LONG)                       # 5 opening bars total 5000 vs 14-day mean 4000
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].lstrip().startswith("SELECT"))

    def test_too_few_stored_sessions_is_unavailable_not_a_guess(self):
        out, _ = self.signal(self.stored(13))
        self.assertEqual(out.state, s.UNAVAILABLE)


if __name__ == "__main__":
    unittest.main()
