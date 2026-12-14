"""FOLIO-SCOUT-01: DB-free, network-free tests of the opt-in MVP source gate (synthetic data only)."""
import os
import socket
import unittest
from datetime import timedelta
from unittest.mock import patch

from auto_trader import paper_mvp_source as pms
from auto_trader.paper_mvp_synthetic import DAY, SyntheticSource, VirtualClock

NOW = DAY + timedelta(minutes=25, seconds=5)


class Env:
    def setUp(self):
        pms.clear_provider()
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        os.environ.pop(pms.ENABLE_ENV, None)
        self.net = patch.object(socket.socket, "connect", side_effect=AssertionError("network used"))
        self.net.start()

    def tearDown(self):
        self.net.stop(); self.env.stop(); pms.clear_provider()


class GateTests(Env, unittest.TestCase):
    def test_default_is_disabled(self):
        pms.register_provider(lambda: SyntheticSource(VirtualClock(NOW)))
        self.assertIsNone(pms.resolve_source())              # provider alone is not enough

    def test_enabled_without_provider_is_disabled(self):
        os.environ[pms.ENABLE_ENV] = "ENABLED"
        self.assertIsNone(pms.resolve_source())

    def test_wrong_flag_value_is_disabled(self):
        os.environ[pms.ENABLE_ENV] = "1"
        pms.register_provider(lambda: SyntheticSource(VirtualClock(NOW)))
        self.assertIsNone(pms.resolve_source())

    def test_provider_error_or_none_is_disabled(self):
        os.environ[pms.ENABLE_ENV] = "ENABLED"
        pms.register_provider(lambda: 1 / 0)
        self.assertIsNone(pms.resolve_source())
        pms.register_provider(lambda: None)
        self.assertIsNone(pms.resolve_source())

    def test_enabled_and_registered_gives_labelled_source(self):
        os.environ[pms.ENABLE_ENV] = "ENABLED"
        pms.register_provider(lambda: SyntheticSource(VirtualClock(NOW)))
        src = pms.resolve_source()
        self.assertEqual(src.data_source_label, "SCOUT")
        data = src.pipeline_input(NOW)
        self.assertEqual(data.as_of, NOW)
        self.assertEqual(len(data.instruments), 5)
        self.assertGreater(src.price("100001", NOW), 0)


class GuardTests(Env, unittest.TestCase):
    def guarded(self, degrade=None, **kw):
        src = SyntheticSource(VirtualClock(NOW), **kw)
        src.degrade = degrade
        return pms.GuardedSource(src)

    def test_normal_candidates(self):
        self.assertIsNotNone(self.guarded().pipeline_input(NOW))

    def test_empty_and_unavailable(self):
        for d in ("empty", "unavailable"):
            self.assertIsNone(self.guarded(d).pipeline_input(NOW))
        self.assertIsNone(self.guarded("unavailable").price("100001", NOW))

    def test_stale_source_is_dropped(self):
        self.assertIsNone(self.guarded("stale").pipeline_input(NOW))

    def test_future_as_of_is_dropped(self):
        inner = SyntheticSource(VirtualClock(NOW))
        future = inner.pipeline_input(NOW + timedelta(minutes=5))
        class Fut:
            def pipeline_input(self, n): return future
        self.assertIsNone(pms.GuardedSource(Fut()).pipeline_input(NOW))

    def test_errors_fail_closed(self):
        class Boom:
            def pipeline_input(self, n): raise RuntimeError("x")
            def bars(self, *a): raise RuntimeError("x")
            def price(self, *a): raise RuntimeError("x")
            def name(self, s): raise RuntimeError("x")
        g = pms.GuardedSource(Boom())
        self.assertIsNone(g.pipeline_input(NOW))
        self.assertEqual(g.bars("A", NOW, 3), [])
        self.assertIsNone(g.price("A", NOW))
        self.assertEqual(g.name("A"), "A")

    def test_bad_shape_is_dropped(self):
        class Bad:
            def pipeline_input(self, n): return {"as_of": n}
        self.assertIsNone(pms.GuardedSource(Bad()).pipeline_input(NOW))


class BudgetAndValidationTests(Env, unittest.TestCase):
    def test_entry_budget_exhaustion_fails_closed_and_recovers_next_window(self):
        g = pms.GuardedSource(SyntheticSource(VirtualClock(NOW)), entry_calls_per_min=2)
        self.assertIsNotNone(g.pipeline_input(NOW))
        self.assertIsNotNone(g.pipeline_input(NOW))
        self.assertIsNone(g.pipeline_input(NOW))                      # third call in the same minute is refused
        self.assertEqual(g.refused, 1)
        self.assertIsNotNone(g.pipeline_input(NOW + timedelta(minutes=1)))   # window rolled

    def test_entry_budget_never_starves_price_reads(self):
        g = pms.GuardedSource(SyntheticSource(VirtualClock(NOW)), entry_calls_per_min=0, price_calls_per_min=5)
        self.assertIsNone(g.pipeline_input(NOW))
        self.assertGreater(g.price("100001", NOW), 0)

    def test_price_budget_and_backwards_time_refuse(self):
        g = pms.GuardedSource(SyntheticSource(VirtualClock(NOW)), price_calls_per_min=1)
        self.assertIsNotNone(g.price("100001", NOW))
        self.assertIsNone(g.price("100001", NOW))
        self.assertEqual(g.bars("100001", NOW, 3), [])
        h = pms.GuardedSource(SyntheticSource(VirtualClock(NOW)))
        self.assertIsNotNone(h.price("100001", NOW))
        self.assertIsNone(h.price("100001", NOW - timedelta(seconds=30)))   # clock went backwards -> refuse

    def test_naive_now_is_refused(self):
        g = pms.GuardedSource(SyntheticSource(VirtualClock(NOW)))
        naive = NOW.replace(tzinfo=None)
        self.assertIsNone(g.pipeline_input(naive))
        self.assertIsNone(g.price("100001", naive))

    def test_invalid_prices_are_rejected(self):
        from decimal import Decimal
        for bad in (1.5, Decimal("NaN"), Decimal("Infinity"), Decimal(0), Decimal("-3"), "5", None):
            class P:
                def price(self, s, n, bad=bad): return bad
            self.assertIsNone(pms.GuardedSource(P()).price("A", NOW), bad)

    def test_bars_with_future_naive_or_nonfinite_values_are_dropped(self):
        from decimal import Decimal
        from types import SimpleNamespace      # LiveStockCandle itself already rejects NaN; the guard must not rely on that

        def bar(ts, close=Decimal(100), vol=Decimal(1)):
            return SimpleNamespace(timestamp=ts, close_price=close, volume=vol)
        ok = bar(NOW - timedelta(minutes=2))
        rows = [ok, bar(NOW + timedelta(minutes=1)), bar((NOW - timedelta(minutes=3)).replace(tzinfo=None)),
                bar(NOW - timedelta(minutes=4), close=Decimal("NaN")), bar(NOW - timedelta(minutes=5), vol=Decimal(-1))]

        class B:
            def bars(self, s, n, c): return rows
        self.assertEqual(pms.GuardedSource(B()).bars("A", NOW, 5), [ok])

    def test_absurd_clock_uncertainty_fails_closed_but_undeclared_reaches_scout_hold(self):
        for cu in (timedelta(minutes=2), timedelta(seconds=-1)):
            self.assertIsNone(pms.GuardedSource(SyntheticSource(VirtualClock(NOW), clock_uncertainty=cu)).pipeline_input(NOW))
        undeclared = SyntheticSource(VirtualClock(NOW))
        undeclared.degrade = "no_clock"
        self.assertIsNone(pms.GuardedSource(undeclared).pipeline_input(NOW).clock_uncertainty)

    def test_resolved_source_is_built_once_so_budgets_survive_api_requests(self):
        os.environ[pms.ENABLE_ENV] = "ENABLED"
        calls = []
        pms.register_provider(lambda: calls.append(1) or SyntheticSource(VirtualClock(NOW)))
        first = pms.resolve_source()
        self.assertIs(pms.resolve_source(), first)
        self.assertEqual(len(calls), 1)
        del os.environ[pms.ENABLE_ENV]
        self.assertIsNone(pms.resolve_source())                       # flag off disables again
        pms.register_provider(lambda: SyntheticSource(VirtualClock(NOW)))   # re-registration drops the cached source
        os.environ[pms.ENABLE_ENV] = "ENABLED"
        self.assertIsNot(pms.resolve_source(), first)


class ApiWiringTests(Env, unittest.TestCase):
    def test_api_controller_uses_resolved_source_only(self):
        from types import SimpleNamespace
        from auto_trader import paper_mvp_isolated as iso, runtime
        from auto_trader.api import paper_mvp as api
        state = SimpleNamespace(broker=object(), engine=object(), lock=None, snapshot_at=None)
        seen = {}

        def fake(broker, engine, *, source=None, clock=None, bind=False):
            seen["source"] = source
            return SimpleNamespace()
        with patch.object(runtime, "paper_state", lambda: state), patch.object(iso, "active", lambda: False), \
                patch.object(api, "controller_for", fake):
            api._controller()
            self.assertIsNone(seen["source"])                 # default: NO_DATA_SOURCE path
            os.environ[pms.ENABLE_ENV] = "ENABLED"
            pms.register_provider(lambda: SyntheticSource(VirtualClock(NOW)))
            api._controller()
            self.assertIsInstance(seen["source"], pms.GuardedSource)


if __name__ == "__main__":
    unittest.main()
