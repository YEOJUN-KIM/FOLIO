"""LEARN-02 tests: research-only label/feature dataset builder. DB-free, synthetic fixtures only (no real RAW, no network)."""
import unittest
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

from auto_trader import strategy_contract as sc
from auto_trader.ml import baseline_learning as bl
from auto_trader.ml import research_labels as rl
from auto_trader.ml.data_pipeline import RawCandle

KST = ZoneInfo('Asia/Seoul')
DAY = datetime(2026, 11, 9, 9, 0, tzinfo=KST)          # a Monday; synthetic, not a verified trading calendar
KEEP_ALL = rl.LabelSpec(overlap='keep_all')


def bar(i, price=100, *, day=DAY, symbol='AAA', high=None, low=None, open_=None, volume=10, lateness=2, source='SYNTHETIC'):
    ev = day + timedelta(minutes=i)
    av = ev + timedelta(minutes=1, seconds=lateness)
    p = D(price)
    return RawCandle(source, symbol, '1m', ev, av, av, D(open_ if open_ is not None else price), D(high if high is not None else price),
                     D(low if low is not None else price), p, D(volume))


def session(price=lambda i: 100, n=390, **kw):
    return [bar(i, price(i), **kw) for i in range(n)]


def at(ds, i, day=DAY):
    """the row whose decision bar is minute-bar i."""
    want = (day + timedelta(minutes=i)).isoformat()
    return next((r for r in ds.rows if r['provenance']['decision_bar']['event_at'] == want), None)


def build(bars, **kw):
    kw.setdefault('origin', 'SYNTHETIC')
    kw.setdefault('spec', KEEP_ALL)
    return rl.build_dataset(bars, **kw)


class DatasetBasicsTests(unittest.TestCase):
    def test_rows_start_after_warmup_and_are_research_only(self):
        ds = build(session())
        first = min(ds.rows, key=lambda r: r['decision_at'])
        self.assertEqual(first['provenance']['decision_bar']['event_at'], (DAY + timedelta(minutes=40)).isoformat())
        self.assertEqual(ds.manifest['row_exclusions']['WARMUP'], 40)
        for r in ds.rows:
            self.assertEqual((r['data_grade'], r['research_only'], r['promotion_allowed'], r['origin']), (sc.RESEARCH_ONLY, True, False, 'SYNTHETIC'))
            self.assertLess(r['decision_at'], r['label_end'])
        m = ds.manifest
        self.assertEqual((m['data_grade'], m['research_only'], m['promotion_allowed'], m['cost_verified']), (sc.RESEARCH_ONLY, True, False, False))
        self.assertEqual(m['evidence_origin'], 'SYNTHETIC_FIXTURE_NOT_REAL_DATA')
        self.assertEqual(m['data_evidence_missing'], list(sc.DataEvidence().missing()))

    def test_features_match_hand_computation(self):
        prices = [100 + D(i) / 10 for i in range(390)]
        ds = build([bar(i, p, high=p + D('0.5'), low=p - D('0.5'), volume=10 + i % 3) for i, p in enumerate(prices)])
        r = at(ds, 60)
        f = r['features']
        c = prices[:61]
        ma_s, ma_l = sum(c[-10:]) / 10, sum(c[-40:]) / 40
        self.assertEqual(f['ma_gap'], ((ma_s - ma_l) / ma_l).quantize(rl.Q))
        self.assertEqual(f['ma_slope'], ((ma_s - sum(c[-11:-1]) / 10) / (sum(c[-11:-1]) / 10)).quantize(rl.Q))
        self.assertEqual(f['ret_short'], (c[-1] / c[-6] - 1).quantize(rl.Q))
        self.assertEqual(f['ret_long'], (c[-1] / c[-21] - 1).quantize(rl.Q))
        self.assertEqual(f['atr_pct'], (D(1) / c[-1]).quantize(rl.Q))      # TR = high-low = 1.0 every bar
        self.assertEqual(f['minutes_since_open'], 61.0)
        self.assertIs(f['ref_ma_short_above_long'], True)
        self.assertIs(f['ref_ma_cross_up'], False)            # reference only; it is not a filter: this row exists anyway

    def test_cross_up_is_only_a_reference_column_not_eligibility(self):
        ds = build(session(lambda i: 100 if i < 50 else 100 + (i - 50)))
        flags = {r['features']['ref_ma_cross_up'] for r in ds.rows}
        self.assertEqual(flags, {True, False})                # entry candidates and waits are the same kind of row

    def test_index_features_are_point_in_time_and_missing_is_explicit(self):
        kospi = [bar(i, 200 + i, symbol='KOSPI') for i in range(390)]
        ds = build(session(), index_bars={'KOSPI': kospi})
        f = at(ds, 60)['features']
        self.assertEqual(f['kospi_ret_5'], (D(260) / D(255) - 1).quantize(rl.Q))
        self.assertIsNone(f['kosdaq_ret_5'])
        self.assertIn('kosdaq_ret_5', at(ds, 60)['missing_features'])
        self.assertEqual(ds.manifest['missing_feature_counts']['kosdaq_ret_20'], len(ds.rows))
        late = [replace(b, available_at=b.available_at + timedelta(hours=1), collected_at=b.available_at + timedelta(hours=1))
                if b.event_at == DAY + timedelta(minutes=60) else b for b in kospi]
        self.assertIsNone(at(build(session(), index_bars={'KOSPI': late}), 60)['features']['kospi_ret_5'])    # not yet known at decision


class NoLeakageTests(unittest.TestCase):
    def test_features_ignore_everything_after_the_decision_and_labels_do_not(self):
        a = build(session())
        b = build([bar(i, 100 if i <= 40 else 100 + (i % 7) * 3, high=130, low=70) if i > 40 else bar(i) for i in range(390)])
        ra, rb = at(a, 40), at(b, 40)
        self.assertEqual(ra['features'], rb['features'])
        self.assertEqual(ra['provenance']['features_sha256'], rb['provenance']['features_sha256'])
        self.assertNotEqual(ra['label'], rb['label'])
        self.assertNotEqual(ra['provenance']['label_path_sha256'], rb['provenance']['label_path_sha256'])

    def test_no_row_uses_a_bar_known_after_its_decision(self):
        ds = build(session())
        for r in ds.rows:
            d = r['provenance']['decision_bar']
            self.assertEqual(d['available_at'], r['decision_at'].isoformat())
            self.assertGreater(r['label']['entry_at'], r['decision_at'].isoformat())      # the entry is strictly later
            self.assertGreater(r['label_end'], r['decision_at'])


class LabelPathTests(unittest.TestCase):
    """Flat 100; the decision is the 09:40 bar; entry is the 09:42 open (the 09:41 bar starts before the 09:41:02 decision)."""
    COST = D('33') / 10000

    def row(self, **mods):
        bars = session()
        for i, b in mods.items():
            bars[int(i[1:])] = b
        return at(build(bars), 40)

    def test_time_exit_and_fixed_horizon_with_cost(self):
        r = self.row(i62=bar(62, 101, open_=101, low=101, high=101))        # 20 min after the entry bar (09:42 -> 10:02)
        lab = r['label']
        self.assertEqual(lab['entry_at'], (DAY + timedelta(minutes=42)).isoformat())
        self.assertEqual((lab['rule_exit_reason'], lab['horizon_exit_at']), (rl.TIME_EXIT, (DAY + timedelta(minutes=62)).isoformat()))
        self.assertEqual(lab['net_return_horizon'], (D('0.01') - self.COST).quantize(rl.Q))
        self.assertEqual(lab['net_return_rule'], lab['net_return_horizon'])
        self.assertEqual((lab['y_horizon'], lab['y_rule']), (1, 1))

    def test_stop_loss(self):
        r = self.row(i50=bar(50, 100, low=97, high=100))
        lab = r['label']
        self.assertEqual(lab['rule_exit_reason'], rl.STOP_LOSS)
        self.assertEqual(lab['net_return_rule'], (D('-0.02') - self.COST).quantize(rl.Q))
        self.assertEqual(lab['net_return_horizon'], (-self.COST).quantize(rl.Q))     # the fixed-horizon label is separate
        self.assertEqual((lab['y_rule'], lab['y_horizon']), (0, 0))
        self.assertEqual(lab['mae'], D('-0.03').quantize(rl.Q))

    def test_take_profit_and_mfe(self):
        lab = self.row(i50=bar(50, 100, low=100, high=105))['label']
        self.assertEqual(lab['rule_exit_reason'], rl.TAKE_PROFIT)
        self.assertEqual(lab['net_return_rule'], (D('0.04') - self.COST).quantize(rl.Q))
        self.assertEqual(lab['mfe'], D('0.05').quantize(rl.Q))

    def test_same_bar_stop_and_take_is_stop_first(self):
        lab = self.row(i50=bar(50, 100, low=97, high=105))['label']
        self.assertEqual((lab['rule_exit_reason'], lab['rule_same_bar_stop_and_take']), (rl.STOP_LOSS, True))
        self.assertEqual(lab['net_return_rule'], (D('-0.02') - self.COST).quantize(rl.Q))

    def test_gap_down_exits_at_the_worse_open_and_gap_up_gets_no_bonus(self):
        down = self.row(i50=bar(50, 95, open_=95, low=95, high=95))['label']
        self.assertEqual((down['rule_exit_reason'], down['rule_exit_price']), (rl.STOP_LOSS, D(95).quantize(rl.Q)))
        up = self.row(i50=bar(50, 110, open_=110, low=110, high=110))['label']
        self.assertEqual((up['rule_exit_reason'], up['rule_exit_price']), (rl.TAKE_PROFIT, D(104).quantize(rl.Q)))

    def test_the_entry_bar_range_counts(self):
        lab = self.row(i42=bar(42, 100, low=97, high=100))['label']
        self.assertEqual((lab['rule_exit_reason'], lab['rule_exit_at']), (rl.STOP_LOSS, (DAY + timedelta(minutes=43)).isoformat()))

    def test_cost_is_taken_from_the_contract_once(self):
        zero = rl.default_contract().with_changes(cost=sc.CostModel(0, 0, 0))
        r = at(build(session(), spec=rl.LabelSpec(contract=zero, overlap='keep_all')), 40)
        self.assertEqual(r['label']['net_return_horizon'], D(0).quantize(rl.Q))
        self.assertEqual(r['label']['cost_bps'], D(0).quantize(rl.Q))


class ExclusionTests(unittest.TestCase):
    def why(self, bars, **kw):
        return build(bars, **kw).manifest

    def test_naive_string_and_unknown_availability_are_blocked_not_guessed(self):
        bars = session()
        naive = replace(bars[5], event_at=bars[5].event_at.replace(tzinfo=None))
        text = replace(bars[6], available_at='2026-11-09T09:07:02+09:00')
        m = self.why(bars[:5] + [naive, text] + bars[7:])
        self.assertEqual(m['bar_exclusions']['TIME_UNKNOWN_OR_NAIVE'], 2)
        self.assertEqual(self.why([bar(0), object(), None])['bar_exclusions']['NOT_A_RAW_CANDLE'], 2)
        self.assertGreater(m['row_exclusions']['MISSING_BAR_IN_WINDOW'], 0)        # the hole is a hole, never filled

    def test_bar_level_reasons(self):
        bars = session()
        m = self.why([replace(bars[0], source='TOSS')] + bars[1:] + [replace(bars[1], interval='5m')])
        self.assertEqual((m['bar_exclusions']['SOURCE_NOT_ALLOWED'], m['bar_exclusions']['INTERVAL_NOT_1M']), (1, 1))
        self.assertEqual(self.why(bars + [bars[3]])['bar_exclusions']['DUPLICATE_BAR'], 2)       # all copies dropped
        early = replace(bars[3], available_at=bars[3].event_at + timedelta(seconds=30), collected_at=bars[3].event_at + timedelta(seconds=30))
        self.assertEqual(self.why(bars[:3] + [early] + bars[4:])['bar_exclusions']['BAR_NOT_COMPLETE'], 1)
        self.assertEqual(self.why(bars + [bar(-1)])['bar_exclusions']['BAR_OUTSIDE_TRADING_WINDOW'], 1)
        self.assertEqual(self.why(bars + [bar(500)])['bar_exclusions']['BAR_OUTSIDE_TRADING_WINDOW'], 1)

    def test_partial_day_missing_zero_volume_late_and_anomaly(self):
        bars = session()
        self.assertEqual(self.why(bars[1:])['day_exclusions'], {'PARTIAL_DAY_NO_OPENING_BAR': 1})
        self.assertEqual(self.why(bars[1:])['rows'], 0)
        self.assertGreater(self.why(bars[:20] + bars[21:])['row_exclusions']['MISSING_BAR_IN_WINDOW'], 0)
        zero = bars[:10] + [bar(10, volume=0)] + bars[11:]
        self.assertGreater(self.why(zero)['row_exclusions']['ZERO_VOLUME_IN_WINDOW'], 0)
        self.assertIsNone(at(build(zero), 40))
        late_bar = bar(30, lateness=1800)
        m = self.why(bars[:30] + [late_bar] + bars[31:])
        self.assertGreater(m['row_exclusions']['WINDOW_BAR_NOT_AVAILABLE_AT_DECISION'], 0)
        late_decision = self.why(bars[:100] + [bar(i, lateness=600) for i in range(100, 390)])     # a feed that stays 10 min late: the CURRENT bar is stale
        self.assertGreater(late_decision['row_exclusions']['LATE_DECISION_BAR'], 0)
        strict_path = rl.LabelSpec(overlap='keep_all', max_path_lateness_seconds=300)             # opt-in path-lateness limit
        late_path = rl.build_dataset(bars[:100] + [bar(100, lateness=600)] + bars[101:], origin='SYNTHETIC', spec=strict_path).manifest
        self.assertGreater(late_path['row_exclusions']['LABEL_PATH_LATE_BAR'], 0)
        one_late = self.why(bars[:100] + [bar(100, lateness=600)] + bars[101:])                  # one late bar followed by on-time bars: superseded, not stale
        self.assertGreater(one_late['row_exclusions']['SUPERSEDED_BY_EARLIER_KNOWN_NEWER_BAR'], 0)
        anomaly = [(DAY + timedelta(minutes=100), DAY + timedelta(minutes=105))]
        m = self.why(bars, exclude_intervals=anomaly)
        self.assertGreater(m['row_exclusions']['ANOMALY_INTERVAL'], 0)
        for r in build(bars, exclude_intervals=anomaly).rows:      # no surviving row touches the anomaly with window or label path
            win_start = datetime.fromisoformat(r['provenance']['decision_bar']['event_at']) - timedelta(minutes=40)
            label_end = datetime.fromisoformat(r['label']['horizon_exit_at']) + timedelta(minutes=1)
            self.assertFalse(win_start < anomaly[0][1] and anomaly[0][0] < label_end)
        with self.assertRaises(sc.ContractError):
            build(bars, exclude_intervals=[(DAY, DAY - timedelta(minutes=1))])

    def test_zero_volume_entry_and_path_and_late_entry_are_no_fill_or_excluded(self):
        bars = session()
        m = self.why(bars[:42] + [bar(42, volume=0)] + bars[43:])
        self.assertGreater(m['row_exclusions']['NO_FILL_ENTRY_ZERO_VOLUME'], 0)
        self.assertGreater(self.why(bars[:50] + [bar(50, volume=0)] + bars[51:])['row_exclusions']['LABEL_PATH_ZERO_VOLUME'], 0)
        late_entry = self.why(bars[:42] + [bar(42, lateness=300)] + bars[43:])           # entry bar known 5 min after its end
        self.assertGreater(late_entry['row_exclusions']['NO_FILL_ENTRY_BAR_LATE'], 0)
        self.assertIsNone(at(build(bars[:42] + [bar(42, lateness=300)] + bars[43:]), 40))
        gap = self.why(bars[:55] + bars[56:])
        self.assertGreater(gap['row_exclusions']['LABEL_PATH_INCOMPLETE'], 0)

    def test_session_end_and_day_boundaries_are_same_day_only(self):
        ds = build(session())
        self.assertGreater(ds.manifest['row_exclusions']['HORIZON_PAST_SESSION_END'], 0)
        last = max(ds.rows, key=lambda r: r['decision_at'])
        self.assertLess(datetime.fromisoformat(last['label']['horizon_exit_at']), DAY.replace(hour=15, minute=30))
        two = session() + session(day=DAY + timedelta(days=1))
        d2 = build(two)
        for r in d2.rows:
            self.assertEqual(r['decision_at'].astimezone(KST).date().isoformat(), r['market_date'])
            self.assertEqual(r['label_end'].astimezone(KST).date().isoformat(), r['market_date'])      # no carry over

    def test_real_raw_and_synthetic_evidence_claims_are_refused(self):
        for origin in ('REAL_RAW', 'TOSS', 'RECORDED', None):
            with self.assertRaises(sc.ResearchOnlyError):
                rl.build_dataset(session(), origin=origin)
        with self.assertRaises(sc.ContractError):
            build(session(), evidence=sc.DataEvidence(calendar_verified=True))
        with self.assertRaises(sc.ContractError):
            build(session(), evidence={'calendar_verified': True})


class OverlapAndPurgeTests(unittest.TestCase):
    def test_overlap_policies(self):
        bars = session() + session(day=DAY + timedelta(days=1))
        keep, non = build(bars), build(bars, spec=rl.LabelSpec())
        self.assertGreater(len(keep.rows), len(non.rows))
        self.assertEqual(non.manifest['row_exclusions']['LABEL_HORIZON_OVERLAP'], len(keep.rows) - len(non.rows))
        by_day = {}
        for r in non.rows:
            by_day.setdefault(r['market_date'], []).append(r)
        for rows in by_day.values():
            for a, b in zip(rows, rows[1:]):
                self.assertGreaterEqual(b['decision_at'], a['label_end'])      # kept labels never overlap
        self.assertTrue(any(r['overlaps_previous'] for r in keep.rows))
        self.assertFalse(any(r['overlaps_previous'] for r in non.rows))

    def test_rows_work_with_the_existing_time_ordered_purge(self):
        bars = [b for d in range(3) for b in session(day=DAY + timedelta(days=d))]
        rows = list(build(bars, spec=rl.LabelSpec()).rows)
        folds = bl.folds(rows, bl.LearningConfig(min_train_dates=1))
        self.assertEqual(len(folds), 2)
        for train, valid in folds:
            start = min(rows[j]['decision_at'] for j in valid)
            self.assertTrue(train and all(rows[j]['label_end'] <= start and rows[j]['market_date'] < rows[valid[0]]['market_date'] for j in train))
        start = min(r['decision_at'] for r in rows if r['market_date'] == '2026-11-11')
        self.assertEqual({r['row_id'] for r in rl.purge_train(rows, start)}, {rows[j]['row_id'] for j in folds[1][0]})
        # keep_all rows of day 1 overlap each other; purge keeps only train rows whose label ended before the next day's first decision
        two = build(bars[:390] + session(day=DAY + timedelta(days=1))).rows
        start = min(r['decision_at'] for r in two if r['market_date'] == '2026-11-10')
        train = rl.purge_train(two, start)
        self.assertTrue(train and all(r['market_date'] == '2026-11-09' and r['label_end'] <= start for r in train))
        self.assertEqual(rl.purge_train(two, min(r['decision_at'] for r in two)), [])


class HashAndContractTests(unittest.TestCase):
    def test_deterministic_and_each_hash_covers_its_part(self):
        a, b = build(session()), build(session())
        self.assertEqual(a.manifest, b.manifest)
        self.assertEqual([r['row_id'] for r in a.rows], [r['row_id'] for r in b.rows])
        self.assertTrue(rl.verify_artifact(a))
        # a price change AFTER the decisions changes input and label hashes but not feature hashes of earlier rows
        moved = session()
        moved[300] = bar(300, 120, high=121, low=119)
        c = build(moved)
        self.assertNotEqual(a.manifest['input_sha256'], c.manifest['input_sha256'])
        self.assertNotEqual(a.manifest['label_sha256'], c.manifest['label_sha256'])
        self.assertNotEqual(a.manifest['artifact_sha256'], c.manifest['artifact_sha256'])
        self.assertEqual(at(a, 40)['provenance'], at(c, 40)['provenance'])
        # a new contract value -> a new contract id, spec id, row ids and artifact
        other = rl.default_contract().with_changes(label_horizon_seconds=1260)
        d = build(session(), spec=rl.LabelSpec(contract=other, overlap='keep_all'))
        self.assertNotEqual((a.manifest['contract_id'], a.manifest['spec_id']), (d.manifest['contract_id'], d.manifest['spec_id']))
        self.assertNotEqual(at(a, 40)['row_id'], at(d, 40)['row_id'])
        e = build(session(), spec=replace(KEEP_ALL, atr_period=10))
        self.assertNotEqual(a.manifest['spec_id'], e.manifest['spec_id'])
        self.assertEqual(a.manifest['code_sha256'], rl.code_sha256())

    def test_tampering_is_detected(self):
        ds = build(session())
        self.assertTrue(rl.verify_artifact(ds))
        rows = [dict(r) for r in ds.rows]
        rows[0]['label'] = dict(rows[0]['label'], net_return_horizon=D(1))
        self.assertFalse(rl.verify_artifact(rl.ResearchDataset(tuple(rows), ds.manifest, ds.result)))
        self.assertFalse(rl.verify_artifact(rl.ResearchDataset(ds.rows, dict(ds.manifest, rows=0), ds.result)))

    def test_dataset_can_never_be_promoted(self):
        ds = build(session())
        self.assertFalse(ds.promotion_allowed)
        self.assertTrue(ds.research_only)
        with self.assertRaises(sc.ResearchOnlyError):
            sc.assert_promotable(ds.result)
        with self.assertRaises((sc.ContractError, sc.ResearchOnlyError)):
            sc.assert_promotable(ds)                                    # no promotion_basis / formal grade: fail closed
        self.assertFalse(ds.result.promotion_allowed)
        self.assertEqual(ds.result.reproducibility_id, ds.manifest['contract_id'])

    def test_spec_validation_is_strict(self):
        for bad in (dict(warmup_bars=40), dict(warmup_bars=True), dict(atr_period='14'), dict(overlap='x'), dict(max_bar_lateness_seconds=-1)):
            with self.assertRaises(sc.ContractError, msg=str(bad)):
                rl.LabelSpec(**bad)
        c = rl.default_contract()
        for bad in (c.with_changes(execution='next_open'), c.with_changes(exit=sc.ExitRule(4, 2, 3)), c.with_changes(label_horizon_seconds=1230),
                    c.with_changes(cost=None), c.with_changes(max_entry_delay_seconds=None)):
            with self.assertRaises(sc.ContractError):
                rl.LabelSpec(contract=bad)


class ResidualFixTests(unittest.TestCase):
    """R2 residuals (a) and (b): fail-closed hardening only; the formal gates are not relaxed."""

    def test_b_contract_ma_periods_must_be_real_ints(self):
        for short, long in (('10', 40), (10, '40'), (10.0, 40), (True, 40), (1, True), (10, 40.5)):
            with self.assertRaises(sc.ContractError, msg=f'{short!r}/{long!r}'):
                sc.StrategyContract(source='t', ma_short=short, ma_long=long)
        self.assertEqual(sc.StrategyContract(source='t', ma_short=10, ma_long=40).contract_id, sc.strategy17_research_profile().with_changes(
            source='t', exit=None, cooldown_minutes=None, daily_order_limit=None, trading_start=None, trading_end=None).contract_id)

    def test_a_formal_gates_stay_strict_for_string_evidence_and_unknown_path_times(self):
        from auto_trader.paper_mvp_signals import LONG, Signal
        at_ = datetime(2026, 11, 2, 9, 10, tzinfo=KST)
        path = [(at_ + timedelta(minutes=m), D(100)) for m in (1, 21)]
        rec = bl.record_from_signal('A', 'SCALP', Signal(LONG, facts={}), at_, provenance=bl.SYNTHETIC, universe_pit=True, price_basis='ADJUSTED',
                                    calendar_verified=True, path=path)
        rows, why = bl.prepare([rec], bl.LearningConfig(cost_bps=D(0)))
        self.assertEqual((len(rows), why), (1, {}))                     # the strict, true case still passes (gate not tightened away)
        for patch, reason in [(dict(universe_pit='false'), 'UNIVERSE_NOT_POINT_IN_TIME'), (dict(universe_pit=1), 'UNIVERSE_NOT_POINT_IN_TIME'),
                              (dict(calendar_verified='no'), 'CALENDAR_UNVERIFIED'), (dict(calendar_verified=1), 'CALENDAR_UNVERIFIED'),
                              (dict(path=[(datetime(2026, 11, 2, 9, 11), D(100))]), 'PATH_TIME_UNKNOWN'),
                              (dict(path=[('2026-11-02T09:11:00+09:00', D(100))]), 'PATH_TIME_UNKNOWN')]:
            self.assertEqual(bl.prepare([rec | patch])[1], {reason: 1}, reason)
        self.assertEqual(bl.prepare([rec | dict(provenance=bl.RECONSTRUCTED)])[1], {bl.NOT_READY: 1})


def late_pair(lateness_40):
    """Bar 40 known `lateness_40` s late: 62 s -> it becomes known at 09:42:02, the same instant as bar 41 (a late batch)."""
    bars = session()
    bars[40] = bar(40, lateness=lateness_40)
    return bars


class ConcurrentDecisionTests(unittest.TestCase):
    """P1: bars that become known at the same instant make ONE decision (the newest event); ids are unique and bind the event time."""

    def test_same_instant_bars_make_one_decision_with_unique_ids(self):
        ds = build(late_pair(62))
        self.assertIsNone(at(ds, 40))                                    # superseded: not a second row at 09:42:02
        r = at(ds, 41)
        self.assertEqual(r['decision_at'], DAY + timedelta(minutes=42, seconds=2))
        self.assertEqual(r['label']['entry_at'], (DAY + timedelta(minutes=43)).isoformat())      # entry follows the SURVIVING decision
        self.assertEqual(ds.manifest['row_exclusions']['SUPERSEDED_SAME_DECISION_TIME'], 1)
        self.assertEqual(ds.manifest['decision_exclusions']['SUPERSEDED_SAME_DECISION_TIME'], 1)
        ids = [x['row_id'] for x in ds.rows]
        self.assertEqual(len(ids), len(set(ids)))
        keys = [(x['symbol'], x['decision_at']) for x in ds.rows]
        self.assertEqual(len(keys), len(set(keys)))

    def test_one_second_earlier_both_decisions_stay_distinct(self):
        ds = build(late_pair(61))                                       # 09:42:01 vs 09:42:02: two instants
        a, b = at(ds, 40), at(ds, 41)
        self.assertTrue(a and b)
        self.assertNotEqual(a['row_id'], b['row_id'])
        self.assertNotIn('SUPERSEDED_SAME_DECISION_TIME', ds.manifest['row_exclusions'])

    def test_same_instant_in_another_offset_is_the_same_canonical_row(self):
        utc = ZoneInfo('UTC')
        moved = [replace(b, event_at=b.event_at.astimezone(utc), available_at=b.available_at.astimezone(utc),
                         collected_at=b.collected_at.astimezone(utc)) for b in late_pair(62)]
        a, b = build(late_pair(62)), build(moved)
        self.assertEqual([r['row_id'] for r in a.rows], [r['row_id'] for r in b.rows])
        self.assertEqual(a.manifest['artifact_sha256'], b.manifest['artifact_sha256'])

    def test_label_known_at_is_the_last_path_arrival_and_purge_uses_it(self):
        bars = session()
        bars[62] = bar(62, lateness=100)                                 # the exit bar of row 40 (entry 42 .. exit 62) arrives late but is accepted
        r = at(build(bars), 40)
        self.assertEqual(r['label_known_at'], bar(62, lateness=100).available_at)
        self.assertGreater(r['label_known_at'], at(build(session()), 40)['label_known_at'])
        base = at(build(session()), 40)
        self.assertEqual(base['label_known_at'], bar(62).available_at)  # exit bar 62 arrives 10:03:02
        valid = DAY + timedelta(days=1, minutes=40)
        early = dict(base, label_known_at=valid + timedelta(seconds=1))
        known = dict(base, label_known_at=valid)
        self.assertEqual(rl.purge_train([early], valid), [])             # label_end passed, but the last bar was not yet known
        self.assertEqual(rl.purge_train([known], valid), [known])        # boundary: known exactly at the validation decision
        rows = [dict(base, label_known_at=base['label_end'] + timedelta(days=2))]
        self.assertEqual(bl.folds(rows + [dict(rows[0], market_date='2026-11-10', decision_at=valid, label_end=valid + timedelta(hours=1),
                                                label_known_at=valid + timedelta(hours=1))], bl.LearningConfig(min_train_dates=1))[0][0], [])


class IndexFeedTests(unittest.TestCase):
    def index(self, name='KOSPI', **kw):
        return [bar(i, 200 + i, symbol=name, **kw) for i in range(390)]

    def test_wrong_symbol_in_a_feed_is_dropped_and_never_overwrites(self):
        clean = build(session(), index_bars={'KOSPI': self.index('KOSPI')})
        mixed = self.index('KOSPI') + [bar(i, 900 - i, symbol='KOSDAQ') for i in range(390)]
        ds = build(session(), index_bars={'KOSPI': mixed})
        self.assertEqual(ds.manifest['bar_exclusions']['INDEX_SYMBOL_MISMATCH'], 390)
        self.assertEqual(at(ds, 60)['features']['kospi_ret_5'], at(clean, 60)['features']['kospi_ret_5'])
        self.assertIsNone(at(ds, 60)['features']['kosdaq_ret_5'])        # the KOSDAQ bars hidden in the KOSPI feed are NOT used as KOSDAQ
        wrong_key = build(session(), index_bars={'KOSPI': self.index('KOSDAQ')})
        self.assertEqual(wrong_key.manifest['bar_exclusions']['INDEX_SYMBOL_MISMATCH'], 390)
        self.assertIsNone(at(wrong_key, 60)['features']['kospi_ret_5'])

    def test_index_source_and_stock_symbol_rules(self):
        toss = [replace(b, source='TOSS') for b in self.index()]
        ds = build(session(), index_bars={'KOSPI': toss})
        self.assertEqual(ds.manifest['bar_exclusions']['INDEX_SOURCE_NOT_ALLOWED'], 390)
        self.assertIsNone(at(ds, 60)['features']['kospi_ret_5'])
        m = build(session() + session(symbol='KOSPI')[:3] + session(symbol='A B')[:2]).manifest
        self.assertEqual((m['bar_exclusions']['SYMBOL_IS_INDEX'], m['bar_exclusions']['SYMBOL_INVALID']), (3, 2))

    def test_delayed_index_bar_is_a_missing_feature_and_boundaries_are_kept(self):
        def kospi(**late):       # {minute: lateness seconds}; the default feed is 2 s late like the stock bars
            f = at(build(session(), index_bars={'KOSPI': [bar(i, 200 + i, symbol='KOSPI', lateness=late.get(f'm{i}', 2)) for i in range(390)]}), 60)
            return f['features']
        self.assertIsNotNone(kospi()['kospi_ret_5'])
        self.assertIsNone(kospi(m60=3)['kospi_ret_5'])                    # known 1 s after the stock decision (09:61:02): not yet known
        self.assertIsNotNone(kospi(m60=2)['kospi_ret_5'])                 # known exactly at the decision: usable
        self.assertIsNotNone(kospi(m55=120)['kospi_ret_5'])               # late by exactly max_bar_lateness_seconds: usable
        late = kospi(m55=121)                                             # known before the decision (59:xx) but later than the lateness limit
        self.assertIsNotNone(late['kospi_ret_5'])                         # a PAST index point only has to be known at the decision (history policy)
        self.assertIsNone(kospi(m60=121)['kospi_ret_5'])                  # the CURRENT index point is stale beyond the freshness limit (and not yet known)
        self.assertIsNotNone(kospi(m55=121)['ma_gap'])


class EntryAndQuarantineTests(unittest.TestCase):
    def test_missing_scheduled_entry_bar_is_no_fill_never_a_later_bar(self):
        bars = session()
        ds = build(bars[:42] + bars[43:])                                # the 09:42 bar (the scheduled entry of decision 40) is absent
        self.assertIsNone(at(ds, 40))
        self.assertGreaterEqual(ds.manifest['ex_post_exclusions']['NO_FILL_ENTRY_BAR_MISSING'], 1)
        for r in ds.rows:
            dec = r['decision_at']
            sched = dec.replace(second=0, microsecond=0) + timedelta(minutes=1)
            self.assertEqual(r['label']['entry_at'], sched.isoformat())      # every surviving row enters exactly on its scheduled minute

    def test_decision_to_entry_bars_are_part_of_the_quarantine(self):
        bars = session()
        self.assertIsNone(at(build(bars[:41] + [bar(41, volume=0)] + bars[42:]), 40))                 # 09:41 bar sits between decision and entry
        gap = build(bars[:41] + bars[42:])
        self.assertIsNone(at(gap, 40))
        self.assertEqual(gap.manifest['ex_post_exclusions']['DECISION_TO_EXIT_GAP'], 1)
        late = rl.build_dataset(bars[:41] + [bar(41, lateness=500)] + bars[42:], origin='SYNTHETIC', spec=rl.LabelSpec(overlap='keep_all', max_path_lateness_seconds=300))
        self.assertIsNone(at(late, 40))                                  # opt-in path-lateness limit rejects it (default admits it and records known_at)
        admitted = at(build(bars[:41] + [bar(41, lateness=500)] + bars[42:]), 40)
        self.assertIn('PATH_LATE_BAR_ADMITTED', admitted['quality_flags'])
        self.assertEqual(admitted['label_known_at'], max(bar(62).available_at, bar(41, lateness=500).available_at))
        anomaly = [(DAY + timedelta(minutes=41), DAY + timedelta(minutes=41, seconds=30))]
        ds = build(bars, exclude_intervals=anomaly)
        self.assertIsNone(at(ds, 40))                                    # only the decision->entry minute is anomalous
        self.assertEqual(ds.manifest['ex_post_exclusions']['LABEL_PATH_ANOMALY'], 1)
        self.assertIsNotNone(at(build(bars), 40))                        # the same row exists without the anomaly (the fixture is sensitive)

    def test_decision_time_and_ex_post_statistics_are_separate(self):
        m = build(session()).manifest
        self.assertIn('WARMUP', m['decision_exclusions'])
        self.assertNotIn('WARMUP', m['ex_post_exclusions'])
        self.assertEqual(m['ex_post_exclusions']['HORIZON_PAST_SESSION_END'], 21)      # decisions 368..388; 367 (15:08:02 -> entry 15:09 -> exit bar 15:29) is valid
        parts = Counter()
        for k in ('decision_exclusions', 'ex_post_exclusions', 'selection_exclusions'):
            parts.update(m[k])
        self.assertEqual(dict(parts), m['row_exclusions'])
        eligible = m['decision_eligible_observations']
        self.assertEqual(eligible, m['rows'] + sum(m['ex_post_exclusions'].values()) + sum(m['selection_exclusions'].values()))
        non = build(session(), spec=rl.LabelSpec()).manifest
        self.assertEqual(non['decision_eligible_observations'], eligible)    # the overlap policy never changes the decision-time universe
        self.assertGreater(non['selection_exclusions']['LABEL_HORIZON_OVERLAP'], 0)

    def test_path_gap_next_day_regressions_have_exact_counts(self):
        bars = session()
        m = build(bars[:55] + bars[56:]).manifest['row_exclusions']       # minute 55 missing
        self.assertEqual((m['LABEL_PATH_INCOMPLETE'], m['NO_FILL_ENTRY_BAR_MISSING'], m['DECISION_TO_EXIT_GAP'], m['MISSING_BAR_IN_WINDOW']),
                         (13, 1, 1, 40))
        d1, d2 = session(), session(day=DAY + timedelta(days=1))
        moved = [bar(i, 50 + i % 9, high=70, low=40) for i in range(390)]       # a very different day 1
        a, b = build(d1 + d2), build(moved + d2)
        second = lambda ds: [r for r in ds.rows if r['market_date'] == '2026-11-10']
        self.assertEqual(len(second(a)), len(second(b)))
        self.assertEqual([r['features'] for r in second(a)], [r['features'] for r in second(b)])      # no feature from the previous day
        self.assertEqual([r['label'] for r in second(a)], [r['label'] for r in second(b)])
        for r in a.rows:
            day = r['market_date']
            for k in ('decision_bar', 'entry_bar', 'horizon_exit_bar'):
                self.assertEqual(r['provenance'][k]['event_at'][:10], day)    # decision, entry and exit never leave the KST day
        # day 1 may not borrow bars from day 2: its last rows are excluded instead of reaching over
        self.assertEqual(max(r['label_end'] for r in a.rows if r['market_date'] == '2026-11-09').astimezone(KST).date().isoformat(), '2026-11-09')


class IntegrityTests(unittest.TestCase):
    def test_typed_canonical_hash_separates_decimal_str_int_float_and_naive(self):
        h = rl._h
        self.assertEqual(len({h(D('1')), h('1'), h(1), h(1.0), h(True)}), 5)
        self.assertNotEqual(h(datetime(2026, 11, 9, 9, 0)), h(datetime(2026, 11, 9, 9, 0, tzinfo=KST)))
        self.assertEqual(h(datetime(2026, 11, 9, 9, 0, tzinfo=KST)), h(datetime(2026, 11, 9, 0, 0, tzinfo=ZoneInfo('UTC'))))
        self.assertEqual(h((1, 2)), h([1, 2]))
        with self.assertRaises(TypeError):
            h({1: 'a'})
        with self.assertRaises(TypeError):
            h({'x': object()})

    def forge(self, ds, edit, recompute=True):
        """A tampered copy; with recompute=True the attacker also repairs every self-computed hash."""
        rows = [dict(r, features=dict(r['features']), label=dict(r['label']), provenance=dict(r['provenance'])) for r in ds.rows]
        m = dict(ds.manifest)
        edit(rows, m)
        if recompute:
            m['feature_sha256'] = rl._h([[r['row_id'], r['features'], r['provenance']['features_sha256']] for r in rows])
            m['label_sha256'] = rl._h([[r['row_id'], r['label'], r['provenance']['label_path_sha256'], r['label_known_at']] for r in rows])
            m['artifact_sha256'] = rl._artifact_hash(rows, m)
        return rl.ResearchDataset(tuple(rows), m, sc.ResearchResult(ds.result.contract, ds.result.evidence, m))

    def test_every_bound_part_is_checked_and_decimal_vs_str_is_tampering(self):
        ds = build(session())
        digest = ds.manifest['artifact_sha256']
        self.assertTrue(rl.verify_artifact(ds))
        self.assertTrue(rl.verify_artifact(ds, digest))
        self.assertFalse(rl.verify_artifact(ds, '0' * 64))
        self.assertFalse(rl.verify_artifact(ds, digest[:-1] + ('0' if digest[-1] != '0' else '1')))      # one character off
        def as_str(rows, m): rows[0]['features']['ma_gap'] = str(rows[0]['features']['ma_gap'])
        def feature(rows, m): rows[0]['features']['ret_short'] = D('0.5')
        def label(rows, m): rows[0]['label']['mae'] = D(0)
        def known(rows, m): rows[0]['label_known_at'] = rows[0]['label_known_at'] - timedelta(hours=1)
        def path_hash(rows, m): rows[0]['provenance']['label_path_sha256'] = 'f' * 64
        def row_spec(rows, m): rows[0]['spec_id'] = 'ls-other'
        def grade(rows, m): rows[0]['promotion_allowed'] = True
        def excl(rows, m): m['decision_exclusions'] = dict(m['decision_exclusions'], WARMUP=0)
        def contract(rows, m): m['contract'] = dict(m['contract'], label_horizon_seconds=60)
        def evidence(rows, m): m['data_evidence_missing'] = []
        def count(rows, m): m['rows'] = m['rows'] + 1
        def drop(rows, m): del rows[-1]
        for fn in (as_str, feature, label, known, path_hash, row_spec, grade, excl, contract, evidence, count, drop):
            self.assertFalse(rl.verify_artifact(self.forge(ds, fn, recompute=False)), fn.__name__)
            self.assertFalse(rl.verify_artifact(self.forge(ds, fn, recompute=True), digest), fn.__name__)

    def test_a_self_consistent_forgery_passes_only_the_internal_check_not_the_external_digest(self):
        """The artifact hashes itself: repairing the hashes after editing a label is consistent, so only an external digest catches it."""
        ds = build(session())
        forged = self.forge(ds, lambda rows, m: rows[0]['label'].update(mae=D('-0.5')))
        self.assertTrue(rl.verify_artifact(forged))                      # documented limit: internal consistency is NOT authenticity
        self.assertFalse(rl.verify_artifact(forged, ds.manifest['artifact_sha256']))
        self.assertNotEqual(forged.manifest['artifact_sha256'], ds.manifest['artifact_sha256'])

    def test_input_digest_binds_the_inputs(self):
        bars = session()
        ds = build(bars)
        self.assertEqual(ds.manifest['input_sha256'], rl.input_digest(bars))
        self.assertNotEqual(ds.manifest['input_sha256'], rl.input_digest(bars[:-1]))
        self.assertNotEqual(ds.manifest['input_sha256'], rl.input_digest([replace(bars[0], volume=D(11))] + bars[1:]))
        self.assertNotEqual(ds.manifest['input_sha256'], rl.input_digest(bars, {'KOSPI': [bar(0, symbol='KOSPI')]}))


class LabelSemanticsTests(unittest.TestCase):
    COST = D('33') / 10000

    def label(self, **mods):
        bars = session()
        for i, b in mods.items():
            bars[int(i[1:])] = b
        return at(build(bars), 40)['label']

    def test_mae_mfe_cover_entry_through_the_horizon_exit_open(self):
        lab = self.label(i62=bar(62, 90, open_=90, low=90, high=90))        # the horizon exit bar opens 10% lower
        self.assertEqual((lab['rule_exit_reason'], lab['mae'], lab['mfe']), (rl.TIME_EXIT, D('-0.1').quantize(rl.Q), D(0).quantize(rl.Q)))
        self.assertEqual((lab['mae_rule'], lab['mfe_rule']), (D('-0.1').quantize(rl.Q), D(0).quantize(rl.Q)))

    def test_rule_excursions_stop_at_the_rule_exit_horizon_excursions_do_not(self):
        lab = self.label(i50=bar(50, 100, low=97, high=100), i55=bar(55, 100, low=100, high=120))
        self.assertEqual(lab['rule_exit_reason'], rl.STOP_LOSS)
        self.assertEqual((lab['mae_rule'], lab['mfe_rule']), (D('-0.03').quantize(rl.Q), D(0).quantize(rl.Q)))
        self.assertEqual((lab['mae'], lab['mfe']), (D('-0.03').quantize(rl.Q), D('0.2').quantize(rl.Q)))     # the hindsight window goes on

    def test_rule_exit_time_basis(self):
        end = self.label(i50=bar(50, 100, low=97, high=100))                     # intrabar touch: unknown time -> bar end
        self.assertEqual((end['rule_exit_at'], end['rule_exit_time_basis']), ((DAY + timedelta(minutes=51)).isoformat(), 'BAR_END_CONSERVATIVE'))
        gap = self.label(i50=bar(50, 95, open_=95, low=95, high=95))             # the open already crossed the stop -> bar open
        self.assertEqual((gap['rule_exit_at'], gap['rule_exit_time_basis']), ((DAY + timedelta(minutes=50)).isoformat(), 'BAR_OPEN'))
        up = self.label(i50=bar(50, 110, open_=110, low=110, high=110))
        self.assertEqual((up['rule_exit_at'], up['rule_exit_price']), ((DAY + timedelta(minutes=50)).isoformat(), D(104).quantize(rl.Q)))
        touch = self.label(i50=bar(50, 100, low=100, high=105))
        self.assertEqual((touch['rule_exit_at'], touch['rule_exit_time_basis']), ((DAY + timedelta(minutes=51)).isoformat(), 'BAR_END_CONSERVATIVE'))
        timed = self.label()
        self.assertEqual((timed['rule_exit_at'], timed['rule_exit_time_basis']), (timed['horizon_exit_at'], 'BAR_OPEN'))

    def test_spec_ret_windows_and_flat_cost_are_labelled_truthfully(self):
        with self.assertRaises(sc.ContractError):
            rl.LabelSpec(ret_short=21, ret_long=20)
        rl.LabelSpec(ret_short=20, ret_long=20)                              # equal is allowed (only short > long is refused)
        itemised = build(session())
        self.assertEqual((itemised.manifest['cost_model'], at(itemised, 40)['cost_model']), ('itemised', 'itemised'))
        flat = rl.default_contract().with_changes(cost=sc.CostModel(flat_round_trip_bps=D(30)))
        ds = build(session(), spec=rl.LabelSpec(contract=flat, overlap='keep_all'))
        self.assertEqual((ds.manifest['cost_model'], at(ds, 40)['cost_model']), ('flat_round_trip_bps', 'flat_round_trip_bps'))
        self.assertEqual(at(ds, 40)['label']['cost_bps'], D(30).quantize(rl.Q))
        self.assertEqual(at(ds, 40)['label']['net_return_horizon'], (-D('0.003')).quantize(rl.Q))
        self.assertTrue(rl.verify_artifact(ds))


class CodexRemainingThreeTests(unittest.TestCase):
    """LEARN-02-RAW: the three remaining Codex findings + the causal delay policy (all synthetic, DB-free)."""

    def test_canonical_encoding_is_injective_over_tagged_look_alikes(self):
        h = rl._h
        pairs = [(D('1'), {'$dec': '1'}), (1, {'$int': '1'}), (1.5, {'$float': '1.5'}), (datetime(2026, 11, 9, 9, 0, tzinfo=KST),
                 {'$dt': datetime(2026, 11, 9, 9, 0, tzinfo=KST).isoformat()}), (datetime(2026, 11, 9, 9, 0), {'$naive_dt': '2026-11-09T09:00:00'}),
                 ({'a': 1}, {'$map': [['a', {'$int': '1'}]]}), ({'a': 1}, [['a', 1]]), ('x', {'$dec': 'x'})]
        for real, spoof in pairs:
            self.assertNotEqual(h(real), h(spoof), (real, spoof))
        self.assertEqual(h({'a': 1, 'b': D('2')}), h({'b': D('2'), 'a': 1}))           # key order never matters
        self.assertNotEqual(h({'a': D('1')}), h({'a': {'$dec': '1'}}))
        self.assertNotEqual(h({'a': D('1')}), h({'a': {'$dec': '1', 'x': 1}}))
        self.assertNotEqual(h({'$map': 1}), h({}))

    def test_every_exclusion_and_the_source_binding_are_normalised_recorded_and_hashed(self):
        bars = session()
        far = (DAY + timedelta(days=30), DAY + timedelta(days=30, minutes=5))               # touches no row at all
        utc = ZoneInfo('UTC')
        far_utc = (far[0].astimezone(utc), far[1].astimezone(utc))
        a = build(bars, exclude_intervals=[far])
        self.assertEqual(a.manifest['exclude_intervals'], [[far[0].isoformat(), far[1].isoformat()]])    # unused, still recorded, KST-normalised
        self.assertEqual(build(bars, exclude_intervals=[far_utc]).manifest['artifact_sha256'], a.manifest['artifact_sha256'])
        self.assertNotEqual(build(bars).manifest['artifact_sha256'], a.manifest['artifact_sha256'])    # the unused exclusion is bound
        two = [far, (far[0] - timedelta(days=1), far[1] - timedelta(days=1))]
        self.assertEqual(build(bars, exclude_intervals=two).manifest['artifact_sha256'], build(bars, exclude_intervals=two[::-1]).manifest['artifact_sha256'])
        forged = replace(a, manifest=dict(a.manifest, exclude_intervals=[]))
        self.assertFalse(rl.verify_artifact(forged))                                               # editing a recorded exclusion is detected
        b1 = build(bars, source_binding=dict(source_sha256='a' * 64, cohort=['AAA'], cutoff=DAY))
        b2 = build(bars, source_binding=dict(source_sha256='b' * 64, cohort=['AAA'], cutoff=DAY))
        self.assertNotEqual(b1.manifest['artifact_sha256'], b2.manifest['artifact_sha256'])
        self.assertEqual(b1.manifest['source_binding']['cohort'], ['AAA'])
        self.assertEqual(a.manifest['cohort'], ['AAA'])
        with self.assertRaises(TypeError):
            build(bars, source_binding=dict(x=object()))
        self.assertTrue(rl.verify_artifact(b1, b1.manifest['artifact_sha256']))
        self.assertFalse(rl.verify_artifact(b1, b2.manifest['artifact_sha256']))                    # external digest of ANOTHER binding is refused

    def test_close_boundary_uses_the_planned_exit_bar(self):
        ds = build(session())
        ok = at(ds, 367)                                                       # decision 15:08:02 -> entry 15:09 -> exit bar 15:29 (label ends 15:30)
        self.assertEqual(ok['decision_at'], DAY.replace(hour=15, minute=8, second=2))
        self.assertEqual((ok['label']['entry_at'], ok['label']['horizon_exit_at']),
                         (DAY.replace(hour=15, minute=9).isoformat(), DAY.replace(hour=15, minute=29).isoformat()))
        self.assertEqual(ok['label_end'], DAY.replace(hour=15, minute=30))
        self.assertIsNone(at(ds, 368))                                         # 15:09:02 -> entry 15:10 -> exit bar 15:30 does not exist in the session
        self.assertEqual(ds.manifest['ex_post_exclusions']['HORIZON_PAST_SESSION_END'], 21)
        self.assertLessEqual(max(r['label_end'] for r in ds.rows), DAY.replace(hour=15, minute=30))

    def test_delayed_bar_is_decided_at_its_real_clock_and_rows_follow_the_decision_order(self):
        bars = session()
        bars[40] = bar(40, lateness=200)                                      # bar 40 becomes known at 09:44:22, after bars 41..42 are known
        ds = rl.build_dataset(bars, origin='SYNTHETIC', spec=rl.LabelSpec(max_bar_lateness_seconds=300))   # non_overlapping
        why = ds.manifest['row_exclusions']
        self.assertIsNone(at(ds, 40))
        self.assertEqual(why['SUPERSEDED_BY_EARLIER_KNOWN_NEWER_BAR'], 1)     # not a decision at the stale clock state
        self.assertEqual(why['WINDOW_BAR_NOT_AVAILABLE_AT_DECISION'], 3)      # decisions 41..43 (before 09:44:22) did not yet know bar 40
        self.assertIsNotNone(at(ds, 44))                                      # first decision that knew the whole window; later ones overlap it
        times = [(r['market_date'], r['decision_at']) for r in ds.rows]
        self.assertEqual(times, sorted(times))                                # rows are in real decision-clock order
        for prev, cur in zip(ds.rows, ds.rows[1:]):
            self.assertGreaterEqual(cur['decision_at'], prev['label_end'])    # non-overlap judged on the decision clock
        m = ds.manifest
        self.assertEqual(m['decision_eligible_observations'], m['rows'] + sum(m['ex_post_exclusions'].values()) + sum(m['selection_exclusions'].values()))

    def test_history_only_needs_to_be_known_the_current_bar_needs_to_be_fresh(self):
        bars = session()
        bars[20] = bar(20, lateness=1800)                                     # a PAST bar that arrived 30 minutes late (known 09:51:02)
        ds = build(bars)
        self.assertIsNone(at(ds, 45))                                         # decision 09:46:02: bar 20 not yet known -> window incomplete
        r = at(ds, 60)                                                        # decision 10:01:02: bar 20 long known -> NOT rejected for its past lag
        self.assertIsNotNone(r)
        self.assertEqual(r['timing']['window_max_lateness_seconds'], 1800)
        self.assertIn('WINDOW_LATE_BAR_KNOWN_AT_DECISION', r['quality_flags'])
        self.assertNotIn('LATE_DECISION_BAR', ds.manifest['row_exclusions'])
        stale = build([bar(i, lateness=400) if i >= 100 else b for i, b in enumerate(session())])
        self.assertGreater(stale.manifest['row_exclusions']['LATE_DECISION_BAR'], 0)           # CURRENT bar beyond the 120 s default limit
        self.assertIsNone(at(stale, 120))

    def test_entry_is_strictly_after_the_decision_and_the_path_is_never_backdated(self):
        on_boundary = build([bar(i, lateness=0) for i in range(390)])        # decision exactly on a whole minute
        r = at(on_boundary, 40)
        self.assertEqual(r['decision_at'], DAY.replace(hour=9, minute=41))
        self.assertEqual(r['label']['entry_at'], DAY.replace(hour=9, minute=42).isoformat())      # NOT the 09:41 bar
        for row in on_boundary.rows:
            self.assertLess(row['decision_at'], datetime.fromisoformat(row['label']['entry_at']))
        bars = session()
        bars[55] = bar(55, lateness=5000)                                     # a FUTURE path bar observed 83 minutes late
        late = at(build(bars), 40)
        self.assertEqual(late['label_known_at'], bar(55, lateness=5000).available_at)
        self.assertGreater(late['label_known_at'], late['label_end'])
        self.assertEqual(late['timing']['path_max_lateness_seconds'], 5000)
        self.assertIn('PATH_LATE_BAR_ADMITTED', late['quality_flags'])
        nxt = DAY + timedelta(days=1, hours=1)
        self.assertEqual(rl.purge_train([late], nxt), [late])                 # known (11:19) before the next day's decision
        self.assertEqual(rl.purge_train([dict(late, label_known_at=nxt + timedelta(seconds=1))], nxt), [])      # known only after it: purged
        self.assertEqual(rl.purge_train([late], late['label_known_at']), [])  # same market date never trains
        with self.assertRaises(sc.ContractError):
            rl.LabelSpec(max_path_lateness_seconds=-1)

    def test_candidate_grid_keeps_wait_and_eligibility_is_independent_of_labelability(self):
        ds = build(session(lambda i: 100 if i < 50 else 100 + (i - 50)))
        flags = {r['features']['ref_ma_cross_up'] for r in ds.rows}
        self.assertEqual(flags, {True, False})                                # WAIT rows (no cross) and entry-reference rows live in one grid
        short = build(session()[:200])                                         # the future is cut: fewer rows are labelable ...
        full = build(session())
        self.assertGreater(short.manifest['ex_post_exclusions'].get('DECISION_TO_EXIT_GAP', 0) + short.manifest['ex_post_exclusions'].get('LABEL_PATH_INCOMPLETE', 0)
                           + short.manifest['ex_post_exclusions'].get('NO_FILL_ENTRY_BAR_MISSING', 0), 0)
        n = short.manifest['decision_eligible_observations']
        self.assertGreater(full.manifest['decision_eligible_observations'], n)   # ... while decision-time eligibility is computed from the past only
        trunc = build(session()[:300])
        prefix = lambda d: [r['features'] for r in d.rows if r['decision_at'] < DAY + timedelta(minutes=150)]
        self.assertEqual(prefix(trunc), prefix(full))                         # features never depend on later bars


class FormalPromotionClosedTests(unittest.TestCase):
    def test_no_dataset_or_self_declared_approval_promotes(self):
        from types import SimpleNamespace
        ds = build(session())
        c = ds.result.contract
        approved = SimpleNamespace(contract=c, evidence=sc.DataEvidence(True, True, True, True), research_only=False, data_grade=sc.FORMAL,
                                   promotion_basis='approved by the owner', artifact_contract_id=ds.manifest['contract_id'])
        with self.assertRaises(sc.ResearchOnlyError):
            sc.assert_promotable(approved)
        with self.assertRaises(sc.ContractError):
            sc.assert_promotable(SimpleNamespace(**{**vars(approved), 'promotion_basis': ' '}))
        self.assertFalse(ds.promotion_allowed)


class BaselinePrepareSafetyTests(unittest.TestCase):
    def rec(self, **patch):
        from auto_trader.paper_mvp_signals import LONG, Signal
        at_ = datetime(2026, 11, 2, 9, 10, tzinfo=KST)
        path = [(at_ + timedelta(minutes=m), D(100)) for m in (1, 21)]
        r = bl.record_from_signal('A', 'SCALP', Signal(LONG, facts={}), at_, provenance=bl.SYNTHETIC, universe_pit=True, price_basis='ADJUSTED',
                                  calendar_verified=True, path=path)
        return r | patch

    def test_mixed_naive_and_aware_times_do_not_crash_and_are_excluded(self):
        cfg = bl.LearningConfig(cost_bps=D(0))
        good = self.rec()
        naive = self.rec(decision_at=datetime(2026, 11, 2, 9, 5), available_at=datetime(2026, 11, 2, 9, 5), candidate_id='n')
        half = self.rec(available_at=datetime(2026, 11, 2, 9, 0), candidate_id='h')               # aware decision, naive availability
        rows, why = bl.prepare([naive, good, half], cfg)
        self.assertEqual((len(rows), why), (1, {'FEATURES_NOT_AVAILABLE_AT_DECISION': 2}))
        self.assertEqual(bl.prepare([good, naive], cfg)[0][0]['candidate_id'], bl.prepare([naive, good], cfg)[0][0]['candidate_id'])

    def test_path_none_generator_and_missing_features_are_blocked_without_consuming(self):
        cfg = bl.LearningConfig(cost_bps=D(0))
        gen = (p for p in self.rec()['path'])
        for patch in (dict(path=None), dict(path=gen), dict(path='abc'), dict(features=None)):
            rows, why = bl.prepare([self.rec(**patch)], cfg)
            self.assertEqual((rows, why), ([], {'PATH_OR_FEATURES_NOT_A_SEQUENCE': 1}), str(patch))
        self.assertEqual(len(list(gen)), 2)                              # the generator was never iterated (no half-consumed state)
        self.assertEqual(len(bl.prepare([self.rec(path=tuple(self.rec()['path']))], cfg)[0]), 1)       # tuple still fine


if __name__ == '__main__':
    unittest.main()
