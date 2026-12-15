"""LEARN-03 tests: research-only RAW -> labels -> one basic model -> baseline comparison. DB-free, fake rows only (no real data)."""
import random
import unittest
from datetime import datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

from auto_trader import strategy_contract as sc
from auto_trader.ml import raw_snapshot as rs
from auto_trader.ml import research_e2e as e2e
from auto_trader.ml import research_labels as rl

KST = ZoneInfo('Asia/Seoul')
D0 = datetime(2026, 11, 9, 9, 0, tzinfo=KST)
SRC, ISRC = 'FAKE_STOCK_1M', 'FAKE_INDEX'
DAYS, SYMS = 12, ('AAA', 'BBB', 'CCC')


def fake_rows(seed=3):
    rng = random.Random(seed)
    rows = []
    for s in SYMS:
        p = D(1000)
        for d in range(DAYS):
            for i in range(390):
                ev = D0 + timedelta(days=d, minutes=i)
                av = ev + timedelta(minutes=1, seconds=2)
                o, p = p, max(D(10), p + D(rng.randint(-5, 5)))
                rows.append(dict(source=SRC, symbol=s, interval='1m', event_at=ev, available_at=av, collected_at=av, open_price=o,
                                 high_price=max(o, p) + 3, low_price=min(o, p) - 3, close_price=p, volume=D(100 + rng.randint(0, 50)),
                                 collection_run_id=1 + (d * 390 + i) // 60))
    return rows


def snapshot(rows):
    ap = rs.SnapshotApproval(snapshot_id='fake-e2e', stock_source=SRC, index_source=ISRC, interval='1m', cohort=SYMS,
                             index_symbols=('KOSDAQ', 'KOSPI'), event_start=D0 - timedelta(hours=9), event_end=D0 + timedelta(days=DAYS),
                             collected_cutoff=D0 + timedelta(days=DAYS + 1), expected_stock_rows=len(rows), expected_index_rows=0)
    dig = rs.source_digest(rows, ap)
    return rs.adapt_snapshot(rows, ap, dig), dig


EXCL = ((D0 + timedelta(days=3) - timedelta(hours=9), D0 + timedelta(days=4) - timedelta(hours=9)),)   # whole 4th KST day


class ResearchE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = fake_rows()
        cls.snap, cls.dig = snapshot(cls.rows)
        cls.ds = rs.build_raw_research_dataset(cls.snap, cls.dig, exclude_intervals=EXCL)
        cls.study = e2e.run_study(cls.ds.rows)

    def test_raw_research_mode_is_research_only_and_formal_gates_stay_closed(self):
        m = self.ds.manifest
        self.assertEqual((m['origin'], m['data_grade'], m['promotion_allowed'], m['evidence_origin']), ('RAW_RESEARCH', sc.RESEARCH_ONLY, False, 'REAL_RAW_UNVERIFIED'))
        self.assertEqual(m['source_binding']['source_sha256'], self.dig)
        self.assertFalse(m['source_binding']['index_features_used'])
        self.assertTrue(rl.verify_artifact(self.ds))
        self.assertGreater(m['rows'], 300)
        with self.assertRaises(rs.LabelAdmissionBlocked):
            rs.require_label_admission(self.snap)
        with self.assertRaises(sc.ResearchOnlyError):
            rl.build_dataset(self.snap.stock_bars, origin='RAW_RESEARCH')
        with self.assertRaises(sc.ContractError):
            sc.assert_promotable(self.ds.result)

    def test_wrong_digest_is_refused_and_excluded_day_has_no_rows(self):
        with self.assertRaises(rs.SnapshotRejected):
            rs.build_raw_research_dataset(self.snap, '0' * 64)
        banned = (D0 + timedelta(days=3)).date().isoformat()
        self.assertNotIn(banned, {r['market_date'] for r in self.ds.rows})
        self.assertGreater(self.ds.manifest['row_exclusions'].get('ANOMALY_INTERVAL', 0), 0)
        self.assertEqual(len(self.ds.manifest['exclude_intervals']), 1)

    def test_index_features_are_missing_not_filled(self):
        self.assertTrue(all(r['features']['kospi_ret_5'] is None for r in self.ds.rows))

    def test_study_uses_chronological_split_with_purge_and_one_sample_for_all_policies(self):
        s = self.study
        self.assertEqual(s['status'], 'OK')
        self.assertLess(s['split']['train_days'][1], s['split']['test_days'][0])
        pol = s['policies_on_same_test_sample']
        n = s['split']['test_rows']
        self.assertEqual(pol['reference_enter_every_row']['entries'], n)
        self.assertLessEqual(pol['ma10_40_cross_up']['entries'], n)
        self.assertLessEqual(pol['model_p_ge_0_5']['entries'], n)
        self.assertEqual(pol['no_trade']['entries'], 0)
        self.assertIn('NOT a portfolio return', s['note'])
        rows = sorted(self.ds.rows, key=lambda r: r['decision_at'])
        first_test = min(r['decision_at'] for r in rows if r['market_date'] >= s['split']['test_days'][0])
        for r in rl.purge_train(rows, first_test):
            self.assertLessEqual(max(r['label_end'], r['label_known_at']), first_test)

    def test_insufficient_data_is_reported_not_fabricated(self):
        self.assertEqual(e2e.run_study(list(self.ds.rows)[:10])['status'], 'INSUFFICIENT_DATA')

    def test_bind_snapshot_stops_on_any_digest_difference(self):
        bad = dict(e2e.EXPECTED, legacy_stock='0' * 64)
        with self.assertRaises(rs.SnapshotRejected):
            e2e.bind_snapshot([dict(r) for r in self.rows[:5]], [], bad)


if __name__ == '__main__':
    unittest.main()
