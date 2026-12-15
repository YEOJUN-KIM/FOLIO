"""LEARN-03 L2: minimal research-only end-to-end run: RAW snapshot -> research labels -> ONE basic model -> comparison with the
existing MA10/40 rule and no-trade on the SAME held-out sample. Aggregate summary only (no raw rows, no model file, no promotion).

Real read (`read_snapshot_rows`) uses the app's normal `database.connect()` in a REPEATABLE READ READ ONLY transaction with a 30 s
statement timeout, checks the settings with SHOW before any SELECT, and always rolls back and closes. It never writes. The analysis
(`run_study`) is pure and unit-testable on synthetic bars.

Everything here is RESEARCH_ONLY: fixed selected cohort, observed days only, observed-at (= collected-at) proxy for availability,
unverified costs, unknown calendar / adjustment / provider semantics, index feeds unused. Label-sample sums are NOT portfolio returns.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from . import raw_snapshot as rs
from . import research_labels as rl

KST = ZoneInfo('Asia/Seoul')
START = datetime(2026, 10, 2, 0, 0, tzinfo=KST)
END = datetime(2026, 12, 8, 0, 0, tzinfo=KST)
SNAPSHOT_ID = 'LEARN-02-RAW-L2:TOSS1m:2026-10-02..2026-12-07KST:collected<2026-12-08KST'   # unchanged: it is bound into the digest
EXPECTED = dict(stock_rows=231330, index_rows=20908, runs=11903,
                legacy_stock='d6fdca30b83ad7ef7cdbd6a36db0f2df364e8ee300300daef441369c08720437',
                legacy_index='14ff322423ed89727c7b1655703c29b0e150c8a9f2a5775a4ae4d7c64a2b2628',
                typed='b9f5891ed4746b612188ff6b830b0942640b0cbad5c2dbfd8eaaa9270024fd10', cohort_size=22)
# Previously reported anomaly days (cause unconfirmed): whole KST days are excluded, explicitly recorded in the manifest.
EXCLUDED_DAYS = ((datetime(2026, 10, 15, tzinfo=KST), datetime(2026, 10, 16, tzinfo=KST)),
                 (datetime(2026, 11, 6, tzinfo=KST), datetime(2026, 11, 7, tzinfo=KST)))
MODEL_FEATURES = ('ma_gap', 'ma_slope', 'ret_short', 'ret_long', 'atr_pct', 'volume_ratio', 'minutes_since_open')   # no index features
TRAIN_DAY_FRACTION = 0.7
THRESHOLD = 0.5            # fixed, not tuned
MIN_TRAIN, MIN_TEST = 200, 100
COLS = 'source, {key}, interval, event_at, available_at, collected_at, open_price, high_price, low_price, close_price, volume, collection_run_id'


def read_snapshot_rows() -> tuple:
    """-> (stock rows, index rows, proof). Read-only; rollback + close in finally."""
    from ..database import connect          # the app's normal connection path (no .env access here)
    proof = {}
    conn = connect()
    conn.autocommit = True
    try:
        conn.execute('BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY')
        conn.execute("SET LOCAL statement_timeout='30s'")
        got = tuple(conn.execute(f'SHOW {n}').fetchone()[n] for n in ('transaction_read_only', 'transaction_isolation', 'statement_timeout'))
        proof.update(transaction_read_only=got[0], transaction_isolation=got[1], statement_timeout=got[2])
        if got != ('on', 'repeatable read', '30s'):
            raise SystemExit(f'SAFE CONDITIONS FAILED: {proof}')
        out = {}
        for kind, table, key, src, extra in (('stock', 'ml_raw_candles', 'symbol', 'TOSS', ''),
                                             ('index', 'ml_market_indicator_candles', 'indicator', 'TOSS_MARKET_INDICATOR',
                                              " AND indicator IN ('KOSPI','KOSDAQ')")):
            out[kind] = conn.execute(f'SELECT {COLS.format(key=key)} FROM {table} WHERE source = %s AND interval = %s AND event_at >= %s '
                                     f'AND event_at < %s AND collected_at < %s{extra}', (src, '1m', START, END, END)).fetchall()
        return out['stock'], out['index'], proof
    finally:
        try:
            conn.execute('ROLLBACK')
            proof['rolled_back'] = True
        finally:
            conn.close()
            proof['closed'] = bool(conn.closed)


def bind_snapshot(stock_rows, index_rows, expected=EXPECTED) -> tuple:
    """Verify the externally recorded digests/counts and adapt. Any difference raises (stop: no label admission for this data)."""
    legacy = {}
    for kind, rows, want in (('stock', stock_rows, expected['legacy_stock']), ('index', index_rows, expected['legacy_index'])):
        legacy[kind] = any(rs.legacy_digest(rows, kind, time_spec=t, z_suffix=z) == want for t in ('microseconds', 'auto') for z in (False, True))
    if not all(legacy.values()):
        raise rs.SnapshotRejected(f'legacy source digest differs from the recorded one: {legacy}')
    cohort = tuple(sorted({r['symbol'] for r in stock_rows}))
    if len(cohort) != expected['cohort_size']:
        raise rs.SnapshotRejected(f'cohort size {len(cohort)} != {expected["cohort_size"]}')
    ap = rs.SnapshotApproval(snapshot_id=SNAPSHOT_ID, stock_source='TOSS', index_source='TOSS_MARKET_INDICATOR', interval='1m', cohort=cohort,
                             index_symbols=('KOSDAQ', 'KOSPI'), event_start=START, event_end=END, collected_cutoff=END,
                             expected_stock_rows=expected['stock_rows'], expected_index_rows=expected['index_rows'], expected_run_count=expected['runs'])
    return rs.adapt_snapshot(list(stock_rows) + list(index_rows), ap, expected['typed']), legacy


def _f(x) -> float:
    return float(x) if isinstance(x, Decimal) else float(x)


def _policy(rows) -> dict:
    n = len(rows)
    if n == 0:
        return dict(entries=0, mean_net_bps=None, sum_net_bps=0.0, win_rate=None)
    r = [_f(x['label']['net_return_rule']) * 1e4 for x in rows]
    return dict(entries=n, mean_net_bps=round(sum(r) / n, 2), sum_net_bps=round(sum(r), 1),
                win_rate=round(sum(x['label']['y_rule'] for x in rows) / n, 4))


def run_study(rows) -> dict:
    """rows (research dataset rows) -> aggregate comparison. Chronological day split + purge; one fixed logistic regression."""
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    rows = sorted(rows, key=lambda r: (r['decision_at'], r['symbol']))
    days = sorted({r['market_date'] for r in rows})
    if len(days) < 4:
        return dict(status='INSUFFICIENT_DATA', reason=f'only {len(days)} market days')
    cut = max(1, min(len(days) - 1, int(len(days) * TRAIN_DAY_FRACTION)))
    train_days, test_days = set(days[:cut]), set(days[cut:])
    test = [r for r in rows if r['market_date'] in test_days]
    first_test = min(r['decision_at'] for r in test)
    train = [r for r in rl.purge_train(rows, first_test) if r['market_date'] in train_days]       # label already known at the first test decision
    if len(train) < MIN_TRAIN or len(test) < MIN_TEST:
        return dict(status='INSUFFICIENT_DATA', reason=f'train {len(train)} / test {len(test)} rows')
    if any(r['features'][n] is None for r in train + test for n in MODEL_FEATURES):
        return dict(status='INSUFFICIENT_DATA', reason='unexpected missing model feature')
    X = lambda rs_: [[_f(r['features'][n]) for n in MODEL_FEATURES] for r in rs_]
    y = lambda rs_: [r['label']['y_rule'] for r in rs_]
    ytr, yte = y(train), y(test)
    if len(set(ytr)) < 2:
        return dict(status='INSUFFICIENT_DATA', reason='single class in train')
    model = make_pipeline(StandardScaler(), LogisticRegression(class_weight='balanced', max_iter=1000, random_state=17))
    model.fit(X(train), ytr)
    proba = model.predict_proba(X(test))[:, 1]
    picked = [r for r, p in zip(test, proba) if p >= THRESHOLD]
    ma = [r for r in test if r['features']['ref_ma_cross_up']]
    auc = roc_auc_score(yte, proba) if len(set(yte)) == 2 else None
    majority = max(sum(yte), len(yte) - sum(yte)) / len(yte)
    acc = sum(int(p >= THRESHOLD) == t for p, t in zip(proba, yte)) / len(yte)
    return dict(
        status='OK', model='StandardScaler+LogisticRegression(class_weight=balanced, threshold 0.5, no tuning)', features=list(MODEL_FEATURES),
        label='y_rule = net_return_rule > 0 (stop 2% / take 4% / 20-min horizon, round-trip cost deducted)',
        split=dict(train_days=[days[0], days[cut - 1], len(train_days)], test_days=[days[cut], days[-1], len(test_days)],
                   train_rows_after_purge=len(train), purged_rows=sum(1 for r in rows if r['market_date'] in train_days) - len(train), test_rows=len(test),
                   train_positive_rate=round(sum(ytr) / len(ytr), 4), test_positive_rate=round(sum(yte) / len(yte), 4)),
        test_metrics=dict(roc_auc=None if auc is None else round(auc, 4), accuracy=round(acc, 4), majority_class_accuracy=round(majority, 4),
                          model_entry_rate=round(len(picked) / len(test), 4)),
        policies_on_same_test_sample=dict(no_trade=dict(entries=0, mean_net_bps=0.0, sum_net_bps=0.0, win_rate=None), ma10_40_cross_up=_policy(ma),
                                          model_p_ge_0_5=_policy(picked), reference_enter_every_row=_policy(test)),
        note='Label-sample statistics (per-symbol non-overlapping simulated entries, cost deducted once); NOT a portfolio return, no capital/sizing/'
             'concurrency modelled. Research illustration only; no profit claim, no promotion.')


def run_real() -> dict:
    stock_rows, index_rows, proof = read_snapshot_rows()
    snap, legacy = bind_snapshot(stock_rows, index_rows)
    ds = rs.build_raw_research_dataset(snap, EXPECTED['typed'], exclude_intervals=EXCLUDED_DAYS)
    m = ds.manifest
    study = run_study(ds.rows)
    return dict(
        mode=rs.RESEARCH_MODE, data_grade=m['data_grade'], promotion_allowed=False, label_admission_gate=rs.label_admission(snap)['status'],
        read=dict(proof, stock_rows=len(stock_rows), index_rows=len(index_rows), legacy_digest_match=legacy, typed_digest=EXPECTED['typed'],
                  window_kst='2026-10-02..2026-12-07', collected_before='2026-12-08T00:00+09:00'),
        cohort=len(m['cohort']), excluded_days=['2026-10-15', '2026-11-06'], freshness_assumption_seconds=m['spec']['max_bar_lateness_seconds'],
        index_features_used=False, dataset=dict(rows=m['rows'], decision_eligible=m['decision_eligible_observations'], decision_exclusions=m['decision_exclusions'],
                                                ex_post_exclusions=m['ex_post_exclusions'], selection_exclusions=m['selection_exclusions'],
                                                artifact_sha256=m['artifact_sha256'], contract_id=m['contract_id']),
        study=study, unverified=m['assumptions'] + ['cost model unverified', 'calendar / PIT universe / adjustment / provider time / index semantics unknown'])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='Research-only RAW -> labels -> basic model -> baseline comparison (read-only DB).')
    ap.add_argument('--summary-out', help='optional path for the aggregate JSON summary')
    a = ap.parse_args(argv)
    text = json.dumps(run_real(), indent=1, ensure_ascii=False, default=str)
    if a.summary_out:
        with open(a.summary_out, 'w', encoding='utf-8') as fh:
            fh.write(text + '\n')
    print(text)
    return 0


if __name__ == '__main__':
    sys.exit(main())
