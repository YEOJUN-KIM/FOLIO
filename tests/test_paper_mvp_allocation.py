"""FOLIO-AUTONOMY-02 tests: DB-free, no network. Pure allocation policy + its hook in PaperMvp._allocate (stubbed broker)."""
import unittest
from decimal import Decimal
from types import SimpleNamespace

from auto_trader import paper_mvp_allocation as a
from auto_trader.paper_mvp import MvpSettings, PaperMvp
from auto_trader.risk import AutoLimits

CFG = a.AllocationExperiment(Decimal("60"), 4, False)
CFG_REQ = a.AllocationExperiment(Decimal("60"), 4, True)
OK_ENV = {"FOLIO_MVP_ALLOCATION": "EXPERIMENT", "FOLIO_MVP_ALLOC_MAX_INVEST_PCT": "60", "FOLIO_MVP_ALLOC_FULL_CANDIDATES": "4"}


def sig(**kw):
    return a.AllocationSignals(**{"candidates": 2, "checked": 10, **kw})


class EnvTests(unittest.TestCase):
    def test_off_by_default_and_without_every_number(self):
        self.assertIsNone(a.from_environment({}))
        for key in OK_ENV:
            self.assertIsNone(a.from_environment({k: v for k, v in OK_ENV.items() if k != key}))
        for bad in ("0", "101", "nan", "x"):
            self.assertIsNone(a.from_environment({**OK_ENV, "FOLIO_MVP_ALLOC_MAX_INVEST_PCT": bad}))
        self.assertIsNone(a.from_environment({**OK_ENV, "FOLIO_MVP_ALLOC_FULL_CANDIDATES": "0"}))

    def test_valid_declaration_is_fail_closed_on_market(self):
        cfg = a.from_environment(OK_ENV)
        self.assertEqual((cfg.max_invest_pct, cfg.full_candidates, cfg.require_market_signal), (Decimal(60), 4, True))


class DecideTests(unittest.TestCase):
    def test_market_signal_missing_is_cash_when_required(self):
        d = a.decide(CFG_REQ, sig())
        self.assertFalse(d.entry)
        self.assertEqual(d.invest_fraction, 0)
        self.assertIn("MARKET_SIGNAL_NOT_CONNECTED", d.reasons)

    def test_down_market_and_missing_breadth_and_no_candidates_are_cash(self):
        self.assertIn("MARKET_DOWN", a.decide(CFG, sig(market="DOWN")).reasons)
        self.assertIn("BREADTH_UNAVAILABLE", a.decide(CFG, a.AllocationSignals()).reasons)
        self.assertIn("BREADTH_UNAVAILABLE", a.decide(CFG, sig(checked=0)).reasons)
        self.assertIn("NO_CANDIDATES", a.decide(CFG, sig(candidates=0)).reasons)

    def test_invest_fraction_scales_with_candidates_and_is_capped(self):
        self.assertEqual(a.decide(CFG, sig(candidates=2)).invest_fraction, Decimal("0.30"))
        self.assertEqual(a.decide(CFG, sig(candidates=4)).invest_fraction, Decimal("0.60"))
        self.assertEqual(a.decide(CFG, sig(candidates=40)).invest_fraction, Decimal("0.60"))

    def test_split_not_invented_without_signals(self):
        d = a.decide(CFG, sig())
        self.assertTrue(d.entry)
        self.assertIsNone(d.scalp)
        self.assertIsNone(d.swing)
        self.assertFalse(d.connected["scalp_swing"] or d.connected["market"])

    def test_split_follows_supplied_scores_and_bad_scores_are_cash(self):
        d = a.decide(CFG, sig(market="UP", scalp_score=0.25, swing_score=0.75))
        self.assertEqual((d.scalp, d.swing), (Decimal("0.25"), Decimal("0.75")))
        for bad in (dict(scalp_score=0.5), dict(scalp_score=2, swing_score=0.5), dict(scalp_score=float("nan"), swing_score=0.1),
                    dict(scalp_score=0, swing_score=0), dict(market="SIDEWAYS")):
            self.assertFalse(a.decide(CFG, sig(**bad)).entry, bad)

    def test_cap_never_exceeds_budget(self):
        self.assertEqual(a.capped_limit(Decimal(1000), a.decide(CFG, sig(candidates=40))), Decimal(600))
        self.assertEqual(a.capped_limit(Decimal(1000), a.decide(CFG, sig(candidates=0))), 0)


class HookTests(unittest.TestCase):
    def mvp(self, invested=0, limits=True):
        m = PaperMvp.__new__(PaperMvp)
        rm = SimpleNamespace(auto_limits=AutoLimits(Decimal(1000)) if limits else None)
        m.broker = SimpleNamespace(risk_manager=rm, risk_value=lambda: Decimal(invested))
        m.engine = SimpleNamespace(candidate_message="")
        m.logs, m.allocation, m.last_allocation, m.source = [], CFG, None, None
        m._log = lambda kind, title, reason, **kw: m.logs.append((kind, kw.get("code")))
        return m

    def result(self, passed=2, checked=10):
        return SimpleNamespace(passed=("A",) * passed, symbols=("S",) * checked)

    def test_tightens_only_and_allows_entry(self):
        m = self.mvp()
        self.assertTrue(m._allocate(self.result(2), MvpSettings(budget=1000)))
        self.assertEqual(m.broker.risk_manager.auto_limits.max_total_investment, Decimal("300.00"))
        self.assertEqual(m.logs[-1], ("ALLOCATION", "ALLOC_OK"))
        self.assertFalse(m.last_allocation["connected"]["market"])

    def test_cash_when_signals_missing_or_cap_already_used(self):
        m = self.mvp()
        m.allocation = CFG_REQ
        self.assertFalse(m._allocate(self.result(2), MvpSettings(budget=1000)))
        self.assertEqual(m.broker.risk_manager.auto_limits.max_total_investment, 0)
        m = self.mvp(invested=300)
        self.assertFalse(m._allocate(self.result(2), MvpSettings(budget=1000)))
        self.assertEqual(m.logs[-1], ("WATCH", "ALLOC_CASH"))

    def test_failure_is_cash_and_labels_data_source(self):
        m = self.mvp()
        m._data_source_label = lambda: "SYNTHETIC"
        self.assertTrue(m._allocate(self.result(2), MvpSettings(budget=1000)))
        self.assertEqual((m.last_allocation["data_source"], m.last_allocation["real_data_verified"]), ("SYNTHETIC", False))
        m.allocation = SimpleNamespace(max_invest_pct=None, full_candidates=0, require_market_signal=False)   # decide() raises
        self.assertFalse(m._allocate(self.result(2), MvpSettings(budget=1000)))
        self.assertEqual(m.broker.risk_manager.auto_limits.max_total_investment, 0)
        self.assertIn("ALLOCATION_ERROR", m.last_allocation["reasons"])

    def test_no_active_run_limits_are_not_created(self):
        m = self.mvp(limits=False)
        m._allocate(self.result(2), MvpSettings(budget=1000))
        self.assertIsNone(m.broker.risk_manager.auto_limits)


if __name__ == "__main__":
    unittest.main()
