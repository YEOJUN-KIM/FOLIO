"""LEARN-02-RAW L2 tests: pure RAW snapshot row adapter (actual natural-key / per-row-run shape), exact lag, regular grid, causal
decision structure, closed label admission, lag sensitivity. DB-free, network-free, fake/synthetic rows only."""
import math
import random
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

from auto_trader import strategy_contract as sc
from auto_trader.ml import raw_snapshot as rs
from auto_trader.ml import research_labels as rl
from auto_trader.ml.data_pipeline import RawCandle

KST = ZoneInfo('Asia/Seoul')
DAY = datetime(2026, 11, 9, 9, 0, tzinfo=KST)
STOCK, INDEX = 'FAKE_STOCK_1M', 'FAKE_INDEX'


def approval(**kw):
    base = dict(snapshot_id='snap-fake-1', stock_source=STOCK, index_source=INDEX, interval='1m', cohort=('AAA', 'BBB'),
                index_symbols=('KOSPI', 'KOSDAQ'), event_start=DAY - timedelta(hours=9), event_end=DAY + timedelta(days=1),
                collected_cutoff=DAY + timedelta(days=2), expected_stock_rows=0, expected_index_rows=0)
    return rs.SnapshotApproval(**(base | kw))


def make_rows(minutes=390, symbols=('AAA', 'BBB'), index=('KOSPI',), lateness=2, skip=(), volume=10, runs=7):
    """Actual-shaped rows: natural key only (no integer pk), stock `symbol` / index `indicator`, PER-ROW BIGINT collection_run_id."""
    rows = []
    for s in symbols:
        for i in range(minutes):
            if (s, i) in skip:
                continue
            ev = DAY + timedelta(minutes=i)
            av = ev + timedelta(minutes=1, seconds=lateness)
            p = D(100 + i % 7)
            rows.append(dict(source=STOCK, symbol=s, interval='1m', event_at=ev, available_at=av, collected_at=av, open_price=p, high_price=p + 1,
                             low_price=p - 1, close_price=p, volume=D(volume), collection_run_id=1000 + (i // 60) % runs))
    for s in index:
        for i in range(1, minutes + 1):                  # index labelled 09:01..15:30 (semantics unresolved)
            ev = DAY + timedelta(minutes=i)
            rows.append(dict(source=INDEX, indicator=s, interval='1m', event_at=ev, available_at=ev + timedelta(seconds=2),
                             collected_at=ev + timedelta(seconds=2), open_price=D(300), high_price=D(301), low_price=D(299), close_price=D(300),
                             volume=D(0), collection_run_id=1000 + (i // 60) % runs))
    return rows


def prepared(rows=None, **kw):
    rows = make_rows() if rows is None else rows
    n_stock = sum(1 for r in rows if r['source'] == STOCK)
    ap = approval(expected_stock_rows=n_stock, expected_index_rows=len(rows) - n_stock, **kw)
    return rows, ap, rs.source_digest(rows, ap)


def mutated(rows, i, **kw):
    out = [dict(r) for r in rows]
    out[i].update(kw)
    return out


class AdapterContractTests(unittest.TestCase):
    def test_happy_path_is_research_raw_with_per_row_runs_and_bound_typed_digest(self):
        rows, ap, dig = prepared()
        snap = rs.adapt_snapshot(rows, ap, dig)
        m = snap.manifest
        self.assertEqual((m['origin'], m['data_grade'], m['research_only'], m['promotion_allowed'], m['label_admission']),
                         ('RAW_RESEARCH', sc.RESEARCH_ONLY, True, False, 'NOT_ADMITTED'))
        self.assertEqual((snap.promotion_allowed, snap.research_only, snap.label_admission, snap.index_time_semantics),
                         (False, True, 'NOT_ADMITTED', 'UNRESOLVED'))
        self.assertEqual((m['stock_rows'], m['index_rows'], m['distinct_collection_runs']), (780, 390, 7))     # several runs, no single string run
        self.assertEqual((m['snapshot_id'], m['digest_version']), ('snap-fake-1', rs.DIGEST_VERSION))
        self.assertEqual(m['data_evidence_missing'], list(sc.DataEvidence().missing()))
        self.assertIn('calendar_verified', m['unknowns'])
        self.assertEqual(m['source_binding']['source_sha256'], dig)
        self.assertEqual(m['source_binding']['digest_version'], rs.DIGEST_VERSION)
        self.assertEqual(m['source_binding']['cohort'], ['AAA', 'BBB'])
        self.assertEqual(set(snap.index_bars), {'KOSPI'})
        self.assertTrue(all(isinstance(b, RawCandle) and b.source == STOCK for b in snap.stock_bars))
        first = snap.stock_bars[0]
        self.assertEqual(snap.run_ids[('stock', first.symbol, first.event_at)], 1000)
        self.assertEqual(len(set(snap.run_ids.values())), 7)
        with self.assertRaises(sc.ResearchOnlyError):
            sc.assert_promotable(snap.result)
        with self.assertRaises(sc.ContractError):
            sc.assert_promotable(snap)

    def test_digest_is_order_independent_and_bound_to_row_run_and_approval(self):
        rows, ap, dig = prepared()
        shuffled = list(rows)
        random.Random(7).shuffle(shuffled)
        self.assertEqual(rs.adapt_snapshot(shuffled, ap, dig).manifest['source_sha256'], dig)
        changed_run = mutated(rows, 3, collection_run_id=rows[3]['collection_run_id'] + 1)
        self.assertNotEqual(rs.source_digest(changed_run, ap), dig)                 # the per-row run id is part of the digest
        for ap2 in (replace(ap, snapshot_id='snap-fake-2'), replace(ap, cohort=('AAA', 'BBB', 'CCC')),
                    replace(ap, collected_cutoff=ap.collected_cutoff + timedelta(seconds=1)), replace(ap, event_end=ap.event_end + timedelta(seconds=1)),
                    replace(ap, index_symbols=('KOSPI',)), replace(ap, assumptions=ap.assumptions + ('X',)),
                    replace(ap, extra_fields=('note',))):
            try:
                other = rs.source_digest(rows, ap2)
            except rs.SnapshotRejected:
                continue
            self.assertNotEqual(other, dig)                                        # source / cohort / cutoff / range / metadata names are bound
            with self.assertRaises(rs.SnapshotRejected):
                rs.adapt_snapshot(rows, ap2, dig)
        self.assertEqual(len(dig), 64)
        self.assertEqual(rs.DIGEST_VERSION, 'raw-snapshot-typed-digest-v2')

    def test_the_expected_digest_must_come_from_outside_and_match(self):
        rows, ap, dig = prepared()
        for bad in (None, '', 'x' * 64, '0' * 63, dig[:-1] + ('0' if dig[-1] != '0' else '1'), 123):
            with self.assertRaises(rs.SnapshotRejected):
                rs.adapt_snapshot(rows, ap, bad)
        with self.assertRaises(rs.SnapshotRejected):
            rs.adapt_snapshot(mutated(rows, 5, close_price=rows[5]['close_price'] + D('0.0000000001')), ap, dig)

    def test_natural_composite_key_no_artificial_pk_and_per_row_run_must_be_strict_int(self):
        rows, ap, dig = prepared(make_rows(minutes=3, index=()))
        for kw in (dict(pk=1), dict(id=1), dict(run_id='run-fake-1'), dict(raw_payload={}), dict(indicator='KOSPI')):
            with self.assertRaises(rs.SnapshotRejected, msg=str(kw)):
                rs.adapt_snapshot(mutated(rows, 0, **kw), ap, dig)                   # artificial row key / single string run / wrong-shaped key
        for bad_run in (True, False, '1000', 1000.0, None, D(1000), 0, -5, 2 ** 63):
            with self.assertRaises(rs.SnapshotRejected, msg=repr(bad_run)):
                rs.adapt_snapshot(mutated(rows, 0, collection_run_id=bad_run), ap, dig)
        missing = [dict(r) for r in rows]
        del missing[0]['collection_run_id']
        with self.assertRaises(rs.SnapshotRejected):
            rs.adapt_snapshot(missing, ap, dig)
        idx_rows, iap, idig = prepared(make_rows(minutes=3, symbols=(), index=('KOSPI',)))
        bad_idx = [dict(r) for r in idx_rows]
        bad_idx[0]['symbol'] = bad_idx[0].pop('indicator')                          # index rows use `indicator`, not `symbol`
        with self.assertRaises(rs.SnapshotRejected):
            rs.adapt_snapshot(bad_idx, iap, idig)
        dup = rows + [dict(rows[0], collection_run_id=rows[0]['collection_run_id'] + 1)]
        with self.assertRaises(rs.SnapshotRejected):                                # same natural key in another run is still a duplicate
            rs.adapt_snapshot(dup, replace(ap, expected_stock_rows=len(dup)), rs.source_digest(dup[:-1], ap))
        n_ap = replace(ap, expected_stock_rows=len(dup))
        with self.assertRaises(rs.SnapshotRejected) as cm:
            rs.adapt_snapshot(dup, n_ap, '0' * 64)
        self.assertIn('duplicate natural primary key', str(cm.exception))
        with self.assertRaises(rs.SnapshotRejected):
            rs.adapt_snapshot(rows[:-1], ap, dig)                                     # count differs from the approval
        same_time_other_symbol, a2, d2 = prepared(make_rows(minutes=2))               # same event_at for different symbols is NOT a duplicate
        self.assertEqual(rs.adapt_snapshot(same_time_other_symbol, a2, d2).manifest['stock_rows'], 4)

    def test_expected_run_count_is_enforced_when_approved(self):
        rows, ap, _ = prepared()
        ap7 = replace(ap, expected_run_count=7)
        rs.adapt_snapshot(rows, ap7, rs.source_digest(rows, ap7))
        ap8 = replace(ap, expected_run_count=8)
        with self.assertRaises(rs.SnapshotRejected):
            rs.adapt_snapshot(rows, ap8, rs.source_digest(rows, ap8))

    def test_strict_types_and_schema_checks(self):
        rows, ap, dig = prepared(make_rows(minutes=3, index=()))
        cases = [dict(open_price=100.0), dict(close_price='100'), dict(volume=10), dict(high_price=D('NaN')), dict(low_price=D('Infinity')),
                 dict(event_at=rows[0]['event_at'].replace(tzinfo=None)), dict(available_at='2026-11-09T09:01:02+09:00'),
                 dict(collected_at=None), dict(symbol=5), dict(source=None), dict(interval=b'x'), dict(open_price=D(0)), dict(volume=D(-1)),
                 dict(high_price=D(1))]
        for kw in cases:
            with self.assertRaises(rs.SnapshotRejected, msg=str(kw)):
                rs.adapt_snapshot(mutated(rows, 0, **kw), ap, dig)
        with self.assertRaises(rs.SnapshotRejected):
            rs.adapt_snapshot([tuple(rows[0].values())], ap, dig)
        with self.assertRaises(rs.SnapshotRejected):
            rs.adapt_snapshot('rows', ap, dig)

    def test_every_approved_bound_is_enforced(self):
        rows, ap, dig = prepared(make_rows(minutes=3))
        late = ap.collected_cutoff
        cases = dict(source=dict(source='OTHER'), symbol_out_of_cohort=dict(symbol='ZZZ'), interval=dict(interval='5m'),
                     event_before=dict(event_at=ap.event_start - timedelta(seconds=1)), event_at_end=dict(event_at=ap.event_end),
                     cutoff=dict(collected_at=late, available_at=late), cutoff_minus_1=None,
                     proxy=dict(available_at=rows[0]['collected_at'] - timedelta(microseconds=1)),
                     future=dict(collected_at=rows[0]['event_at'] - timedelta(seconds=1), available_at=rows[0]['event_at'] - timedelta(seconds=1)))
        for name, kw in cases.items():
            if kw is None:
                ok = mutated(rows, 0, collected_at=late - timedelta(seconds=1), available_at=late - timedelta(seconds=1))
                self.assertIsNotNone(rs.adapt_snapshot(ok, ap, rs.source_digest(ok, ap)))
                continue
            with self.assertRaises(rs.SnapshotRejected, msg=name):
                rs.adapt_snapshot(mutated(rows, 0, **kw), ap, dig)
        with self.assertRaises(rs.SnapshotRejected):
            rs.adapt_snapshot(mutated(rows, len(rows) - 1, indicator='KOSPI200'), ap, dig)

    def test_unknown_metadata_refused_unless_named_and_kind_is_reserved(self):
        rows, ap, dig = prepared(make_rows(minutes=3, index=()))
        extra = [dict(r, vendor_flag='x') for r in rows]
        with self.assertRaises(rs.SnapshotRejected):
            rs.adapt_snapshot(extra, ap, dig)
        ap2 = replace(ap, extra_fields=('vendor_flag',))
        d2 = rs.source_digest(extra, ap2)
        snap = rs.adapt_snapshot(extra, ap2, d2)
        self.assertEqual(snap.manifest['extra_metadata_bound'], ['vendor_flag'])
        changed = mutated(extra, 0, vendor_flag='y')
        self.assertNotEqual(rs.source_digest(changed, ap2), d2)
        with self.assertRaises(rs.SnapshotRejected):
            rs.adapt_snapshot(changed, ap2, d2)
        with self.assertRaises(rs.SnapshotRejected):
            rs.adapt_snapshot([dict(r) for r in rows], ap2, d2)
        for bad in (1.5, True):
            with self.assertRaises(rs.SnapshotRejected):
                rs.adapt_snapshot([dict(r, vendor_flag=bad) for r in extra], ap2, d2)
        with self.assertRaises(rs.SnapshotRejected):                                # the approval cannot name `_kind`
            approval(extra_fields=('_kind',))
        with self.assertRaises(rs.SnapshotRejected):                                # a row carrying `_kind` (collision with the derived value)
            rs.adapt_snapshot([dict(r, _kind='index') for r in rows], ap, dig)
        with self.assertRaises(rs.SnapshotRejected):
            rs.adapt_snapshot([dict(r, _kind='stock') for r in extra], ap2, d2)

    def test_approval_itself_is_strict(self):
        for kw in (dict(stock_source='SYNTHETIC'), dict(index_source='SYNTHETIC'), dict(index_source=STOCK), dict(cohort=()), dict(cohort=('AAA', 'AAA')),
                   dict(cohort=('KOSPI',)), dict(cohort=['AAA']), dict(index_symbols=('KOSPI200',)), dict(event_start=datetime(2026, 1, 1)),
                   dict(collected_cutoff='2026-12-08'), dict(event_end=DAY - timedelta(days=5)), dict(expected_stock_rows=-1),
                   dict(expected_index_rows=True), dict(expected_run_count=True), dict(expected_run_count=-1), dict(snapshot_id=''),
                   dict(snapshot_id=5), dict(extra_fields=('pk',)), dict(extra_fields=('collection_run_id',)), dict(extra_fields=('_x',)),
                   dict(extra_fields=('a', 'a')), dict(quarantine_intervals=((DAY, DAY - timedelta(minutes=1)),)), dict(quarantine_intervals=[])):
            with self.assertRaises(rs.SnapshotRejected, msg=str(kw)):
                approval(**kw)
        self.assertEqual(approval().approval_sha256, approval().approval_sha256)
        self.assertNotEqual(approval().approval_sha256, approval(snapshot_id='snap-fake-2').approval_sha256)

    def test_legacy_digest_is_a_comparison_only_pipe_text_hash(self):
        rows, ap, dig = prepared(make_rows(minutes=3))
        stock = [r for r in rows if r['source'] == STOCK]
        index = [r for r in rows if r['source'] == INDEX]
        a = rs.legacy_digest(stock, 'stock')
        self.assertEqual(a, rs.legacy_digest(list(reversed(stock)), 'stock'))
        self.assertEqual(len(a), 64)
        self.assertNotEqual(a, rs.legacy_digest(index, 'index'))
        self.assertNotEqual(a, dig)                                               # legacy and typed digests are different things
        self.assertNotEqual(a, rs.legacy_digest(stock, 'stock', z_suffix=True))
        with self.assertRaises(ValueError):
            rs.legacy_digest(stock, 'other')


class AdmissionGateTests(unittest.TestCase):
    def test_preparation_and_quality_never_admit_and_the_gate_always_raises(self):
        rows, ap, dig = prepared()
        snap = rs.adapt_snapshot(rows, ap, dig)
        rs.quality_profile(snap)
        info = rs.label_admission(snap)
        self.assertEqual((info['admitted'], info['status']), (False, 'NOT_ADMITTED'))
        for b in ('ACTUAL_PILOT_VERIFICATION_NOT_DONE', 'EXPLICIT_ADMISSION_NOT_GRANTED', 'CALENDAR_UNVERIFIED', 'POINT_IN_TIME_UNIVERSE_UNVERIFIED',
                  'ADJUSTED_PRICES_UNVERIFIED', 'AVAILABLE_AT_IS_OBSERVATION_PROXY', 'INDEX_TIME_SEMANTICS_UNRESOLVED'):
            self.assertIn(b, info['blockers'])
        for thing in (snap, object(), None, snap.manifest, dict(admitted=True)):
            with self.assertRaises(rs.LabelAdmissionBlocked):
                rs.require_label_admission(thing)
        self.assertTrue(issubclass(rs.LabelAdmissionBlocked, sc.ResearchOnlyError))

    def test_label_generation_refuses_raw_and_does_not_accept_a_relabel(self):
        rows, ap, dig = prepared(make_rows(minutes=60))
        snap = rs.adapt_snapshot(rows, ap, dig)
        with self.assertRaises(sc.ResearchOnlyError):
            rl.build_dataset(snap.stock_bars, origin='RAW_RESEARCH')
        with self.assertRaises(sc.ResearchOnlyError):
            rl.build_dataset(snap.stock_bars, origin='REAL_RAW')
        ds = rl.build_dataset(snap.stock_bars, origin=rl.SYNTHETIC)
        self.assertEqual(ds.manifest['rows'], 0)
        self.assertEqual(ds.manifest['bar_exclusions']['SOURCE_NOT_ALLOWED'], len(snap.stock_bars))
        with self.assertRaises(sc.ResearchOnlyError):
            rl.build_dataset([], origin='RAW_RESEARCH', evidence=sc.DataEvidence(True, True, True, True))
        with self.assertRaises(sc.ContractError):
            sc.assert_promotable(ds)


class QualityProfileTests(unittest.TestCase):
    def profile(self, rows, **kw):
        rows, ap, dig = prepared(rows, **kw)
        return rs.quality_profile(rs.adapt_snapshot(rows, ap, dig))

    def test_clean_day_is_complete_with_unknown_index(self):
        q = self.profile(make_rows())
        self.assertEqual(q['complete_regular_days'], ['2026-11-09'])
        self.assertEqual((q['symbol_days_partial_regular'], q['symbol_days_full_regular_grid'], q['premature_bars'], q['symbols_missing_opening_bar']),
                         (0, 2, dict(regular=0, extended=0), []))
        self.assertEqual(q['grid']['regular_slots_per_day'], 390)
        self.assertFalse(q['index']['usable_as_feature'])
        self.assertEqual((q['index']['status'], q['index']['time_semantics']), ('UNKNOWN', 'UNRESOLVED'))
        k = q['index']['per_indicator']['KOSPI']
        self.assertFalse(k['verified_grid'])
        self.assertEqual((k['first_label'], k['last_label'], k['semantics']), ('09:01:00', '15:30:00', 'UNKNOWN'))
        self.assertEqual(q['stock_lag']['n'], 780)
        self.assertEqual(q['stock_lag']['over']['60']['count'], 0)

    def test_extended_bars_never_pad_regular_grid_completeness(self):
        rows = make_rows(skip={('AAA', 100), ('AAA', 101)})                          # AAA misses two regular minutes
        for off in (-30, -29, 400, 401, 402):                                        # ...but has 5 extended bars: 388 + 5 >= 390
            ev = DAY + timedelta(minutes=off)
            av = ev + timedelta(minutes=1, seconds=2)
            rows.append(dict(source=STOCK, symbol='AAA', interval='1m', event_at=ev, available_at=av, collected_at=av, open_price=D(100),
                             high_price=D(101), low_price=D(99), close_price=D(100), volume=D(5), collection_run_id=2000))
        q = self.profile(rows)
        self.assertEqual((q['extended_bars'], q['regular_bars']), (5, 778))
        self.assertEqual(q['symbol_days_partial_regular'], 1)                        # not 'complete' although 388 + 5 >= 390 bars exist
        self.assertEqual(q['complete_regular_days'], [])
        self.assertEqual(q['regular_slots_missing'], 2)
        self.assertEqual(q['stock_lag_extended']['n'], 5)
        self.assertEqual(q['stock_lag_regular']['n'] + q['stock_lag_extended']['n'], q['stock_lag']['n'])
        self.assertTrue(rs.is_regular(DAY) and rs.is_regular(DAY + timedelta(minutes=389)))
        self.assertFalse(rs.is_regular(DAY + timedelta(minutes=390)) or rs.is_regular(DAY - timedelta(minutes=1)) or rs.is_regular(DAY + timedelta(seconds=30)))
        self.assertEqual(len(rs.session_grid(DAY.date())), 390)

    def test_missing_opening_zero_volume_partial_and_quarantine_are_reported_not_repaired(self):
        rows = make_rows(skip={('BBB', 0), ('AAA', 100)})
        rows[10]['volume'] = D(0)
        q = self.profile(rows, quarantine_intervals=((DAY + timedelta(minutes=200), DAY + timedelta(minutes=210)),))
        self.assertEqual(q['symbols_missing_opening_bar'], ['BBB'])
        self.assertEqual(q['complete_regular_days'], [])
        self.assertEqual(q['symbol_days_partial_regular'], 2)
        self.assertEqual(q['zero_volume_bars'], dict(regular=1, extended=0))
        self.assertEqual(q['bars_in_quarantine_windows'], 20)
        self.assertEqual(q['stock_bars'], 778)

    def test_premature_stock_bars_are_counted(self):
        rows = make_rows(minutes=3, index=())
        rows[1]['available_at'] = rows[1]['collected_at'] = rows[1]['event_at'] + timedelta(seconds=30)
        q = self.profile(rows)
        self.assertEqual(q['premature_bars']['regular'], 1)
        self.assertEqual(q['stock_lag']['min_us'], -30_000_000)


class LagMetricTests(unittest.TestCase):
    def bars(self, lags_us):
        out = []
        for i, lag in enumerate(lags_us):
            ev = DAY + timedelta(minutes=i)
            av = ev + timedelta(minutes=1, microseconds=lag)
            out.append(RawCandle('S', 'AAA', '1m', ev, av, av, D(1), D(1), D(1), D(1), D(1)))
        return out

    def test_quantiles_and_threshold_counts_come_from_one_population(self):
        rng = random.Random(3)
        lags = [rng.choice([0, 1, 2, 5, 30, 59, 60, 61, 120, 121, 299, 300, 301, 900, 5000]) * 1_000_000 + rng.choice([0, 1, 999_999]) for _ in range(997)]
        p = rs.lag_profile(self.bars(lags))
        n = len(lags)
        self.assertEqual(p['n'], n)
        for t in (60, 120, 300):
            k = sum(1 for v in lags if v > t * 1_000_000)
            self.assertEqual(p['over'][str(t)], dict(count=k, share=k / n))
        s = sorted(lags)
        for q in (50, 90, 99):
            val = p['quantiles_us'][f'p{q}']
            self.assertEqual(val, s[math.ceil(q / 100 * n) - 1])
            self.assertEqual(p['quantiles_s'][f'p{q}'], format(D(val) / D(1_000_000), 'f'))
            self.assertLessEqual(sum(1 for v in lags if v > val) / n, 1 - q / 100)
            self.assertGreaterEqual(sum(1 for v in lags if v >= val) / n, 1 - q / 100)
        self.assertEqual(p['denominator'], 'all bars in this population')

    def test_exact_60_second_boundary_with_microseconds(self):
        sec = 1_000_000
        p = rs.lag_profile(self.bars([60 * sec - 1, 60 * sec, 60 * sec + 1, 120 * sec, 120 * sec + 1, 300 * sec, 300 * sec + 1]))
        self.assertEqual([p['over'][t]['count'] for t in ('60', '120', '300')], [5, 3, 1])      # 60 s + 1 us is > 60; exactly 60 s is not
        self.assertEqual(rs.lag_us(self.bars([60 * sec + 1])[0]), 60 * sec + 1)                   # no truncation to whole seconds
        self.assertEqual(rs.lag_us(self.bars([-1])[0]), -1)

    def test_empty_and_index_offset(self):
        self.assertEqual(rs.lag_profile([])['n'], 0)
        self.assertIsNone(rs.lag_profile([])['over']['60']['share'])
        self.assertEqual(rs.lag_us(self.bars([0])[0], timedelta(0)), 60_000_000)                  # index: no bar length is assumed


def synth(lateness=lambda i: 2, minutes=390, symbol='AAA', skip=(), source=rl.SYNTHETIC):
    out = []
    for i in range(minutes):
        if i in skip:
            continue
        ev = DAY + timedelta(minutes=i)
        av = ev + timedelta(minutes=1, seconds=lateness(i))
        p = D(100 + i % 7)
        out.append(RawCandle(source, symbol, '1m', ev, av, av, p, p + 1, p - 1, p, D(10)))
    return out


class DecisionStructureTests(unittest.TestCase):
    def test_parity_with_the_builder_gates_on_a_synthetic_fixture(self):
        lat = lambda i: 2 if i < 150 else (90 if i < 250 else (200 if i < 330 else 2))
        bars = synth(lat, skip={60, 200}) + synth(lat, symbol='BBB')
        for w in (60, 120, 300):
            m = rl.build_dataset(bars, origin=rl.SYNTHETIC, spec=replace(rl.LabelSpec(), max_bar_lateness_seconds=w, overlap='keep_all')).manifest
            r = rs.decision_structure(bars, freshness_seconds=w)
            self.assertEqual(r['decision']['eligible'], m['decision_eligible_observations'], msg=str(w))
            self.assertEqual(r['structural']['feasible'], m['rows'], msg=str(w))
            for k, v in m['decision_exclusions'].items():
                self.assertEqual(r['decision']['exclusive'].get(k, 0), v, msg=f'{w} {k}')
            for k, v in m['ex_post_exclusions'].items():
                self.assertEqual(r['structural']['exclusive'].get(k, 0), v, msg=f'{w} {k}')
            self.assertEqual(r['decision']['eligible'] - r['structural']['feasible'], sum(r['structural']['exclusive'].values()))

    def test_historical_observed_only_is_not_narrower_than_any_freshness_window(self):
        bars = synth(lambda i: 2 if i < 150 else (90 if i < 250 else (200 if i < 330 else 2)))
        e = {w: rs.decision_structure(bars, freshness_seconds=w)['decision']['eligible'] for w in (None, 60, 120, 300)}
        self.assertLessEqual(e[60], e[120])
        self.assertLessEqual(e[120], e[300])
        self.assertLessEqual(e[300], e[None])
        self.assertGreater(e[None], e[60])
        r = rs.decision_structure(bars, freshness_seconds=60)
        self.assertGreater(r['decision']['exclusive']['LATE_DECISION_BAR'], 0)
        self.assertGreaterEqual(r['decision']['non_exclusive']['LATE_DECISION_BAR'], r['decision']['exclusive']['LATE_DECISION_BAR'])
        self.assertNotIn('LATE_DECISION_BAR', rs.decision_structure(bars, freshness_seconds=None)['decision']['exclusive'])

    def test_60s_plus_one_microsecond_is_late_at_60_but_not_at_120(self):
        bars = synth()
        b = bars[100]
        late = b.event_at + MINUTE_ + timedelta(seconds=60, microseconds=1)
        bars[100] = replace(b, available_at=late, collected_at=late)
        self.assertGreater(rs.decision_structure(bars, freshness_seconds=60)['decision']['non_exclusive'].get('LATE_DECISION_BAR', 0),
                           rs.decision_structure(synth(), freshness_seconds=60)['decision']['non_exclusive'].get('LATE_DECISION_BAR', 0))
        at_60 = replace(b, available_at=b.event_at + MINUTE_ + timedelta(seconds=60), collected_at=b.event_at + MINUTE_ + timedelta(seconds=60))
        bars[100] = at_60
        self.assertEqual(rs.decision_structure(bars, freshness_seconds=60)['decision']['non_exclusive'].get('LATE_DECISION_BAR', 0), 0)

    def test_extended_and_premature_bars_are_not_observations_and_partial_days_are_counted(self):
        bars = synth() + synth(symbol='NOOPEN', skip={0})
        bars.append(RawCandle(rl.SYNTHETIC, 'AAA', '1m', DAY - timedelta(minutes=5), DAY - timedelta(minutes=4), DAY - timedelta(minutes=4),
                              D(1), D(1), D(1), D(1), D(1)))
        r = rs.decision_structure(bars, freshness_seconds=120)
        self.assertEqual(r['bar_exclusions'], {'EXTENDED_OR_OFF_GRID': 1})
        self.assertEqual(r['day_exclusions'], {'PARTIAL_DAY_NO_OPENING_BAR': 1})
        self.assertEqual(r['observations'], 390)                                       # only AAA's regular bars; extended bar does not pad it
        self.assertEqual(r['decision']['eligible'] + sum(r['decision']['exclusive'].values()), 390)
        self.assertEqual((r['decision']['coverage']['distinct_symbols'], r['decision']['coverage']['distinct_dates']), (1, 1))

    def test_anomaly_window_and_zero_volume_are_reported(self):
        bars = synth()
        bars[100] = replace(bars[100], volume=D(0))
        r = rs.decision_structure(bars, freshness_seconds=120, anomalies=((DAY + timedelta(minutes=200), DAY + timedelta(minutes=205)),))
        self.assertGreater(r['decision']['exclusive']['ZERO_VOLUME_IN_WINDOW'], 0)
        self.assertGreater(r['decision']['non_exclusive']['ANOMALY_INTERVAL'], 0)
        self.assertGreaterEqual(r['decision']['non_exclusive']['ZERO_VOLUME_IN_WINDOW'], r['decision']['exclusive']['ZERO_VOLUME_IN_WINDOW'])

    def test_snapshot_level_sensitivity_never_recommends_and_needs_no_prices(self):
        rows, ap, dig = prepared(make_rows(minutes=390, symbols=('AAA',), index=()))
        snap = rs.adapt_snapshot(rows, ap, dig)
        rep = rs.causal_sensitivity(snap)
        self.assertEqual(list(rep['windows']), ['observed_only', '60', '120', '300'])
        self.assertIsNone(rep['recommendation'])
        w = rep['windows']['120']
        self.assertGreater(w['decision']['eligible'], 0)
        self.assertEqual(w['structural']['coverage']['distinct_dates'], 1)
        for v in rep['windows'].values():
            self.assertFalse({'label', 'labels', 'return', 'returns'} & set(v))


MINUTE_ = timedelta(minutes=1)


class SensitivityTests(unittest.TestCase):
    def fixture(self):
        return synth(lambda i: 2 if i < 150 else (90 if i < 250 else (200 if i < 330 else 2)))

    def test_windows_are_reported_not_chosen(self):
        rep = rs.lag_sensitivity(self.fixture())
        w = rep['windows']
        self.assertEqual(list(w), ['60', '120', '300'])
        self.assertIsNone(rep['recommendation'])
        self.assertIn('no optimal threshold', rep['note'])
        for v in w.values():
            self.assertEqual(v['wait'] + v['enter_reference'], v['labelable'])
            self.assertLessEqual(v['labelable'], v['eligible'])
            self.assertEqual(v['eligible'] - v['labelable'], v['ex_post'])
            self.assertLessEqual(v['non_overlapping'], v['labelable'])
        self.assertLessEqual(w['60']['eligible'], w['120']['eligible'])
        self.assertLessEqual(w['120']['eligible'], w['300']['eligible'])
        self.assertGreater(w['60']['late_decision_bar'], w['120']['late_decision_bar'])
        self.assertEqual(w['300']['late_decision_bar'], 0)
        self.assertEqual(rep['lag']['over']['60']['count'], sum(1 for b in self.fixture() if rs.lag_us(b) > 60_000_000))
        self.assertEqual(rep['lag']['n'], 390)

    def test_sensitivity_refuses_real_raw_rows(self):
        rows, ap, dig = prepared(make_rows(minutes=50))
        snap = rs.adapt_snapshot(rows, ap, dig)
        rep = rs.lag_sensitivity(snap.stock_bars)
        for v in rep['windows'].values():
            self.assertEqual((v['eligible'], v['labelable']), (0, 0))


if __name__ == '__main__':
    unittest.main()
