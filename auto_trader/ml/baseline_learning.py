"""LEARN-01: offline / PAPER-shadow learning input + walk-forward check for the Baseline v1 decisions (BUY / WATCH candidates).

Pure functions: no DB, no network, no orders, no clock, no engine. It never promotes a model: `promotion` is always NONE and a
failed / unprovable run keeps the baseline. Reuses `paper_mvp_signals` (the Baseline v1 `Signal`), `first_experiment.make_models`
(train-only imputer + scaler pipelines), `first_experiment.chronological_folds`-style whole-date expanding folds with an outcome-end
purge, and `data_readiness.digest` / `encode` (hashing).

Label policy: ONE target definition for every row = counterfactual net return of "enter at the first observed price strictly after
`decision_at`, leave at the first observed price >= entry + horizon", minus an explicit round-trip cost. A BUY the baseline really
filled and a WATCH it declined are labelled the same way; the real fill/profit, if any, is kept in `realized_net_return` for
reporting only and is never a target or a feature.
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Mapping

from .data_readiness import digest, encode, KST
from .first_experiment import make_models
from .. import strategy_contract as sc
from ..paper_mvp_signals import LONG, NONE, UNAVAILABLE, Signal

VERSION = 'baseline-learning-v1'
SEED = 17
RECORDED, RECONSTRUCTED, SYNTHETIC = 'RECORDED_PRE_RISK', 'RECONSTRUCTED', 'SYNTHETIC'
NOT_READY = 'CANDIDATE_RECONSTRUCTION_NOT_READY'     # same blocker name as first_experiment; never bypassed here
FEATURES = ('s_orb', 's_vwap', 's_rel_volume', 's_spread', 'atr_1m', 'trend_up', 'relative_strength', 'reversal_return',
            'catr', 'is_swing')
# Round-trip cost (fees + sell tax + slippage) in bps. UNVERIFIED assumption, carried into the manifest; the caller should override.
COST_BPS_ASSUMED = Decimal(30)


@dataclass(frozen=True)
class LearningConfig:
    horizon: timedelta = timedelta(minutes=20)
    max_entry_delay: timedelta = timedelta(minutes=5)
    cost_bps: Decimal = COST_BPS_ASSUMED
    min_train_dates: int = 5
    min_train_rows: int = 30
    min_valid_rows: int = 20
    threshold: float = 0.5
    min_margin: float = 0.0     # ML filter must beat the baseline mean net return by MORE than this to be called "better"


def config_from_contract(contract: sc.StrategyContract, base: LearningConfig | None = None) -> LearningConfig:
    """Learning config from the shared contract: horizon, entry delay and the round-trip cost (`CostModel.round_trip_bps`, flat or
    itemised, so the same itemised cost a backtest uses gives the same bps here). Undefined fields keep `base`."""
    if contract.execution not in (None, 'next_observation'):
        raise sc.ContractError('learning labels enter at the first observed price after the decision (next_observation, any '
                               f'observation up to max_entry_delay); execution {contract.execution!r} (e.g. the backtest '
                               'next_open bar-open rule) is not modelled')
    base = base or LearningConfig()
    return LearningConfig(**{**base.__dict__, **{k: v for k, v in dict(
        horizon=timedelta(seconds=contract.label_horizon_seconds) if contract.label_horizon_seconds else None,
        max_entry_delay=timedelta(seconds=contract.max_entry_delay_seconds) if contract.max_entry_delay_seconds else None,
        cost_bps=contract.cost.round_trip_bps if contract.cost else None).items() if v is not None}})


def code_sha256() -> str:
    """Fingerprint of the code that decides a learning result (labels, folds, models, signals, hashing, contract). Fail closed."""
    here = Path(__file__)
    return sc.code_fingerprint([here, here.with_name('first_experiment.py'), here.with_name('data_readiness.py'),
                                here.parents[1] / 'strategy_contract.py', here.parents[1] / 'paper_mvp_signals.py'])


def _num(x):
    if x is None or isinstance(x, bool):
        return None if x is None else float(x)
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if v == v and abs(v) != float('inf') else None


def record_from_signal(symbol, kind, signal: Signal, decision_at, *, available_at=None, path=(), provenance=RECORDED,
                       universe_pit=False, price_basis=None, calendar_verified=False, realized_net_return=None, run_id=None):
    """Adapter: one Baseline v1 `Signal` (scalp or swing) -> learning record. LONG = baseline BUY candidate, NONE = WATCH (declined).
    UNAVAILABLE is "uncertain": no candidate, so None. SELL (lot exits) has no signal object and is not labelled in this version."""
    if signal.state == UNAVAILABLE:
        return None
    facts, comp = signal.facts or {}, (signal.facts or {}).get('components', {})
    pick = lambda k: {LONG: 1.0, NONE: 0.0}.get(comp.get(k, {}).get('state'))
    feats = dict(s_orb=pick('orb'), s_vwap=pick('vwap'), s_rel_volume=pick('rel_volume'), s_spread=pick('spread'),
                 atr_1m=_num(facts.get('atr_1m')), trend_up=_num(facts.get('trend_up')),
                 relative_strength=_num(facts.get('relative_strength')), reversal_return=_num(facts.get('reversal_return')),
                 catr=_num(facts.get('catr')), is_swing=1.0 if kind == 'SWING' else 0.0)
    return dict(candidate_id=f'{run_id}:{kind}:{symbol}:{decision_at.isoformat()}', symbol=symbol, strategy_kind=kind,
                baseline_version='BASELINE_V1', baseline_action='BUY' if signal.state == LONG else 'WATCH',
                decision_at=decision_at, available_at=available_at or decision_at, provenance=provenance,
                universe_pit=universe_pit, price_basis=price_basis, calendar_verified=calendar_verified,
                features=feats, path=list(path), realized_net_return=realized_net_return)


def _record_key(r):
    """Total order that never compares naive with aware times (those records sort last and are excluded later)."""
    at = r.get('decision_at') if isinstance(r, Mapping) else None
    aware = isinstance(at, datetime) and at.utcoffset() is not None
    return (0, at.timestamp()) if aware else (1, 0.0), str(r.get('symbol')), str(r.get('strategy_kind', ''))


def prepare(records, cfg: LearningConfig = LearningConfig()):
    """records -> (rows, exclusions). Every drop is counted by reason; nothing is silently repaired or invented."""
    rows, why = [], Counter()
    cost = float(cfg.cost_bps) / 10000
    for r in sorted(records, key=_record_key):
        at, avail = r.get('decision_at'), r.get('available_at')
        if r.get('provenance') == RECONSTRUCTED:
            why[NOT_READY] += 1                                  # flat/close replay is a diagnostic, not a candidate truth
        elif r.get('provenance') not in (RECORDED, SYNTHETIC):
            why['PROVENANCE_UNKNOWN'] += 1
        elif r.get('baseline_action') not in ('BUY', 'WATCH'):
            why['ACTION_NOT_LABELED_IN_V1'] += 1                 # SELL: avoided-loss label not defined yet
        elif not (isinstance(at, datetime) and at.utcoffset() is not None and isinstance(avail, datetime)
                  and avail.utcoffset() is not None and avail <= at):
            why['FEATURES_NOT_AVAILABLE_AT_DECISION'] += 1       # naive times or data that arrived after the decision
        elif r.get('universe_pit') is not True:                  # strict bool: 'false' / 1 / 'yes' are not evidence (never coerced)
            why['UNIVERSE_NOT_POINT_IN_TIME'] += 1               # survivorship: universe must be the one known at decision time
        elif r.get('price_basis') != 'ADJUSTED':
            why['PRICE_BASIS_UNVERIFIED'] += 1                   # splits / dividends not proven adjusted
        elif r.get('calendar_verified') is not True:
            why['CALENDAR_UNVERIFIED'] += 1
        elif not isinstance(r.get('path'), (list, tuple)) or not isinstance(r.get('features'), Mapping):
            why['PATH_OR_FEATURES_NOT_A_SEQUENCE'] += 1          # None / a one-shot generator / missing features: never iterated or guessed
        elif not all(isinstance(p, (tuple, list)) and len(p) == 2 and isinstance(p[0], datetime) and p[0].utcoffset() is not None
                     for p in r['path']):
            why['PATH_TIME_UNKNOWN'] += 1                        # label path points need an exact (timezone-aware) time; never guessed
        else:
            path = sorted((p for p in r['path'] if _num(p[1]) is not None and _num(p[1]) > 0), key=lambda p: p[0])
            entry = next((p for p in path if p[0] > at), None)   # strictly after the decision: no same-bar fill
            if entry is None or entry[0] - at > cfg.max_entry_delay:
                why['NO_ENTRY_PRICE'] += 1
                continue
            exit_ = next((p for p in path if p[0] >= entry[0] + cfg.horizon), None)
            if exit_ is None:
                why['FUTURE_PATH_INCOMPLETE'] += 1
                continue
            net = float(exit_[1]) / float(entry[1]) - 1 - cost
            rows.append(dict(r, entry_at=entry[0], label_end=exit_[0], net_return=net, y=int(net > 0),
                             market_date=at.astimezone(KST).date().isoformat(),
                             x=[_num(r['features'].get(f)) for f in FEATURES]))
    # label-horizon overlap: per symbol+kind keep a candidate only if the previous kept label has already ended
    kept, ends = [], {}
    for row in rows:
        k = (row['symbol'], row['strategy_kind'])
        if k in ends and row['decision_at'] < ends[k]:
            why['LABEL_HORIZON_OVERLAP'] += 1
            continue
        ends[k] = row['label_end']
        kept.append(row)
    return kept, dict(why)


def folds(rows, cfg: LearningConfig = LearningConfig()):
    """Whole-date expanding walk-forward; train rows must have label_end (and `label_known_at`, when a row has one) <= first validation decision (purge)."""
    days = sorted({r['market_date'] for r in rows})
    out = []
    for i in range(cfg.min_train_dates, len(days)):
        valid = [j for j, r in enumerate(rows) if r['market_date'] == days[i]]
        start = min(rows[j]['decision_at'] for j in valid)
        train = [j for j, r in enumerate(rows)
                 if r['market_date'] < days[i] and max(r['label_end'], r.get('label_known_at', r['label_end'])) <= start]
        out.append((train, valid))
    return out


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def run(records, cfg: LearningConfig = LearningConfig()):
    """Prepare, walk-forward score, compare with the baseline. Returns the result dict (see `write_result`). Never promotes."""
    rows, why = prepare(records, cfg)
    synthetic = any(r['provenance'] == SYNTHETIC for r in rows)
    result = dict(learning_version=VERSION, contract_id=sc.from_learning_config(cfg).contract_id, seed=SEED, features=list(FEATURES), exclusions=why, input_records=len(records),
                  usable_rows=len(rows), synthetic=synthetic, promotion='NONE', keep_baseline=True, trained=False,
                  config=dict(horizon_minutes=cfg.horizon.total_seconds() / 60, cost_bps=cfg.cost_bps, cost_bps_verified=False,
                              max_entry_delay_minutes=cfg.max_entry_delay.total_seconds() / 60, threshold=cfg.threshold,
                              min_train_dates=cfg.min_train_dates, min_train_rows=cfg.min_train_rows,
                              min_valid_rows=cfg.min_valid_rows, min_margin=cfg.min_margin),
                  target='net_return = exit/entry-1-cost > 0 (counterfactual, identical for BUY and WATCH)',
                  label_semantics=dict(entry='next observed price strictly after decision (simulated, not a real fill)',
                                       exit='fixed horizon, no take-profit/stop-loss/holding-day rule',
                                       cost='round-trip bps subtracted once from the gross return (not per leg)'),
                  data_grade=sc.RESEARCH_ONLY, promotion_allowed=False, research_only=True,
                  entry_model='next_observation',
                  input_hash=digest(list(records)),      # includes each record's price path: another path -> another hash
                  code_sha256=code_sha256(),
                  evidence='SYNTHETIC_PLUMBING_ONLY' if synthetic else 'RECORDED_BASELINE_V1')
    actions = Counter(r['baseline_action'] for r in rows)
    result['action_counts'] = dict(actions)
    if not rows:
        return dict(result, status='NOT_READY', reason=next(iter(sorted(why, key=why.get, reverse=True)), 'NO_RECORDS'))
    if not actions['WATCH'] or not actions['BUY']:
        return dict(result, status='NOT_READY', reason='SELECTION_BIAS_NEED_BOTH_BUY_AND_WATCH')
    oof = {}
    fitted = 0
    from numpy import array
    from sklearn.base import clone
    model = make_models()['logistic_regression']
    for train, valid in folds(rows, cfg):
        ytr = [rows[j]['y'] for j in train]
        if len(train) < cfg.min_train_rows or len(valid) < cfg.min_valid_rows or len(set(ytr)) < 2:
            continue
        fit = clone(model).fit(array([[float('nan') if v is None else v for v in rows[j]['x']] for j in train]), ytr)
        probs = fit.predict_proba(array([[float('nan') if v is None else v for v in rows[j]['x']] for j in valid]))[:, 1]
        oof.update(zip(valid, (float(p) for p in probs)))
        fitted += 1
    if not oof:
        return dict(result, status='NOT_READY', reason='INSUFFICIENT_WALK_FORWARD_DATA')
    scored = [rows[j] for j in sorted(oof)]
    base = [r['net_return'] for r in scored if r['baseline_action'] == 'BUY']
    pick = [r['net_return'] for j, r in zip(sorted(oof), scored) if oof[j] >= cfg.threshold and r['baseline_action'] == 'BUY']
    allc = [r['net_return'] for r in scored]
    watch = [r['net_return'] for r in scored if r['baseline_action'] == 'WATCH']
    better = bool(pick) and bool(base) and _mean(pick) - _mean(base) > cfg.min_margin and len(pick) >= cfg.min_valid_rows
    # ML is only a FILTER of baseline BUYs here (it can lower exposure, never create an entry); WATCH rows are scored for the
    # selection-bias report, not traded.
    return dict(result, trained=True, status='SYNTHETIC_ONLY' if synthetic else 'SHADOW_EVALUATED', folds_fitted=fitted,
                scored_rows=len(scored), reason=None,
                metrics=dict(baseline_buy_n=len(base), baseline_buy_mean_net=_mean(base),
                             ml_filtered_buy_n=len(pick), ml_filtered_buy_mean_net=_mean(pick),
                             watch_counterfactual_n=len(watch), watch_counterfactual_mean_net=_mean(watch),
                             all_candidates_mean_net=_mean(allc)),
                ml_beats_baseline=better and not synthetic,
                keep_baseline=True,      # keeping the baseline is the default; promotion needs a separate user-approved step
                note='Candidate-level means; overlapping candidates are not a portfolio return, MDD or CAGR.')


def write_result(result, out_dir):
    """Reproducible record in the existing experiment-artifact style (manifest + metrics JSON). No model binary, no registry write."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'learning-result.json').write_text(json.dumps(result, default=encode, ensure_ascii=False, indent=2, sort_keys=True) + '\n',
                                              encoding='utf-8')
    return out / 'learning-result.json'
