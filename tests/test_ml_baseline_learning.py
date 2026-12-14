"""LEARN-01 tests: DB-free, synthetic data only. Synthetic results prove plumbing, never profitability."""
import random
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal as D

from auto_trader.ml import baseline_learning as bl
from auto_trader.paper_mvp_signals import LONG, NONE, UNAVAILABLE, Signal

KST = bl.KST


def sig(state, signal_strength=1.0):
    comp = {k: dict(state=state, reasons=()) for k in ('orb', 'vwap', 'rel_volume', 'spread')}
    return Signal(state, (), {'components': comp, 'atr_1m': D('0.5')})


def path(at, start, drift, n=60):
    return [(at + timedelta(minutes=i), D(start) * (1 + D(drift) * i)) for i in range(1, n)]


def synth(days=12, per_day=10, seed=3, **kw):
    rnd, out = random.Random(seed), []
    for d in range(days):
        for i in range(per_day):
            at = datetime(2026, 11, 2, 9, 10, tzinfo=KST) + timedelta(days=d, minutes=i * 25)
            buy = rnd.random() < .5
            r = bl.record_from_signal(f'S{i}', 'SCALP', sig(LONG if buy else NONE), at, path=path(at, 100, 0.0004 if buy else -0.0002),
                                      provenance=bl.SYNTHETIC, universe_pit=True, price_basis='ADJUSTED', calendar_verified=True,
                                      run_id='t', **kw)
            out.append(r)
    return out


class BaselineLearningTests(unittest.TestCase):
    def test_unavailable_is_not_a_candidate_and_no_guess(self):
        self.assertIsNone(bl.record_from_signal('A', 'SCALP', Signal(UNAVAILABLE), datetime(2026, 11, 2, 9, 10, tzinfo=KST)))

    def test_reconstructed_stays_blocked(self):
        rec = synth(1, 1)[0] | dict(provenance=bl.RECONSTRUCTED)
        rows, why = bl.prepare([rec])
        self.assertEqual((rows, why), ([], {bl.NOT_READY: 1}))
        self.assertEqual(bl.run([rec])['status'], 'NOT_READY')

    def test_unverified_inputs_are_excluded_not_repaired(self):
        base = synth(1, 1)[0]
        for patch, reason in [(dict(universe_pit=False), 'UNIVERSE_NOT_POINT_IN_TIME'), (dict(price_basis=None), 'PRICE_BASIS_UNVERIFIED'),
                              (dict(calendar_verified=False), 'CALENDAR_UNVERIFIED'),
                              (dict(available_at=base['decision_at'] + timedelta(minutes=1)), 'FEATURES_NOT_AVAILABLE_AT_DECISION'),
                              (dict(provenance='X'), 'PROVENANCE_UNKNOWN'), (dict(baseline_action='SELL'), 'ACTION_NOT_LABELED_IN_V1')]:
            self.assertEqual(bl.prepare([base | patch])[1], {reason: 1}, reason)

    def test_label_uses_only_later_prices_and_costs(self):
        at = datetime(2026, 11, 2, 9, 10, tzinfo=KST)
        rec = bl.record_from_signal('A', 'SCALP', sig(NONE), at, provenance=bl.SYNTHETIC, universe_pit=True, price_basis='ADJUSTED',
                                    calendar_verified=True, path=[(at, D(1)), (at + timedelta(minutes=1), D(100)),
                                                                  (at + timedelta(minutes=21), D(101))])
        rows, _ = bl.prepare([rec], bl.LearningConfig(cost_bps=D(0)))
        self.assertAlmostEqual(rows[0]['net_return'], 0.01)          # same-bar price at `at` is ignored
        self.assertEqual(bl.prepare([rec], bl.LearningConfig(cost_bps=D(200)))[0][0]['y'], 0)
        short = dict(rec, path=rec['path'][:2])
        self.assertEqual(bl.prepare([short])[1], {'FUTURE_PATH_INCOMPLETE': 1})
        late = dict(rec, path=[(at + timedelta(minutes=9), D(100)), (at + timedelta(minutes=40), D(101))])
        self.assertEqual(bl.prepare([late])[1], {'NO_ENTRY_PRICE': 1})

    def test_realized_return_is_not_a_feature_or_target(self):
        rows, _ = bl.prepare(synth(2, 2, realized_net_return=D('0.5')))
        self.assertTrue(rows)
        self.assertNotIn('realized_net_return', bl.FEATURES)
        self.assertTrue(all(r['net_return'] != 0.5 for r in rows))

    def test_overlapping_horizons_are_thinned(self):
        at = datetime(2026, 11, 2, 9, 10, tzinfo=KST)
        recs = [bl.record_from_signal('A', 'SCALP', sig(NONE), at + timedelta(minutes=m), provenance=bl.SYNTHETIC, universe_pit=True,
                                      price_basis='ADJUSTED', calendar_verified=True, path=path(at, 100, 0.001, 80)) for m in (0, 5, 30)]
        rows, why = bl.prepare(recs)
        self.assertEqual((len(rows), why), (2, {'LABEL_HORIZON_OVERLAP': 1}))

    def test_folds_are_chronological_and_purged(self):
        rows, _ = bl.prepare(synth())
        cfg = bl.LearningConfig()
        for train, valid in bl.folds(rows, cfg):
            start = min(rows[j]['decision_at'] for j in valid)
            self.assertTrue(all(rows[j]['label_end'] <= start and rows[j]['market_date'] < rows[valid[0]]['market_date'] for j in train))

    def test_run_is_deterministic_synthetic_and_never_promotes(self):
        cfg = bl.LearningConfig(min_train_rows=20, min_valid_rows=5)
        a, b = bl.run(synth(), cfg), bl.run(synth(), cfg)
        self.assertEqual(a, b)
        self.assertTrue(a['trained'] and a['synthetic'])
        self.assertEqual((a['status'], a['promotion'], a['keep_baseline'], a['ml_beats_baseline']), ('SYNTHETIC_ONLY', 'NONE', True, False))
        self.assertEqual(a['evidence'], 'SYNTHETIC_PLUMBING_ONLY')
        self.assertIsNotNone(a['metrics']['watch_counterfactual_mean_net'])

    def test_insufficient_data_or_buy_only_is_not_ready(self):
        self.assertEqual(bl.run(synth(2, 3))['reason'], 'INSUFFICIENT_WALK_FORWARD_DATA')
        only_buy = [r for r in synth() if r['baseline_action'] == 'BUY']
        self.assertEqual(bl.run(only_buy)['reason'], 'SELECTION_BIAS_NEED_BOTH_BUY_AND_WATCH')
        self.assertEqual(bl.run([])['status'], 'NOT_READY')

    def test_write_result_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = bl.write_result(bl.run(synth(2, 2)), d)
            self.assertIn(bl.VERSION, p.read_text('utf-8'))


if __name__ == '__main__':
    unittest.main()
