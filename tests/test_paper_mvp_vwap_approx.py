"""FOLIO-SCOUT-06: explicit typical_approximation VWAP in the PAPER-MVP Scout path. DB-free, no network, synthetic data only.
Real Toss 1m candles carry no turnover; exact VWAP must keep holding, the approximation is an opt-in with a visible label.
Profitability is NOT verified by any of this."""
import unittest
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

from auto_trader.paper_mvp import PaperMvp
from auto_trader.paper_mvp_synthetic import DAY, SyntheticSource, VirtualClock

NOW = DAY + timedelta(minutes=25, seconds=5)


class FakeBroker:
    fee_rate = sell_tax_rate = slippage_rate = D("0")

    def __init__(self):
        self.state = {}

    def mvp_state(self): return self.state
    def update_mvp(self, **kw): self.state.update(kw)
    def account(self): return SimpleNamespace(cash=D(10_000_000), total_asset=D(10_000_000), positions=[])
    def risk_symbols(self): return []
    def risk_holdings(self): return {}
    def risk_symbol_value(self, s): return D(0)


class FakeEngine:
    def __init__(self):
        self.market = SimpleNamespace(upsert_stock=lambda *a: None, quote=lambda s: None)
        self.candidate_message = ""


class NoTurnoverSource(SyntheticSource):
    """Like real Toss 1m candles: OHLCV only. turnover is None (never invented)."""
    def pipeline_input(self, now):
        data = super().pipeline_input(now)
        if data is None:
            return None
        rows = tuple({**r, "turnover": None} for r in data.candle_rows)
        return replace(data, candle_rows=rows)


def make(mode, source_cls=NoTurnoverSource, at=NOW):
    clock = VirtualClock(at)
    m = object.__new__(PaperMvp)
    m.broker, m.engine, m.source, m._clock, m.last_pipeline = FakeBroker(), FakeEngine(), source_cls(clock), clock, None
    m.settings = lambda: SimpleNamespace(budget=1_000_000)
    m._record_equity = lambda *a, **k: None
    m.vwap_mode = "exact"
    m.set_vwap_mode(mode)
    return m


class ApproxVwapTests(unittest.TestCase):
    def test_default_is_exact_and_rejects_unknown_mode(self):
        self.assertEqual(make("exact").vwap_mode, "exact")
        with self.assertRaises(ValueError):
            make("typical")

    def test_exact_holds_without_turnover(self):
        m = make("exact")
        self.assertEqual(m._select(NOW), [])
        self.assertEqual(m.last_pipeline.passed, ())        # no candidate may pass on exact VWAP without turnover
        self.assertNotIn("CANDIDATE", [d["kind"] for d in m.broker.state["decisions"]])
        self.assertEqual(m.last_pipeline.approximate_vwap_symbols, ())

    def test_approximation_evaluates_ohlcv_only_candidates_with_label(self):
        m = make("typical_approximation")
        chosen = m._select(NOW)
        self.assertTrue(chosen)
        self.assertEqual(set(m.last_pipeline.approximate_vwap_symbols), set(m.last_pipeline.passed))
        self.assertEqual(m.last_pipeline.exact_vwap_symbols, ())
        log = m.broker.state["decisions"][-1]
        self.assertEqual(log["vwap_basis"], "TYPICAL_APPROXIMATION")
        self.assertIn("근사", log["reason"])
        self.assertIn("근사", m.engine.candidate_message)

    def test_exact_with_turnover_still_exact_label(self):
        m = make("exact", SyntheticSource)
        self.assertTrue(m._select(NOW))
        self.assertTrue(m.last_pipeline.exact_vwap_symbols)
        self.assertEqual(m.broker.state["decisions"][-1]["vwap_basis"], "EXACT_TURNOVER")

    def test_data_defects_still_hold_in_approximation_mode(self):
        # stale input, missing clock declaration and a missing minute bar (100005) are not rescued by the approximation
        for degrade in ("stale", "no_clock", "unavailable"):
            m = make("typical_approximation")
            m.source.degrade = degrade
            self.assertEqual(m._select(NOW), [], degrade)
        m = make("typical_approximation")
        m._select(NOW)
        self.assertNotIn("100005", m.last_pipeline.passed)

    def test_zero_volume_window_is_not_ready(self):
        class Zero(NoTurnoverSource):
            def pipeline_input(self, now):
                d = super().pipeline_input(now)
                return replace(d, candle_rows=tuple({**r, "volume": D(0)} for r in d.candle_rows))
        m = make("typical_approximation", Zero)
        self.assertEqual(m._select(NOW), [])

    def test_status_reports_mode(self):
        self.assertEqual(make("typical_approximation").vwap_mode, "typical_approximation")


if __name__ == "__main__":
    unittest.main()
