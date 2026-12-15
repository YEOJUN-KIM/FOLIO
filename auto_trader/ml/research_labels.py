"""LEARN-02: pure RESEARCH-ONLY feature/label dataset builder for single-strategy improvement.

Pure: no DB, no network, no clock, no engine, no orders, no model training. It reads nothing itself; the caller hands in bars.
Version 1 accepts SYNTHETIC fixtures only: real RAW is refused (`ResearchOnlyError`) until available-time, source, calendar, universe
and adjustment are verified. Every output is RESEARCH_ONLY / promotion_allowed=False and there is no path to `assert_promotable`.

What one row is
  * an OBSERVATION: one completed 1-minute bar of one symbol on one KST day after the warm-up. Entry candidates and "wait" cases are
    the same kind of row (no action is baked in); the old MA10/40 cross is only a `ref_*` comparison column, never eligibility.
  * decision_at = the bar's `available_at` (the moment it was known). Features use ONLY bars with available_at <= decision_at
    (point in time), the same KST day, contiguous 1-minute bars, positive volume.
  * the label is a hindsight counterfactual on later bars, kept apart from the features (`features` vs `label`, separate hashes):
    entry = open of the first bar strictly after decision_at (within max_entry_delay, bar known within `entry_expiry_seconds`),
    simulated, never a claimed real fill. Same-day only: no overnight holding, no carry over.
      - entry timing: the SCHEDULED entry bar is the first whole minute after the decision. If that bar is missing the row is NO_FILL;
        a later bar is never used instead. The whole span decision-bar..horizon-exit must be contiguous, un-late, positive-volume
        and outside every anomaly interval, otherwise the row is excluded (quarantined).
      - fixed horizon: exit at the open of the bar `label_horizon_seconds` after the entry bar (time exit), net of the contract cost.
      - contract rule: stop-loss / take-profit / time exit. Bar by bar from the entry bar: if low <= stop -> STOP_LOSS (also when the
        same bar touches the take-profit: stop first), at min(open, stop) (a gap down exits at the worse open); else if high >= take
        -> TAKE_PROFIT at the take price (a gap up gets no better price); else TIME_EXIT at the horizon bar open.
        `rule_exit_at` is the earliest instant the exit is knowable on 1-minute bars: the bar OPEN when the open already crosses the
        level (gap), otherwise the bar END (the intrabar touch time is unknown); a time exit is the horizon bar open. See
        `rule_exit_time_basis`.
      - MAE / MFE (`mae`/`mfe`): worst / best price from the entry open through the horizon exit open (entry bar..bar before the
        horizon bar by low/high, plus the horizon exit open) relative to the entry price, gross, before cost. `mae_rule`/`mfe_rule`:
        the same but only up to the rule exit (the bars held under the stop/take rule, plus the rule exit price).
      - cost: contract round-trip bps subtracted once (an unverified assumption, not a measured fill cost). `cost_model` says whether
        the contract cost is 'itemised' or one 'flat_round_trip_bps' amount.
  * overlap: labels of one symbol that overlap in time are handled by `overlap` ('non_overlapping' keeps a row only if the previous kept
    label already ended; 'keep_all' keeps all and flags `overlaps_previous`). Rows carry `market_date`, `decision_at`, `label_end`, so
    `baseline_learning.folds` / `purge_train` (time-ordered purge: train label_end <= first validation decision) apply unchanged.
Every exclusion is counted by reason (bar level, symbol-day level, observation level); nothing is repaired or invented. Observation
exclusions are split in the manifest: `decision_exclusions` (knowable at the decision clock: the decision-time eligible universe),
`ex_post_exclusions` (labelability: unknowable at decision time, attrition statistics only, never a feature or a filter) and
`selection_exclusions` (overlap sampling policy).

Clock and ids: all times are aware and normalised to KST. Bars of one symbol that become known at the same instant (a late batch)
make only ONE decision: the one of the latest event bar (the others are `SUPERSEDED_SAME_DECISION_TIME`). `row_id` binds symbol, decision
instant AND decision-bar event time. `label_known_at` = max `available_at` over the label path; `purge_train` uses it, so a label whose
last bar arrived late is not trained on before it was known.

Integrity: hashes use a typed canonical encoding (a Decimal and a str never collide). `verify_artifact` checks the INTERNAL consistency
of rows / manifest / result (and an EXTERNAL expected digest when one is given). A digest the artifact computed about itself proves
neither who produced it nor that the source data was real: only an expected digest recorded outside this artifact can bind it.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

from .. import strategy_contract as sc
from .data_pipeline import RawCandle

D = Decimal
KST = ZoneInfo('Asia/Seoul')
VERSION = 'research-labels-v1'
SYNTHETIC = 'SYNTHETIC'
REAL_RAW = 'REAL_RAW'
RAW_RESEARCH = 'RAW_RESEARCH'      # fixed-cohort observed-day research mode; only raw_snapshot.build_raw_research_dataset may use it
ALLOWED_SOURCE = 'SYNTHETIC'
INDEXES = ('KOSPI', 'KOSDAQ')
MINUTE = timedelta(minutes=1)
Q = D('1e-10')
STOP_LOSS, TAKE_PROFIT, TIME_EXIT = 'STOP_LOSS', 'TAKE_PROFIT', 'TIME_EXIT'
OVERLAPS = ('non_overlapping', 'keep_all')
SYMBOL_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,19}$')
DECISION_REASONS = frozenset({'WARMUP', 'MISSING_BAR_IN_WINDOW', 'DECISION_OUTSIDE_SESSION', 'LATE_DECISION_BAR',
                              'WINDOW_BAR_NOT_AVAILABLE_AT_DECISION', 'ZERO_VOLUME_IN_WINDOW', 'ANOMALY_INTERVAL',
                              'SUPERSEDED_SAME_DECISION_TIME', 'SUPERSEDED_BY_EARLIER_KNOWN_NEWER_BAR'})
SELECTION_REASONS = frozenset({'LABEL_HORIZON_OVERLAP'})


def default_contract() -> sc.StrategyContract:
    """Initial research label contract. Every number is an explicit, unoptimised assumption (20 min horizon as in LEARN-01; exit
    4/2 and costs 0.015% / 0.2% / 0.05% as in the backtest profile; same day only), none of them a proven best value."""
    return sc.StrategyContract(
        source='research.labels.v1', ma_short=10, ma_long=40, exit=sc.ExitRule(4, 2, 1), trading_start='09:00', trading_end='15:30',
        execution='next_observation', cost=sc.CostModel(D('0.00015'), D('0.002'), D('0.0005')),
        label_horizon_seconds=1200, max_entry_delay_seconds=120)


def _int(v, name, lo=1):
    if isinstance(v, bool) or not isinstance(v, int) or v < lo:
        raise sc.ContractError(f'{name} must be an int >= {lo}')
    return v


@dataclass(frozen=True)
class LabelSpec:
    contract: sc.StrategyContract = field(default_factory=default_contract)
    warmup_bars: int = 41                  # >= ma_long + 1 so the previous-bar averages exist
    atr_period: int = 14
    ret_short: int = 5
    ret_long: int = 20
    volume_short: int = 5
    volume_long: int = 20
    max_bar_lateness_seconds: int = 120    # a decision bar known later than event+1min+this is a late bar
    entry_expiry_seconds: int = 180        # entry bar must be known within this after the decision (as the backtest expiry)
    overlap: str = 'non_overlapping'
    # Delay policy. HISTORY (feature window, past index points) only has to be complete and observed_at <= decision: a past bar that
    # arrived late is still known at the decision. `max_bar_lateness_seconds` limits only the CURRENT decision bar (and the current
    # index point). The FUTURE label path is never backdated: label_known_at = max observation time. `None` = any path lateness is
    # admitted (only recorded in `timing`/`quality_flags`); an int rejects a label whose path bar arrived later than that.
    max_path_lateness_seconds: int | None = None

    def __post_init__(self):
        c = self.contract
        if not isinstance(c, sc.StrategyContract):
            raise sc.ContractError('contract must be a StrategyContract')
        for n in ('ma_short', 'ma_long', 'exit', 'trading_start', 'trading_end', 'cost', 'label_horizon_seconds', 'max_entry_delay_seconds'):
            if getattr(c, n) is None:
                raise sc.ContractError(f'research contract must define {n}')
        if c.execution != 'next_observation':
            raise sc.ContractError('research labels enter at the first observed bar after the decision (next_observation)')
        if c.exit.max_holding_days != 1:
            raise sc.ContractError('same-day only: exit.max_holding_days must be 1')
        if c.label_horizon_seconds % 60:
            raise sc.ContractError('label_horizon_seconds must be whole minutes (1-minute bars)')
        for n in ('warmup_bars', 'atr_period', 'ret_short', 'ret_long', 'volume_short', 'volume_long', 'entry_expiry_seconds'):
            _int(getattr(self, n), n)
        _int(self.max_bar_lateness_seconds, 'max_bar_lateness_seconds', 0)
        need = max(c.ma_long + 1, self.ret_long + 1, self.atr_period + 1, self.volume_long, self.volume_short)
        if self.warmup_bars < need:
            raise sc.ContractError(f'warmup_bars must be >= {need} to cover every lookback')
        if self.ret_short > self.ret_long:
            raise sc.ContractError('ret_short must not be longer than ret_long')
        if self.overlap not in OVERLAPS:
            raise sc.ContractError(f'overlap must be one of {OVERLAPS}')
        if self.max_path_lateness_seconds is not None:
            _int(self.max_path_lateness_seconds, 'max_path_lateness_seconds', 0)

    def canonical(self) -> dict:
        return dict(version=VERSION, contract_id=self.contract.contract_id, warmup_bars=self.warmup_bars, atr_period=self.atr_period,
                    ret_short=self.ret_short, ret_long=self.ret_long, volume_short=self.volume_short, volume_long=self.volume_long,
                    max_bar_lateness_seconds=self.max_bar_lateness_seconds, entry_expiry_seconds=self.entry_expiry_seconds,
                    overlap=self.overlap, max_path_lateness_seconds=self.max_path_lateness_seconds)

    @property
    def spec_id(self) -> str:
        return 'ls-' + _h(self.canonical())[:16]


def _canon(o):
    """Typed canonical form for hashing: a Decimal, a str, a float and an int with the same text stay DIFFERENT; datetimes must be
    aware and are normalised to KST; unknown types are refused (no `default=str` fallback that would blur types)."""
    if o is None or isinstance(o, (bool, str)):
        return o
    if isinstance(o, int):
        return {'$int': str(o)}
    if isinstance(o, float):
        return {'$float': repr(o)}
    if isinstance(o, Decimal):
        return {'$dec': str(o) if not o.is_finite() else format(o, 'f')}
    if isinstance(o, datetime):
        if o.utcoffset() is None:
            return {'$naive_dt': o.isoformat()}
        return {'$dt': o.astimezone(KST).isoformat()}
    if isinstance(o, (list, tuple)):
        return [_canon(x) for x in o]
    if isinstance(o, Mapping):
        if not all(isinstance(k, str) for k in o):
            raise TypeError('canonical mapping keys must be str')
        # every mapping is wrapped under '$map' (a sorted key/value list): a caller-supplied dict such as {'$dec': '1'} can never be
        # read back as the tagged form of a Decimal / int / datetime, so the encoding is injective over the supported types
        return {'$map': [[k, _canon(o[k])] for k in sorted(o)]}
    raise TypeError(f'cannot canonicalise {type(o).__name__}')


def _h(obj) -> str:
    return hashlib.sha256(json.dumps(_canon(obj), sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _iso(t):
    return t.astimezone(KST).isoformat() if isinstance(t, datetime) and t.utcoffset() is not None else f'NOT_AN_AWARE_DATETIME:{t!r}'


def _bar_dict(b) -> dict:
    """Canonical dict of one input bar for hashing; works for malformed items too (they are hashed as given, then excluded)."""
    if not isinstance(b, RawCandle):
        return {'not_a_raw_candle': repr(b)}
    return dict(source=repr(b.source), symbol=repr(b.symbol), interval=repr(b.interval), event_at=_iso(b.event_at),
                available_at=_iso(b.available_at), collected_at=_iso(b.collected_at), open=repr(b.open_price), high=repr(b.high_price),
                low=repr(b.low_price), close=repr(b.close_price), volume=repr(b.volume))


def _prov(b: RawCandle) -> dict:
    return dict(source=b.source, symbol=b.symbol, interval=b.interval, event_at=_iso(b.event_at),
                available_at=_iso(b.available_at), collected_at=_iso(b.collected_at))


def code_sha256() -> str:
    here = Path(__file__)
    return sc.code_fingerprint([here, here.parents[1] / 'strategy_contract.py', here.with_name('data_pipeline.py')])


def _q(x):
    return None if x is None else D(x).quantize(Q)


def _mean(xs):
    return sum(xs, D(0)) / len(xs)


def _hm(text) -> time:
    h, m = text.split(':')
    return time(int(h), int(m))


def _clean(items, spec: LabelSpec, why: Counter, prefix: str, expect_symbol: str | None = None, allowed_source: str = ALLOWED_SOURCE) -> dict:
    """items -> {symbol: [bars sorted by event_at]}; every drop counted. Duplicates (same symbol+event_at) drop ALL copies.
    `expect_symbol` (index feeds): every bar must be exactly that index; another symbol is a mismatch, never merged in."""
    c = spec.contract
    start, end = _hm(c.trading_start), _hm(c.trading_end)
    by_key: dict = {}
    for b in items:
        if not isinstance(b, RawCandle):
            why[prefix + 'NOT_A_RAW_CANDLE'] += 1
            continue
        times = (b.event_at, b.available_at, b.collected_at)
        if not all(isinstance(t, datetime) and t.utcoffset() is not None for t in times):
            why[prefix + 'TIME_UNKNOWN_OR_NAIVE'] += 1               # availability must be an exact aware time, never guessed
            continue
        if not all(isinstance(p, D) for p in (b.open_price, b.high_price, b.low_price, b.close_price, b.volume)):
            why[prefix + 'NOT_DECIMAL'] += 1
            continue
        try:
            b.validate()
        except (ValueError, TypeError, AttributeError, ArithmeticError):
            why[prefix + 'BAR_INVALID'] += 1
            continue
        if not isinstance(b.symbol, str) or not SYMBOL_RE.match(b.symbol):
            why[prefix + 'SYMBOL_INVALID'] += 1
        elif expect_symbol is not None and b.symbol != expect_symbol:
            why[prefix + 'SYMBOL_MISMATCH'] += 1
        elif expect_symbol is None and b.symbol in INDEXES:
            why[prefix + 'SYMBOL_IS_INDEX'] += 1                  # an index feed is not a tradable observation symbol
        elif b.source != allowed_source:
            why[prefix + 'SOURCE_NOT_ALLOWED'] += 1
        elif b.interval != '1m':
            why[prefix + 'INTERVAL_NOT_1M'] += 1
        elif b.event_at.second or b.event_at.microsecond:
            why[prefix + 'BAR_TIME_NOT_MINUTE_ALIGNED'] += 1
        elif b.available_at < b.event_at + MINUTE:
            why[prefix + 'BAR_NOT_COMPLETE'] += 1
        elif not start <= b.event_at.astimezone(KST).time() < end:
            why[prefix + 'BAR_OUTSIDE_TRADING_WINDOW'] += 1
        else:
            by_key.setdefault((b.symbol, b.event_at), []).append(b)
    out: dict = {}
    for (symbol, _), bars in sorted(by_key.items(), key=lambda kv: kv[0]):
        if len(bars) > 1:
            why[prefix + 'DUPLICATE_BAR'] += len(bars)
            continue
        out.setdefault(symbol, []).append(bars[0])
    return out


def _hit(anomalies, start: datetime, end: datetime) -> bool:
    return any(a < end and start < z for a, z in anomalies)


def _check_intervals(intervals) -> tuple:
    out = []
    for iv in intervals or ():
        try:
            a, z = iv
            ok = isinstance(a, datetime) and isinstance(z, datetime) and a.utcoffset() is not None and z.utcoffset() is not None and a < z
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise sc.ContractError('exclude_intervals needs (aware start, aware end) with start < end')
        out.append((a, z))
    return tuple(out)


@dataclass(frozen=True)
class ResearchDataset:
    """Rows + manifest. Research only by construction: `result` is a `ResearchResult` (never promotable)."""
    rows: tuple
    manifest: Mapping[str, Any]
    result: sc.ResearchResult

    @property
    def promotion_allowed(self) -> bool:
        return False

    @property
    def research_only(self) -> bool:
        return True


def _artifact_hash(rows, manifest) -> str:
    body = {k: v for k, v in manifest.items() if k != 'artifact_sha256'}
    return _h({'rows': list(rows), 'manifest': body})


def _consistent(ds: ResearchDataset) -> bool:
    """Internal consistency: manifest / result / rows / spec / contract / evidence / exclusions all agree and the typed hashes recompute."""
    try:
        rows, m, res = list(ds.rows), ds.manifest, ds.result
        if m.get('artifact_sha256') != _artifact_hash(rows, m):
            return False
        if not isinstance(res, sc.ResearchResult) or res.promotion_allowed is not False or res.research_only is not True:
            return False
        if (m.get('promotion_allowed'), m.get('research_only'), m.get('data_grade'), m.get('origin')) != (False, True, sc.RESEARCH_ONLY, m.get('origin')) or m.get('origin') not in (SYNTHETIC, RAW_RESEARCH):
            return False
        c = res.contract
        if m.get('contract') != c.canonical() or m.get('contract_id') != c.contract_id:
            return False
        if m.get('data_evidence_missing') != list(res.evidence.missing()) or dict(res.summary) != dict(m):
            return False
        if m.get('rows') != len(rows):
            return False
        for r in rows:
            if (r.get('contract_id'), r.get('spec_id'), r.get('promotion_allowed'), r.get('research_only'), r.get('origin'),
                    r.get('data_grade'), r.get('cost_model')) != (m['contract_id'], m['spec_id'], False, True, m['origin'], sc.RESEARCH_ONLY, m['cost_model']):
                return False
        if m.get('feature_sha256') != _h([[r['row_id'], r['features'], r['provenance']['features_sha256']] for r in rows]):
            return False
        if m.get('label_sha256') != _h([[r['row_id'], r['label'], r['provenance']['label_path_sha256'], r['label_known_at']] for r in rows]):
            return False
        reasons = Counter()
        for part in ('decision_exclusions', 'ex_post_exclusions', 'selection_exclusions'):
            reasons.update(m[part])
        return dict(reasons) == dict(m['row_exclusions'])
    except (KeyError, TypeError, AttributeError, ValueError):
        return False


def verify_artifact(ds: ResearchDataset, expected_sha256: str | None = None) -> bool:
    """True only if the dataset is internally consistent (rows, manifest, result, spec, contract, evidence, exclusions, typed hashes) AND,
    when `expected_sha256` is given, its artifact hash equals that EXTERNALLY recorded digest.

    Without an external digest this proves consistency only: the artifact hashes itself, so someone who edits rows AND recomputes the
    hash passes. Neither mode proves who produced the data or that the source was real; only a digest kept outside the artifact (and a
    trusted manifest check that does not exist yet) can bind it."""
    if not _consistent(ds):
        return False
    return expected_sha256 is None or ds.manifest['artifact_sha256'] == expected_sha256


def input_digest(bars: Iterable, index_bars: Mapping[str, Iterable] | None = None) -> str:
    """The `input_sha256` a build over exactly these inputs records (re-supply the inputs to check a manifest against them)."""
    items = list(bars)
    idx_items = {k: list(v) for k, v in (index_bars or {}).items()}
    return _h(sorted(_h(_bar_dict(b)) for b in items) + [[k, sorted(_h(_bar_dict(b)) for b in v)] for k, v in sorted(idx_items.items())])


def purge_train(rows, valid_decision_at: datetime):
    """Time-ordered purge for one validation block: train rows are strictly earlier KST dates whose label was already KNOWN
    (`max(label_end, label_known_at) <= valid_decision_at`; `label_known_at` = when the last path bar became available)."""
    day = valid_decision_at.astimezone(KST).date().isoformat()
    return [r for r in rows if r['market_date'] < day and max(r['label_end'], r.get('label_known_at', r['label_end'])) <= valid_decision_at]


def _features(spec, w, idx, decision_at, anomalies=()):
    c = spec.contract
    closes = [b.close_price for b in w]
    s, lg = c.ma_short, c.ma_long
    ma_s, ma_l = _mean(closes[-s:]), _mean(closes[-lg:])
    ma_sp, ma_lp = _mean(closes[-s - 1:-1]), _mean(closes[-lg - 1:-1])
    trs = []
    for prev, b in zip(w[-spec.atr_period - 1:-1], w[-spec.atr_period:]):
        trs.append(max(b.high_price - b.low_price, abs(b.high_price - prev.close_price), abs(b.low_price - prev.close_price)))
    vols = [b.volume for b in w]
    f = dict(ma_gap=_q((ma_s - ma_l) / ma_l), ma_slope=_q((ma_s - ma_sp) / ma_sp),
             ret_short=_q(closes[-1] / closes[-1 - spec.ret_short] - 1), ret_long=_q(closes[-1] / closes[-1 - spec.ret_long] - 1),
             atr_pct=_q(_mean(trs) / closes[-1]), volume_recent=_q(sum(vols[-spec.volume_short:], D(0))),
             volume_ratio=_q(_mean(vols[-spec.volume_short:]) / _mean(vols[-spec.volume_long:])),
             minutes_since_open=(w[-1].event_at + MINUTE - datetime.combine(w[-1].event_at.astimezone(KST).date(), _hm(c.trading_start), KST)
                                 ).total_seconds() / 60,
             ref_ma_short_above_long=ma_s > ma_l, ref_ma_cross_up=ma_s > ma_l and not ma_sp > ma_lp)
    missing, used = [], []
    last = w[-1].event_at
    for name in INDEXES:
        for n in (spec.ret_short, spec.ret_long):
            now, then = idx.get(name, {}).get(last), idx.get(name, {}).get(last - n * MINUTE)
            key = f'{name.lower()}_ret_{n}'
            stale = now is not None and now.available_at - (now.event_at + MINUTE) > timedelta(seconds=spec.max_bar_lateness_seconds)
            if (now is None or then is None or now.available_at > decision_at or then.available_at > decision_at
                    or stale or _hit(anomalies, then.event_at, now.event_at + MINUTE)):
                f[key] = None                                # missing, not yet known, current point stale or in an anomaly: never filled
                missing.append(key)
            else:
                f[key] = _q(now.close_price / then.close_price - 1)
                used += [now, then]
    return f, missing, used


def _label(spec, entry, path, exit_bar):
    """path = bars entry..(bar before the horizon exit); exit_bar = horizon bar. All Decimal; returns the label dict."""
    c = spec.contract
    p0 = entry.open_price
    stop, take = p0 * (1 - c.exit.stop_loss_pct / 100), p0 * (1 + c.exit.take_profit_pct / 100)
    cost = c.cost.round_trip_bps / 10000
    reason, px, at, basis, both = TIME_EXIT, exit_bar.open_price, exit_bar.event_at, 'BAR_OPEN', False
    held = list(path)                                    # bars held under the rule (up to and including the rule exit bar)
    for n, b in enumerate(path):
        both = b.low_price <= stop and b.high_price >= take
        if b.low_price <= stop:
            # stop first when both are touched; the exit is at the bar open only if the open already crossed the stop (gap),
            # otherwise the intrabar time is unknown on 1-minute bars: the earliest knowable instant is the bar end
            reason, px = STOP_LOSS, min(b.open_price, stop)
            at, basis = (b.event_at, 'BAR_OPEN') if b.open_price <= stop else (b.event_at + MINUTE, 'BAR_END_CONSERVATIVE')
            held = path[:n + 1]
            break
        if b.high_price >= take:
            reason, px, both = TAKE_PROFIT, take, False                                    # a gap up gets no better price than the take
            at, basis = (b.event_at, 'BAR_OPEN') if b.open_price >= take else (b.event_at + MINUTE, 'BAR_END_CONSERVATIVE')
            held = path[:n + 1]
            break
    h_gross = exit_bar.open_price / p0 - 1
    r_gross = px / p0 - 1
    lows = [b.low_price for b in path] + [exit_bar.open_price]
    highs = [b.high_price for b in path] + [exit_bar.open_price]
    return dict(entry_price=_q(p0), entry_at=_iso(entry.event_at), horizon_exit_price=_q(exit_bar.open_price),
                horizon_exit_at=_iso(exit_bar.event_at), net_return_horizon=_q(h_gross - cost), y_horizon=int(h_gross - cost > 0),
                rule_exit_reason=reason, rule_exit_price=_q(px), rule_exit_at=_iso(at), rule_exit_time_basis=basis,
                rule_same_bar_stop_and_take=both, net_return_rule=_q(r_gross - cost), y_rule=int(r_gross - cost > 0),
                cost_bps=_q(c.cost.round_trip_bps),
                mae=_q(min(lows) / p0 - 1), mfe=_q(max(highs) / p0 - 1),
                mae_rule=_q(min([b.low_price for b in held] + [px]) / p0 - 1), mfe_rule=_q(max([b.high_price for b in held] + [px]) / p0 - 1))


def build_dataset(bars: Iterable, *, origin: str, spec: LabelSpec | None = None, evidence: sc.DataEvidence | None = None,
                  index_bars: Mapping[str, Iterable] | None = None, exclude_intervals=(), source_binding: Mapping | None = None) -> ResearchDataset:
    """bars -> `ResearchDataset`. `origin` must be 'SYNTHETIC' (real RAW is refused). `index_bars` maps 'KOSPI'/'KOSDAQ' to 1-minute
    bars of exactly that index (optional; a missing, delayed or anomalous index stays a missing feature). `exclude_intervals` = known
    anomaly (aware start, end) intervals: observations whose feature window or decision-to-exit span touches one are excluded.
    Every interval is normalised (KST, sorted) and recorded in the manifest even when no row touches it. `source_binding` (optional
    mapping of str/int/Decimal/list/mapping values: source snapshot digest, cohort, cutoff, ...) is recorded verbatim and hashed."""
    if origin != SYNTHETIC:
        raise sc.ResearchOnlyError('real RAW adoption is blocked: available-time, source, calendar, universe and adjustment are not '
                                   f'verified (origin {origin!r}); only origin={SYNTHETIC!r} fixtures are accepted in this version')
    return _build(bars, origin=SYNTHETIC, allowed_source=ALLOWED_SOURCE, spec=spec, evidence=evidence, index_bars=index_bars,
                  exclude_intervals=exclude_intervals, source_binding=source_binding)


def _build(bars: Iterable, *, origin: str, allowed_source: str, index_source: str | None = None, spec: LabelSpec | None = None, evidence: sc.DataEvidence | None = None,
           index_bars: Mapping[str, Iterable] | None = None, exclude_intervals=(), source_binding: Mapping | None = None) -> ResearchDataset:
    """Shared builder. Not a public entry: `build_dataset` pins SYNTHETIC; `raw_snapshot.build_raw_research_dataset` pins RAW_RESEARCH
    behind a digest-bound snapshot. No formal evidence can be claimed in either mode."""
    spec = spec or LabelSpec()
    evidence = sc.DataEvidence() if evidence is None else evidence
    if not isinstance(evidence, sc.DataEvidence):
        raise sc.ContractError('evidence must be a DataEvidence')
    if evidence.missing() != sc.DataEvidence().missing():
        raise sc.ContractError('synthetic data cannot prove any formal evidence (all items must stay False)')
    if index_bars is not None and not set(index_bars) <= set(INDEXES):
        raise sc.ContractError(f'index_bars keys must be among {INDEXES}')
    anomalies = _check_intervals(exclude_intervals)
    binding = {} if source_binding is None else dict(source_binding)
    _canon(binding)                                                     # unsupported / ambiguous binding values are refused up front
    c = spec.contract
    items = list(bars)
    idx_items = {k: list(v) for k, v in (index_bars or {}).items()}
    bar_why, day_why, row_why, missing_counts = Counter(), Counter(), Counter(), Counter()
    by_symbol = _clean(items, spec, bar_why, '', allowed_source=allowed_source)
    idx = {}
    for name, its in idx_items.items():
        cleaned = _clean(its, spec, bar_why, 'INDEX_', expect_symbol=name, allowed_source=index_source or allowed_source)
        idx[name] = {b.event_at: b for bs in cleaned.values() for b in bs}
    horizon, delay = timedelta(seconds=c.label_horizon_seconds), timedelta(seconds=c.max_entry_delay_seconds)
    late_limit = timedelta(seconds=spec.max_bar_lateness_seconds)
    steps = c.label_horizon_seconds // 60
    cost_model = 'flat_round_trip_bps' if c.cost.flat_round_trip_bps is not None else 'itemised'
    eligible = 0
    rows = []
    for symbol, sbars in by_symbol.items():
        days: dict = {}
        for b in sbars:
            days.setdefault(b.event_at.astimezone(KST).date(), []).append(b)
        for day, L in sorted(days.items()):
            open_dt = datetime.combine(day, _hm(c.trading_start), KST)
            close_dt = datetime.combine(day, _hm(c.trading_end), KST)
            if L[0].event_at != open_dt:
                day_why['PARTIAL_DAY_NO_OPENING_BAR'] += 1          # opening / elapsed-time features cannot be trusted
                continue
            by_event = {b.event_at: b for b in L}
            newer_known = [None] * len(L)                           # earliest availability among strictly NEWER event bars
            cur = None
            for i in range(len(L) - 1, -1, -1):
                newer_known[i] = cur
                cur = L[i].available_at if cur is None else min(cur, L[i].available_at)
            cands = []                                              # labelable decisions of this symbol-day (selection comes after)
            for i, last in enumerate(L):
                dec = last.available_at.astimezone(KST)             # canonical clock
                if i < spec.warmup_bars - 1:
                    row_why['WARMUP'] += 1
                    continue
                w = L[i - spec.warmup_bars + 1:i + 1]
                nk = newer_known[i]
                if nk is not None and nk == last.available_at:
                    row_why['SUPERSEDED_SAME_DECISION_TIME'] += 1       # bars known at the same instant: one decision, the newest bar
                elif nk is not None and nk < last.available_at:
                    row_why['SUPERSEDED_BY_EARLIER_KNOWN_NEWER_BAR'] += 1   # a newer bar was already known: this clock state is not the latest
                elif last.event_at - w[0].event_at != (spec.warmup_bars - 1) * MINUTE:
                    row_why['MISSING_BAR_IN_WINDOW'] += 1
                elif dec.date() != day or not open_dt <= dec < close_dt:
                    row_why['DECISION_OUTSIDE_SESSION'] += 1
                elif dec - (last.event_at + MINUTE) > late_limit:
                    row_why['LATE_DECISION_BAR'] += 1               # CURRENT bar freshness; past window bars only need available_at <= decision
                elif any(b.available_at > dec for b in w):
                    row_why['WINDOW_BAR_NOT_AVAILABLE_AT_DECISION'] += 1
                elif any(b.volume <= 0 for b in w):
                    row_why['ZERO_VOLUME_IN_WINDOW'] += 1
                elif _hit(anomalies, w[0].event_at, last.event_at + MINUTE):
                    row_why['ANOMALY_INTERVAL'] += 1
                else:
                    eligible += 1                                   # everything above is knowable at the decision clock
                    sched = datetime.combine(dec.date(), time(dec.hour, dec.minute), KST) + MINUTE      # first whole minute STRICTLY after the decision
                    if sched + horizon + MINUTE > close_dt:
                        row_why['HORIZON_PAST_SESSION_END'] += 1    # ex post: the PLANNED exit bar must end inside the session (15:09 entry -> 15:29 exit ok)
                        continue
                    feats, missing, used = _features(spec, w, idx, dec, anomalies)
                    entry = by_event.get(sched)                     # the scheduled bar only: a later bar is never substituted
                    if entry is None:
                        row_why['NO_FILL_ENTRY_BAR_MISSING'] += 1
                    elif entry.event_at - dec > delay:
                        row_why['NO_FILL_ENTRY_DELAY'] += 1
                    elif entry.available_at - dec > timedelta(seconds=spec.entry_expiry_seconds):
                        row_why['NO_FILL_ENTRY_BAR_LATE'] += 1
                    elif entry.volume <= 0:
                        row_why['NO_FILL_ENTRY_ZERO_VOLUME'] += 1
                    else:
                        span = [b for b in L if last.event_at < b.event_at <= entry.event_at + horizon]      # decision bar (excl.) .. exit bar
                        path = [b for b in span if b.event_at >= entry.event_at]
                        between = [b for b in span if b.event_at < entry.event_at]
                        path_late = max((b.available_at - (b.event_at + MINUTE) for b in span), default=timedelta(0))
                        if len(span) != (entry.event_at + horizon - last.event_at) // MINUTE:
                            row_why['DECISION_TO_EXIT_GAP' if len(path) == steps + 1 else 'LABEL_PATH_INCOMPLETE'] += 1
                        elif len(path) != steps + 1:
                            row_why['LABEL_PATH_INCOMPLETE'] += 1
                        elif path[-1].event_at - path[0].event_at != horizon:
                            row_why['LABEL_PATH_GAP'] += 1
                        elif any(b.volume <= 0 for b in span):
                            row_why['LABEL_PATH_ZERO_VOLUME'] += 1
                        elif spec.max_path_lateness_seconds is not None and path_late > timedelta(seconds=spec.max_path_lateness_seconds):
                            row_why['LABEL_PATH_LATE_BAR'] += 1
                        elif _hit(anomalies, last.event_at + MINUTE, path[-1].event_at + MINUTE):
                            row_why['LABEL_PATH_ANOMALY'] += 1      # decision-to-entry gap AND the whole label path are quarantined
                        else:
                            label = _label(spec, entry, path[:-1], path[-1])
                            label_end = path[-1].event_at + MINUTE
                            label_known_at = max(b.available_at for b in between + path).astimezone(KST)     # never backdated
                            fb = [_bar_dict(b) for b in w] + [_bar_dict(b) for b in used]
                            lb = [_bar_dict(b) for b in between + path]
                            secs = lambda td: int(td.total_seconds())
                            win_late = max(b.available_at - (b.event_at + MINUTE) for b in w)
                            timing = dict(decision_bar_lateness_seconds=secs(dec - (last.event_at + MINUTE)), window_max_lateness_seconds=secs(win_late),
                                          entry_delay_seconds=secs(entry.event_at - dec), entry_bar_known_after_decision_seconds=secs(entry.available_at - dec),
                                          path_max_lateness_seconds=secs(path_late), label_known_after_label_end_seconds=secs(label_known_at - label_end))
                            flags = [n for n, on in (('WINDOW_LATE_BAR_KNOWN_AT_DECISION', win_late > late_limit),
                                                     ('PATH_LATE_BAR_ADMITTED', path_late > late_limit)) if on]
                            cands.append((dec, last.event_at, label_end, missing, dict(
                                row_id='lr-' + _h([symbol, dec, last.event_at, spec.spec_id])[:20], symbol=symbol, market_date=day.isoformat(),
                                decision_at=dec, label_end=label_end, label_known_at=label_known_at, overlaps_previous=False,
                                features=feats, missing_features=missing, label=label, timing=timing, quality_flags=flags,
                                contract_id=c.contract_id, spec_id=spec.spec_id,
                                cost_model=cost_model, data_grade=sc.RESEARCH_ONLY, research_only=True, promotion_allowed=False,
                                origin=origin,
                                provenance=dict(decision_bar=_prov(last), entry_bar=_prov(entry), horizon_exit_bar=_prov(path[-1]),
                                                features_sha256=_h(fb), label_path_sha256=_h(lb)))))
            # Sample policy AFTER eligibility and labelability, in the real decision-clock order (delayed bars can invert event order).
            ends = None
            for dec, _, label_end, missing, row in sorted(cands, key=lambda x: (x[0], x[1])):
                overlaps = ends is not None and dec < ends
                if overlaps and spec.overlap == 'non_overlapping':
                    row_why['LABEL_HORIZON_OVERLAP'] += 1
                    continue
                ends = label_end if ends is None else max(ends, label_end)
                row['overlaps_previous'] = overlaps
                for m in missing:
                    missing_counts[m] += 1
                rows.append(row)
    res = sc.ResearchResult(c, evidence, {})
    decision_why = {k: v for k, v in row_why.items() if k in DECISION_REASONS}
    selection_why = {k: v for k, v in row_why.items() if k in SELECTION_REASONS}
    ex_post_why = {k: v for k, v in row_why.items() if k not in DECISION_REASONS | SELECTION_REASONS}
    manifest = dict(
        dataset_version=VERSION, origin=origin, evidence_origin=('SYNTHETIC_FIXTURE_NOT_REAL_DATA' if origin == SYNTHETIC else 'REAL_RAW_UNVERIFIED'), data_grade=res.grade,
        research_only=True, promotion_allowed=res.promotion_allowed, data_evidence_missing=list(evidence.missing()),
        contract_id=c.contract_id, contract=c.canonical(), spec_id=spec.spec_id, spec=spec.canonical(), cost_model=cost_model,
        cost_verified=False, overlap=spec.overlap, input_bars=len(items), input_index_bars={k: len(v) for k, v in idx_items.items()},
        rows=len(rows), bar_exclusions=dict(bar_why), day_exclusions=dict(day_why), row_exclusions=dict(row_why),
        decision_exclusions=decision_why, ex_post_exclusions=ex_post_why, selection_exclusions=selection_why,
        decision_eligible_observations=eligible,
        exclude_intervals=[[_iso(a), _iso(z)] for a, z in sorted(anomalies)], source_binding=binding,
        cohort=sorted(by_symbol), index_cohort=sorted(idx), input_event_range=[_iso(min(b.event_at for bs in by_symbol.values() for b in bs)),
                                                                              _iso(max(b.event_at for bs in by_symbol.values() for b in bs))] if by_symbol else None,
        input_max_available_at=_iso(max(b.available_at for bs in by_symbol.values() for b in bs)) if by_symbol else None,
        missing_feature_counts=dict(missing_counts), code_sha256=code_sha256(), input_sha256=input_digest(items, idx_items),
        feature_sha256=_h([[r['row_id'], r['features'], r['provenance']['features_sha256']] for r in rows]),
        label_sha256=_h([[r['row_id'], r['label'], r['provenance']['label_path_sha256'], r['label_known_at']] for r in rows]),
        assumptions=(['SYNTHETIC fixture data: plumbing evidence only, not market evidence.'] if origin == SYNTHETIC else
                     ['RAW_RESEARCH: fixed selected cohort, observed days only, observed-at proxy; research illustration only, not market evidence.']) + [
                     'Entry = open of the scheduled first whole-minute bar after decision_at (simulated, not a real fill); same KST day only; a missing scheduled bar is NO_FILL.',
                     'Stop before take when one bar touches both; gap down exits at the worse open, gap up gets no better than the take.',
                     'Cost = contract round-trip bps subtracted once (unverified); `cost_model` says itemised or flat.',
                     'Delay policy: past window bars need only available_at <= decision; the current decision bar has a freshness limit; label_known_at = max path observation (never backdated).',
                     'decision_exclusions are knowable at decision time; ex_post_exclusions (labelability) are attrition statistics only, never a filter.',
                     'The artifact hash is self-computed: it shows internal consistency, not authenticity; bind it to an external expected digest.',
                     'Calendar, point-in-time universe and adjusted prices are NOT verified.'])
    manifest['artifact_sha256'] = _artifact_hash(rows, manifest)
    return ResearchDataset(tuple(rows), manifest, sc.ResearchResult(c, evidence, manifest))
