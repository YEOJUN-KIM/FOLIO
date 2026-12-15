"""LEARN-02-RAW L2: pure, read-only RAW SNAPSHOT row adapter (actual ml_raw_candles / ml_market_indicator_candles shape) + quality
profile + causal decision-structure counts + closed label-admission gate.

Pure: no DB, no network, no clock, no file access, no engine, no orders, no model training. The caller hands in already-fetched row
mappings. A pure `query_spec` is deliberately NOT provided; the real read is defined outside this module.

Actual row shape (schema.sql ml_raw_candles / ml_market_indicator_candles)
  * natural composite primary key (source, symbol | indicator, interval, event_at); there is NO integer row key.
  * `collection_run_id` is a PER-ROW BIGINT (strict int, never bool); different rows of one snapshot come from different runs. It is
    distinct from the approval's `snapshot_id` (the identity of the approved snapshot, a str).
  * stock rows carry `symbol`, index rows carry `indicator`; a row never carries both. `raw_payload` is not part of the adapter.
  * `_kind` is reserved (derived by the adapter): a row or an approval `extra_fields` entry using it is rejected.

Bound digest: `source_digest` is a versioned TYPED digest (`DIGEST_VERSION`) over the approval (snapshot id, sources, interval,
cohort, index symbols, time range, cutoff, counts, extra metadata names, assumptions) and the canonical-ordered natural-key rows
(incl. per-row run id and bound extra metadata). It must equal an EXTERNALLY recorded expected digest; one computed by this module
about its own input proves nothing. `legacy_digest` reproduces the older pipe-text convention only so it can be compared with a
previously, independently reported value; it is NOT a binding.

Timing: lag is compared EXACTLY (microseconds): 60 s + 1 us is > 60 s. Stock `event_at` is the bar START label (regular session grid
09:00..15:29 KST = 390 minute labels; completeness counts only grid labels, extended-hours bars never pad it). Index `event_at`
semantics are UNRESOLVED: they are reported as UNKNOWN, never as verified, and never as usable features.

Result `RawSnapshot`: origin 'RAW_RESEARCH', RESEARCH_ONLY, promotion_allowed=False, `label_admission='NOT_ADMITTED'`. Label
admission is always blocked (`require_label_admission` always raises). `decision_structure` only COUNTS decision-time eligibility
and ex-post structural feasibility of a future path (no prices are used, no label / return / model is produced); it mirrors the
`research_labels` point-in-time gates and is parity-tested against `build_dataset` on synthetic fixtures.
"""
from __future__ import annotations

import hashlib
import math
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Iterable, Mapping, Sequence

from .. import strategy_contract as sc
from . import research_labels as rl
from .data_pipeline import RawCandle

D = Decimal
KST = rl.KST
RAW_RESEARCH = 'RAW_RESEARCH'
NOT_ADMITTED = 'NOT_ADMITTED'
INDEX_UNRESOLVED = 'UNRESOLVED'
INDEX_UNKNOWN = 'UNKNOWN'
DIGEST_VERSION = 'raw-snapshot-typed-digest-v2'
MINUTE = timedelta(minutes=1)
COMMON_FIELDS = ('source', 'interval', 'event_at', 'available_at', 'collected_at', 'open_price', 'high_price', 'low_price',
                 'close_price', 'volume', 'collection_run_id')
KEY_FIELD = {'stock': 'symbol', 'index': 'indicator'}
RESERVED_NAMES = frozenset(COMMON_FIELDS) | {'symbol', 'indicator', 'raw_payload', 'pk', 'id', 'run_id', 'snapshot_id', '_kind'}
PRICE_FIELDS = ('open_price', 'high_price', 'low_price', 'close_price', 'volume')
TIME_FIELDS = ('event_at', 'available_at', 'collected_at')
EXTRA_TYPES = (str, int, Decimal, type(None))
DEFAULT_THRESHOLDS = (60, 120, 300)
FRESHNESS_WINDOWS = (None, 60, 120, 300)        # None = historical observed<=decision only (no current-bar freshness limit)


class SnapshotRejected(sc.ContractError):
    """The input violates the approved snapshot (integrity). Fail closed: nothing partial is returned."""


class LabelAdmissionBlocked(sc.ResearchOnlyError):
    """Real RAW cannot be admitted into label generation (always raised until a separately approved verification exists)."""


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _aware(t) -> bool:
    return isinstance(t, datetime) and t.utcoffset() is not None


def _kst(t: datetime) -> datetime:
    return t.astimezone(KST)


@dataclass(frozen=True)
class SnapshotApproval:
    """One approved FIXED snapshot. Every value is explicit; nothing is inferred from the data."""
    snapshot_id: str                       # identity of THIS approved snapshot (NOT a collection run: runs are per row)
    stock_source: str
    index_source: str
    interval: str
    cohort: tuple                          # fixed stock symbols, selected AFTER the fact: not a point-in-time universe
    index_symbols: tuple                   # approved index indicators (subset of rl.INDEXES)
    event_start: datetime                  # inclusive, aware
    event_end: datetime                    # exclusive, aware
    collected_cutoff: datetime             # exclusive, aware: every row must have collected_at < cutoff
    expected_stock_rows: int
    expected_index_rows: int
    expected_run_count: int | None = None  # distinct per-row collection_run_id values (None = not asserted, still bound via the digest)
    extra_fields: tuple = ()               # extra metadata names allowed on a row (values are bound into the digest)
    assumptions: tuple = ('FIXED_SELECTED_COHORT_NOT_POINT_IN_TIME', 'OBSERVED_DAYS_ONLY_NOT_A_VERIFIED_CALENDAR',
                          'AVAILABLE_AT_IS_COLLECTED_AT_OBSERVATION_PROXY_NOT_PROVIDER_RELEASE_TIME',
                          'STOCK_EVENT_AT_IS_BAR_START', 'INDEX_EVENT_TIME_SEMANTICS_UNRESOLVED', 'PRICES_ADJUSTMENT_UNKNOWN')
    quarantine_intervals: tuple = ()       # (aware start, aware end) windows known to be partial / backfill / anomalous

    def __post_init__(self):
        def bad(msg):
            raise SnapshotRejected(f'approval: {msg}')
        for n in ('snapshot_id', 'stock_source', 'index_source', 'interval'):
            if not isinstance(getattr(self, n), str) or not getattr(self, n):
                bad(f'{n} must be a non-empty str')
        if self.stock_source == rl.SYNTHETIC or self.index_source == rl.SYNTHETIC:
            bad('a RAW source cannot be named SYNTHETIC')
        if self.stock_source == self.index_source:
            bad('stock_source and index_source must differ')
        if not isinstance(self.cohort, tuple) or not self.cohort or not all(isinstance(s, str) and rl.SYMBOL_RE.match(s) for s in self.cohort):
            bad('cohort must be a non-empty tuple of valid symbols')
        if len(set(self.cohort)) != len(self.cohort) or set(self.cohort) & set(rl.INDEXES):
            bad('cohort must be unique and must not contain an index symbol')
        if not isinstance(self.index_symbols, tuple) or not set(self.index_symbols) <= set(rl.INDEXES) or len(set(self.index_symbols)) != len(self.index_symbols):
            bad(f'index_symbols must be unique and among {rl.INDEXES}')
        for n in ('event_start', 'event_end', 'collected_cutoff'):
            if not _aware(getattr(self, n)):
                bad(f'{n} must be an aware datetime')
        if not self.event_start < self.event_end:
            bad('event_start must be before event_end')
        for n in ('expected_stock_rows', 'expected_index_rows'):
            if not _is_int(getattr(self, n)) or getattr(self, n) < 0:
                bad(f'{n} must be an int >= 0')
        if self.expected_run_count is not None and (not _is_int(self.expected_run_count) or self.expected_run_count < 0):
            bad('expected_run_count must be None or an int >= 0')
        if not isinstance(self.extra_fields, tuple) or not all(isinstance(x, str) and x and x not in RESERVED_NAMES and not x.startswith('_')
                                                               for x in self.extra_fields) or len(set(self.extra_fields)) != len(self.extra_fields):
            bad('extra_fields must be a tuple of unique new names that are not reserved (no schema column, no leading underscore, never _kind)')
        if not isinstance(self.assumptions, tuple) or not all(isinstance(x, str) for x in self.assumptions):
            bad('assumptions must be a tuple of str')
        if not isinstance(self.quarantine_intervals, tuple):
            bad('quarantine_intervals must be a tuple')
        for pair in self.quarantine_intervals:
            if not (isinstance(pair, tuple) and len(pair) == 2 and all(_aware(t) for t in pair) and pair[0] < pair[1]):
                bad('quarantine_intervals need (aware start, aware end) with start < end')

    def canonical(self) -> dict:
        return dict(snapshot_id=self.snapshot_id, stock_source=self.stock_source, index_source=self.index_source, interval=self.interval,
                    cohort=sorted(self.cohort), index_symbols=sorted(self.index_symbols), event_start=self.event_start, event_end=self.event_end,
                    collected_cutoff=self.collected_cutoff, expected_stock_rows=self.expected_stock_rows,
                    expected_index_rows=self.expected_index_rows, expected_run_count=self.expected_run_count,
                    extra_fields=sorted(self.extra_fields), assumptions=sorted(self.assumptions),
                    quarantine_intervals=sorted([a, z] for a, z in self.quarantine_intervals))

    @property
    def approval_sha256(self) -> str:
        return rl._h(dict(version=DIGEST_VERSION, approval=self.canonical()))


def _check_row(r, ap: SnapshotApproval, idx: int) -> dict:
    """Strictly typed, fully bound normalisation of ONE row (raises SnapshotRejected)."""
    def bad(msg):
        raise SnapshotRejected(f'row[{idx}]: {msg}')
    if not isinstance(r, Mapping):
        bad('not a Mapping')
    if not all(isinstance(k, str) for k in r):
        bad('non-str key')
    if '_kind' in r:
        bad('_kind is a reserved name (derived by the adapter)')
    src = r.get('source')
    if src == ap.stock_source:
        kind = 'stock'
    elif src == ap.index_source:
        kind = 'index'
    else:
        bad('source is not an approved source')
    key_name = KEY_FIELD[kind]
    allowed = set(COMMON_FIELDS) | {key_name} | set(ap.extra_fields)
    unknown = sorted(set(r) - allowed)
    if unknown:
        bad(f'unknown or wrongly-shaped field(s) not named by the approval: {unknown}')    # incl. a stock row with `indicator`, a pk, raw_payload
    missing = sorted(allowed - set(r))
    if missing:
        bad(f'missing field(s): {missing}')
    for n in ('source', key_name, 'interval'):
        if not isinstance(r[n], str) or not r[n]:
            bad(f'{n} must be a non-empty str')
    if not _is_int(r['collection_run_id']):
        bad('collection_run_id must be an int (BIGINT, never bool / str / float / NULL)')
    if r['collection_run_id'] <= 0 or r['collection_run_id'] >= 2 ** 63:
        bad('collection_run_id outside the positive BIGINT range')
    for n in TIME_FIELDS:
        if not _aware(r[n]):
            bad(f'{n} must be an aware datetime')
    for n in PRICE_FIELDS:
        v = r[n]
        if not isinstance(v, Decimal) or not v.is_finite():
            bad(f'{n} must be a finite Decimal (never float / str / int)')
    for n in ap.extra_fields:
        if not isinstance(r[n], EXTRA_TYPES) or isinstance(r[n], bool):
            bad(f'extra field {n} has an unsupported type {type(r[n]).__name__}')
    if r['interval'] != ap.interval:
        bad('interval is not the approved interval')
    if kind == 'stock' and r['symbol'] not in ap.cohort:
        bad('symbol is not in the approved cohort')
    if kind == 'index' and r['indicator'] not in ap.index_symbols:
        bad('index indicator is not approved')
    if not ap.event_start <= r['event_at'] < ap.event_end:
        bad('event_at outside the approved time range')
    if not r['collected_at'] < ap.collected_cutoff:
        bad('collected_at is not before the approved cutoff')
    if r['available_at'] != r['collected_at']:
        bad('available_at differs from collected_at: only the approved observed-at proxy (available == collected) is supported')
    if not r['event_at'] <= r['available_at']:
        bad('available_at precedes event_at (schema CHECK event_at <= available_at)')
    o, h, lo, c, v = (r[n] for n in PRICE_FIELDS)
    if min(o, h, lo, c) <= 0 or v < 0 or h < max(o, c, lo) or lo > min(o, c, h):
        bad('price / volume violates the schema CHECK constraints')
    row = {n: r[n] for n in COMMON_FIELDS} | {'key': r[key_name]} | {n: r[n] for n in ap.extra_fields}
    row['_kind'] = kind
    return row


def _natural_key(x: dict):
    return (x['source'], x['key'], x['interval'], x['event_at'])


def _canonical_order(rows: list) -> list:
    return sorted(rows, key=_natural_key)


def _digest_rows(norm: list) -> list:
    return [{k: v for k, v in x.items()} for x in norm]          # `_kind` stays in: it is derived from `source`, still part of the typed row


def _typed_digest(norm: list, ap: SnapshotApproval) -> str:
    return rl._h(dict(version=DIGEST_VERSION, approval=ap.approval_sha256, rows=_digest_rows(norm)))


def source_digest(rows: Iterable[Mapping], approval: SnapshotApproval) -> str:
    """Versioned typed digest of the canonical-ordered natural-key rows BOUND to the approval. The caller records the expected value
    OUTSIDE this code and passes it to `adapt_snapshot`."""
    return _typed_digest(_canonical_order([_check_row(r, approval, i) for i, r in enumerate(rows)]), approval)


def legacy_digest(rows: Iterable[Mapping], kind: str, *, time_spec: str = 'microseconds', z_suffix: bool = False) -> str:
    """Older pipe-text convention, ONLY to compare with a previously reported digest. Rows sorted by (symbol|indicator, event_at);
    line = source|key|interval|event|available|collected (UTC ISO) |open|high|low|close|volume (Decimal 'f') |collection_run_id; lines
    joined with newlines, ONE trailing newline (verified against the previously reported actual digests). `kind` is 'stock' or 'index'. It binds nothing (no approval, no cohort, no cutoff) and proves no authenticity."""
    if kind not in KEY_FIELD:
        raise ValueError('kind must be stock or index')
    kf = KEY_FIELD[kind]

    def t(x):
        s = x.astimezone(timezone.utc).isoformat(timespec=time_spec)
        return s.replace('+00:00', 'Z') if z_suffix else s
    items = sorted(rows, key=lambda r: (r[kf], r['event_at']))
    lines = ['|'.join([r['source'], r[kf], r['interval'], t(r['event_at']), t(r['available_at']), t(r['collected_at'])]
                      + [format(r[n], 'f') for n in PRICE_FIELDS] + [str(r['collection_run_id'])]) for r in items]
    return hashlib.sha256(('\n'.join(lines) + '\n').encode()).hexdigest()


@dataclass(frozen=True)
class RawSnapshot:
    """Validated RAW rows as RawCandle objects. NOT admitted into label generation (`label_admission == NOT_ADMITTED`)."""
    stock_bars: tuple
    index_bars: Mapping[str, tuple]
    manifest: Mapping[str, Any]
    result: sc.ResearchResult
    approval: SnapshotApproval
    run_ids: Mapping[tuple, int]            # (kind, key, event_at) -> that row's collection_run_id

    origin = RAW_RESEARCH
    promotion_allowed = False
    research_only = True
    label_admission = NOT_ADMITTED
    index_time_semantics = INDEX_UNRESOLVED


def adapt_snapshot(rows: Iterable[Mapping], approval: SnapshotApproval, expected_source_sha256: str) -> RawSnapshot:
    """Strict, pure adaptation of fetched rows. Raises `SnapshotRejected` on any integrity violation, a duplicate natural primary key,
    a count different from the approval, or a typed source digest different from the EXTERNALLY supplied expected one."""
    if not isinstance(approval, SnapshotApproval):
        raise SnapshotRejected('approval must be a SnapshotApproval')
    if not isinstance(expected_source_sha256, str) or len(expected_source_sha256) != 64:
        raise SnapshotRejected('an externally recorded expected source sha256 (64 hex chars) is required')
    if isinstance(rows, (str, bytes, Mapping)):
        raise SnapshotRejected('rows must be an iterable of row mappings')
    norm = _canonical_order([_check_row(r, approval, i) for i, r in enumerate(list(rows))])
    keys = Counter(_natural_key(x) for x in norm)
    if any(n > 1 for n in keys.values()):
        raise SnapshotRejected('duplicate natural primary key (source, symbol|indicator, interval, event_at): ambiguous bars are never merged or picked')
    stock = [x for x in norm if x['_kind'] == 'stock']
    index = [x for x in norm if x['_kind'] == 'index']
    if (len(stock), len(index)) != (approval.expected_stock_rows, approval.expected_index_rows):
        raise SnapshotRejected(f'row counts {(len(stock), len(index))} differ from the approved {(approval.expected_stock_rows, approval.expected_index_rows)}')
    runs = {x['collection_run_id'] for x in norm}
    if approval.expected_run_count is not None and len(runs) != approval.expected_run_count:
        raise SnapshotRejected(f'distinct collection_run_id count {len(runs)} differs from the approved {approval.expected_run_count}')
    digest = _typed_digest(norm, approval)
    if digest != expected_source_sha256:
        raise SnapshotRejected('source digest differs from the externally supplied expected digest')

    def candle(x) -> RawCandle:
        return RawCandle(x['source'], x['key'], x['interval'], x['event_at'], x['available_at'], x['collected_at'],
                         x['open_price'], x['high_price'], x['low_price'], x['close_price'], x['volume'])
    stock_bars = tuple(candle(x) for x in stock)
    by_idx: dict = {}
    for x in index:
        by_idx.setdefault(x['key'], []).append(candle(x))
    index_bars = {k: tuple(v) for k, v in sorted(by_idx.items())}
    evidence = sc.DataEvidence()
    res = sc.ResearchResult(approval_contract(), evidence, {})
    run_ids = {(x['_kind'], x['key'], x['event_at']): x['collection_run_id'] for x in norm}
    meta_extra = {f"{x['_kind']}|{x['key']}|{_kst(x['event_at']).isoformat()}": {n: x[n] for n in approval.extra_fields} for x in norm} if approval.extra_fields else {}
    manifest = dict(
        origin=RAW_RESEARCH, data_grade=sc.RESEARCH_ONLY, research_only=True, promotion_allowed=False, label_admission=NOT_ADMITTED,
        evidence_origin='REAL_RAW_UNVERIFIED', data_evidence_missing=list(evidence.missing()), index_time_semantics=INDEX_UNRESOLVED,
        snapshot_id=approval.snapshot_id, digest_version=DIGEST_VERSION, approval_sha256=approval.approval_sha256, source_sha256=digest,
        source_binding=dict(digest_version=DIGEST_VERSION, source_sha256=digest, approval_sha256=approval.approval_sha256,
                            snapshot_id=approval.snapshot_id, cohort=sorted(approval.cohort), index_symbols=sorted(approval.index_symbols),
                            event_start=_kst(approval.event_start).isoformat(), event_end=_kst(approval.event_end).isoformat(),
                            collected_cutoff=_kst(approval.collected_cutoff).isoformat()),
        stock_rows=len(stock), index_rows=len(index), distinct_collection_runs=len(runs),
        assumptions=list(approval.assumptions), extra_metadata_bound=sorted(approval.extra_fields), extra_metadata=meta_extra,
        unknowns=['calendar_verified', 'universe_point_in_time', 'prices_adjusted', 'provider_available_time', 'index_event_time_semantics'])
    return RawSnapshot(stock_bars, index_bars, manifest, res, approval, run_ids)


def approval_contract() -> sc.StrategyContract:
    """The label contract the later (separately approved) pipeline would use: carried only so ResearchResult stays well-formed."""
    return rl.default_contract()


# ---- exact lag ---------------------------------------------------------------------------------------------------------------------------

def _us(td: timedelta) -> int:
    return (td.days * 86400 + td.seconds) * 1_000_000 + td.microseconds


def lag_us(b: RawCandle, offset: timedelta = MINUTE) -> int:
    """THE lag definition: available_at - (event_at + offset) in whole MICROSECONDS (exact; negative = premature).
    offset=1 minute for stock bars (start label); 0 for index rows (semantics unresolved: no bar length is assumed)."""
    return _us(b.available_at - (b.event_at + offset))


def _over(us: int, seconds: int) -> bool:
    return us > seconds * 1_000_000


def _nearest_rank(sorted_vals: Sequence[int], p: int) -> int:
    return sorted_vals[max(0, math.ceil(p / 100 * len(sorted_vals)) - 1)]


def _sec(us: int) -> str:
    return format(D(us) / D(1_000_000), 'f')


def lag_profile(bars: Iterable[RawCandle], thresholds: Sequence[int] = DEFAULT_THRESHOLDS, offset: timedelta = MINUTE) -> dict:
    """Lag distribution over ONE population of `n` bars: quantiles by nearest rank on the same sorted list, threshold counts are
    exactly-greater-than (microsecond precision) over the same `n`."""
    vals = sorted(lag_us(b, offset) for b in bars)
    n = len(vals)
    out = dict(definition='lag = available_at - (event_at + offset), exact microseconds; quantile = nearest rank; over = strictly greater than',
               n=n, denominator='all bars in this population', quantiles_us={}, quantiles_s={}, over={})
    if n:
        out['min_us'], out['max_us'] = vals[0], vals[-1]
        out['quantiles_us'] = {f'p{p}': _nearest_rank(vals, p) for p in (50, 90, 99)}
        out['quantiles_s'] = {k: _sec(v) for k, v in out['quantiles_us'].items()}
    for t in thresholds:
        k = sum(1 for v in vals if _over(v, t))
        out['over'][str(t)] = dict(count=k, share=(k / n) if n else None)
    return out


# ---- session grid / quality profile -------------------------------------------------------------------------------------------------------

_GRID: dict = {}


def session_grid(day: date, contract: sc.StrategyContract | None = None) -> tuple:
    """Exact regular-session grid of one KST day: start labels trading_start .. trading_end - 1 minute (390 for 09:00-15:30)."""
    c = contract or rl.default_contract()
    key = (day, c.trading_start, c.trading_end)
    g = _GRID.get(key)
    if g is None:
        a, z = datetime.combine(day, rl._hm(c.trading_start), KST), datetime.combine(day, rl._hm(c.trading_end), KST)
        g = _GRID[key] = tuple(a + i * MINUTE for i in range((z - a) // MINUTE))
    return g


def is_regular(event_at: datetime, contract: sc.StrategyContract | None = None) -> bool:
    """A stock bar is REGULAR only when its start label is exactly a grid minute inside the regular session (anything else = extended / off-grid)."""
    e = _kst(event_at)
    if e.second or e.microsecond:
        return False
    c = contract or rl.default_contract()
    return rl._hm(c.trading_start) <= e.time() < rl._hm(c.trading_end)


def quality_profile(snapshot: RawSnapshot, thresholds: Sequence[int] = DEFAULT_THRESHOLDS) -> dict:
    """Diagnostics of the adapted snapshot. Observed days only (no calendar claim). Regular and extended bars are kept apart; the
    regular grid completeness is never padded by extended bars; one population per lag profile."""
    ap = snapshot.approval
    c = rl.default_contract()
    start_t = rl._hm(c.trading_start)
    full = len(session_grid(date(2000, 1, 3), c))
    regular, extended = [], []
    per_day: dict = {}
    zero_volume = {'regular': 0, 'extended': 0}
    quarantined = 0
    for b in snapshot.stock_bars:
        reg = is_regular(b.event_at, c)
        (regular if reg else extended).append(b)
        e = _kst(b.event_at)
        d = per_day.setdefault((b.symbol, e.date()), dict(regular=0, extended=0, has_open=False))
        d['regular' if reg else 'extended'] += 1
        d['has_open'] = d['has_open'] or (reg and e.time() == start_t)
        zero_volume['regular' if reg else 'extended'] += b.volume <= 0
        quarantined += any(a < b.event_at + MINUTE and b.event_at < z for a, z in ap.quarantine_intervals)
    days = sorted({k[1] for k in per_day})
    complete_days = [d for d in days if all(per_day.get((s, d), {}).get('regular') == full for s in ap.cohort)]
    missing_open = sorted({s for (s, d), v in per_day.items() if not v['has_open']})
    reg_days = [v['regular'] for v in per_day.values()]
    index = {}
    for name, bars in snapshot.index_bars.items():
        tod = sorted(_kst(b.event_at).time() for b in bars)
        index[name] = dict(rows=len(bars), semantics=INDEX_UNKNOWN, verified_grid=False, usable_as_feature=False,
                           first_label=tod[0].isoformat() if tod else None, last_label=tod[-1].isoformat() if tod else None,
                           observed_days=len({_kst(b.event_at).date() for b in bars}),
                           lag_vs_label=lag_profile(bars, thresholds, offset=timedelta(0)))
    return dict(
        grid=dict(regular_slots_per_day=full, definition='stock event_at = bar START label; regular = exact minute labels 09:00..15:29 KST',
                  extended_not_counted_toward_completeness=True),
        observed_days=[d.isoformat() for d in days], observed_day_count=len(days),
        complete_regular_days=[d.isoformat() for d in complete_days],
        symbol_days=len(per_day), symbol_days_full_regular_grid=sum(1 for n in reg_days if n == full),
        symbol_days_partial_regular=sum(1 for n in reg_days if 0 < n < full), symbol_days_no_regular_bar=sum(1 for n in reg_days if n == 0),
        symbols_missing_opening_bar=missing_open, regular_bars=len(regular), extended_bars=len(extended),
        regular_slots_missing=sum(full - n for n in reg_days), expected_regular_slots_for_observed_symbol_days=full * len(per_day),
        extended_bars_in_symbol_days_with_extended=sum(1 for v in per_day.values() if v['extended']),
        zero_volume_bars=dict(zero_volume), premature_bars=dict(regular=sum(1 for b in regular if lag_us(b) < 0),
                                                              extended=sum(1 for b in extended if lag_us(b) < 0)),
        bars_in_quarantine_windows=quarantined, stock_bars=len(snapshot.stock_bars),
        stock_lag=lag_profile(snapshot.stock_bars, thresholds),
        stock_lag_regular=lag_profile(regular, thresholds), stock_lag_extended=lag_profile(extended, thresholds),
        index=dict(status=INDEX_UNKNOWN, time_semantics=INDEX_UNRESOLVED, usable_as_feature=False, per_indicator=index,
                   note='index event_at labelling unresolved: reported UNKNOWN / missing, never as a verified grid or usable feature'),
        notes=['observed days are not a verified trading calendar', 'completeness = every regular grid minute present; extended bars never pad it',
               'observed-at = available_at = collected_at proxy, not provider release time', 'diagnostics only: nothing is selected, repaired or admitted'])


# ---- causal decision structure (counts only: no prices, no returns, no labels) -------------------------------------------------------------

def decision_structure(bars: Iterable[RawCandle], *, spec: rl.LabelSpec | None = None, freshness_seconds: int | None = None,
                       anomalies: Sequence = ()) -> dict:
    """Counts of (a) decision-time eligibility (everything knowable at the decision clock, same gates and order as
    `research_labels.build_dataset`) and (b) ex-post structural feasibility of the future entry / label path. Uses NO price: no
    return, label, feature or model is produced. `freshness_seconds=None` = only observed_at <= decision for the history and no limit
    on the current bar's lateness; an int limits the current decision bar as `max_bar_lateness_seconds` does. Overlap sampling is not
    applied (every eligible observation is counted once). Reasons are reported EXCLUSIVE (first failing gate, builder order) and
    NON-EXCLUSIVE (each gate evaluated independently)."""
    base = spec or rl.LabelSpec()
    if freshness_seconds is not None:
        base = replace(base, max_bar_lateness_seconds=freshness_seconds)
    c = base.contract
    anomalies = rl._check_intervals(anomalies)
    horizon, delay = timedelta(seconds=c.label_horizon_seconds), timedelta(seconds=c.max_entry_delay_seconds)
    late_limit = None if freshness_seconds is None else timedelta(seconds=freshness_seconds)
    expiry = timedelta(seconds=base.entry_expiry_seconds)
    steps = c.label_horizon_seconds // 60
    bar_why, day_why = Counter(), Counter()
    dec_ex, dec_non, st_ex, st_non = Counter(), Counter(), Counter(), Counter()
    by_symbol: dict = {}
    total_in = 0
    for b in bars:
        total_in += 1
        if not is_regular(b.event_at, c):
            bar_why['EXTENDED_OR_OFF_GRID'] += 1
        elif b.available_at < b.event_at + MINUTE:
            bar_why['BAR_NOT_COMPLETE'] += 1
        else:
            by_symbol.setdefault(b.symbol, []).append(b)
    eligible_set, feasible_set = [], []
    for symbol, sbars in sorted(by_symbol.items()):
        days: dict = {}
        for b in sorted(sbars, key=lambda x: x.event_at):
            days.setdefault(_kst(b.event_at).date(), []).append(b)
        for day, L in sorted(days.items()):
            open_dt, close_dt = datetime.combine(day, rl._hm(c.trading_start), KST), datetime.combine(day, rl._hm(c.trading_end), KST)
            if L[0].event_at != open_dt:
                day_why['PARTIAL_DAY_NO_OPENING_BAR'] += 1
                dec_ex['DAY_NO_OPENING_BAR_BARS'] += len(L)
                continue
            by_event = {b.event_at: b for b in L}
            newer_known = [None] * len(L)
            cur = None
            for i in range(len(L) - 1, -1, -1):
                newer_known[i] = cur
                cur = L[i].available_at if cur is None else min(cur, L[i].available_at)
            for i, last in enumerate(L):
                dec = _kst(last.available_at)
                if i < base.warmup_bars - 1:
                    dec_ex['WARMUP'] += 1
                    dec_non['WARMUP'] += 1
                    continue
                w = L[i - base.warmup_bars + 1:i + 1]
                nk = newer_known[i]
                conds = []                                           # builder order
                if nk is not None and nk == last.available_at:
                    conds.append('SUPERSEDED_SAME_DECISION_TIME')
                if nk is not None and nk < last.available_at:
                    conds.append('SUPERSEDED_BY_EARLIER_KNOWN_NEWER_BAR')
                if last.event_at - w[0].event_at != (base.warmup_bars - 1) * MINUTE:
                    conds.append('MISSING_BAR_IN_WINDOW')
                if dec.date() != day or not open_dt <= dec < close_dt:
                    conds.append('DECISION_OUTSIDE_SESSION')
                if late_limit is not None and dec - (last.event_at + MINUTE) > late_limit:
                    conds.append('LATE_DECISION_BAR')
                if any(b.available_at > dec for b in w):
                    conds.append('WINDOW_BAR_NOT_AVAILABLE_AT_DECISION')
                if any(b.volume <= 0 for b in w):
                    conds.append('ZERO_VOLUME_IN_WINDOW')
                if rl._hit(anomalies, w[0].event_at, last.event_at + MINUTE):
                    conds.append('ANOMALY_INTERVAL')
                for k in conds:
                    dec_non[k] += 1
                if conds:
                    dec_ex[conds[0]] += 1
                    continue
                dec_ex['ELIGIBLE'] += 1
                eligible_set.append((symbol, day))
                sched = datetime.combine(dec.date(), time(dec.hour, dec.minute), KST) + MINUTE
                if sched + horizon + MINUTE > close_dt:
                    st_ex['HORIZON_PAST_SESSION_END'] += 1
                    st_non['HORIZON_PAST_SESSION_END'] += 1
                    continue
                entry = by_event.get(sched)
                entry_reasons, span_reason = [], None
                if entry is None:
                    entry_reasons.append('NO_FILL_ENTRY_BAR_MISSING')
                else:
                    if entry.event_at - dec > delay:
                        entry_reasons.append('NO_FILL_ENTRY_DELAY')
                    if entry.available_at - dec > expiry:
                        entry_reasons.append('NO_FILL_ENTRY_BAR_LATE')
                    if entry.volume <= 0:
                        entry_reasons.append('NO_FILL_ENTRY_ZERO_VOLUME')
                    n_span = (entry.event_at + horizon - last.event_at) // MINUTE
                    span = [x for x in (by_event.get(last.event_at + k * MINUTE) for k in range(1, n_span + 1)) if x is not None]
                    path = [b for b in span if b.event_at >= entry.event_at]
                    path_late = max((b.available_at - (b.event_at + MINUTE) for b in span), default=timedelta(0))
                    if len(span) != n_span:
                        span_reason = 'DECISION_TO_EXIT_GAP' if len(path) == steps + 1 else 'LABEL_PATH_INCOMPLETE'
                    elif len(path) != steps + 1:
                        span_reason = 'LABEL_PATH_INCOMPLETE'
                    elif path[-1].event_at - path[0].event_at != horizon:
                        span_reason = 'LABEL_PATH_GAP'
                    elif any(b.volume <= 0 for b in span):
                        span_reason = 'LABEL_PATH_ZERO_VOLUME'
                    elif base.max_path_lateness_seconds is not None and path_late > timedelta(seconds=base.max_path_lateness_seconds):
                        span_reason = 'LABEL_PATH_LATE_BAR'
                    elif rl._hit(anomalies, last.event_at + MINUTE, path[-1].event_at + MINUTE):
                        span_reason = 'LABEL_PATH_ANOMALY'
                allr = entry_reasons + ([span_reason] if span_reason else [])
                for k in allr:
                    st_non[k] += 1
                if allr:
                    st_ex[allr[0]] += 1
                else:
                    st_ex['STRUCTURALLY_FEASIBLE'] += 1
                    feasible_set.append((symbol, day))
    elig = dec_ex.get('ELIGIBLE', 0)
    feas = st_ex.get('STRUCTURALLY_FEASIBLE', 0)

    def cover(pairs):
        syms, dts = Counter(s for s, _ in pairs), sorted({d for _, d in pairs})
        return dict(count=len(pairs), distinct_dates=len(dts), distinct_symbols=len(syms),
                    first_date=dts[0].isoformat() if dts else None, last_date=dts[-1].isoformat() if dts else None,
                    per_symbol_min=min(syms.values()) if syms else 0, per_symbol_max=max(syms.values()) if syms else 0)
    observations = sum(v for k, v in dec_ex.items() if k not in ('DAY_NO_OPENING_BAR_BARS',))
    excl = {k: v for k, v in dec_ex.items() if k not in ('ELIGIBLE', 'DAY_NO_OPENING_BAR_BARS')}
    return dict(
        freshness_seconds=freshness_seconds, warmup_bars=base.warmup_bars, input_bars=total_in, bar_exclusions=dict(bar_why),
        day_exclusions=dict(day_why), observations=observations,
        denominators=dict(observations='regular, complete, symbol-days with the opening bar: every bar is one observation (incl. WARMUP)',
                          eligible_over='observations', feasible_over='eligible'),
        decision=dict(eligible=elig, eligible_share=(elig / observations) if observations else None, exclusive={k: v for k, v in excl.items()},
                      non_exclusive=dict(dec_non), coverage=cover(eligible_set)),
        structural=dict(feasible=feas, feasible_share=(feas / elig) if elig else None,
                        exclusive={k: v for k, v in st_ex.items() if k != 'STRUCTURALLY_FEASIBLE'}, non_exclusive=dict(st_non),
                        coverage=cover(feasible_set)),
        notes=['decision eligibility is knowable at the decision clock; structural feasibility is ex post (attrition statistics only, never a filter)',
               'no price, return, label or model is used; overlap sampling is not applied',
               'DAY_NO_OPENING_BAR_BARS counts bars of symbol-days dropped for a missing opening bar (outside `observations`)'])


def causal_sensitivity(snapshot: RawSnapshot, windows: Sequence = FRESHNESS_WINDOWS, spec: rl.LabelSpec | None = None) -> dict:
    """decision_structure for each freshness window (None = history observed<=decision only). Reports; never recommends one."""
    return dict(windows={('observed_only' if w is None else str(w)): decision_structure(snapshot.stock_bars, spec=spec, freshness_seconds=w,
                                                                                    anomalies=snapshot.approval.quarantine_intervals)
                         for w in windows}, recommendation=None, note='sensitivity only; no threshold is chosen from counts')


# ---- label admission: separate from preparation, CLOSED ------------------------------------------------------------------------------

def label_admission(snapshot: Any) -> dict:
    """Blockers for generating labels from this snapshot. Always `admitted=False`: preparation / quality never admits."""
    blockers = ['ACTUAL_PILOT_VERIFICATION_NOT_DONE', 'EXPLICIT_ADMISSION_NOT_GRANTED', 'CALENDAR_UNVERIFIED', 'POINT_IN_TIME_UNIVERSE_UNVERIFIED',
                'ADJUSTED_PRICES_UNVERIFIED', 'AVAILABLE_AT_IS_OBSERVATION_PROXY', 'INDEX_TIME_SEMANTICS_UNRESOLVED']
    if not isinstance(snapshot, RawSnapshot):
        blockers.insert(0, 'NOT_A_RAW_SNAPSHOT')
    return dict(admitted=False, status=NOT_ADMITTED, blockers=blockers)


def require_label_admission(snapshot: Any):
    """Fail closed: never returns. There is deliberately no accepting path until an approved verification exists."""
    raise LabelAdmissionBlocked('real RAW label admission is closed: ' + ', '.join(label_admission(snapshot)['blockers']))


# ---- explicit RESEARCH_ONLY label mode (separate from the formal label gate above) ------------------------------------------------------

RESEARCH_MODE = 'RAW_RESEARCH_FIXED_COHORT_OBSERVED_DAYS'


def build_raw_research_dataset(snapshot: RawSnapshot, expected_source_sha256: str, *, spec: rl.LabelSpec | None = None, exclude_intervals=()):
    """Explicitly authorised research-only labels from a digest-bound `RawSnapshot` (fixed cohort, observed days, observed-at proxy).

    This does NOT open `label_admission` / `require_label_admission` (those stay closed and formal promotion stays impossible); it is a
    separate mode whose output is graded RESEARCH_ONLY with every evidence flag False. The snapshot must still bind to the EXTERNALLY
    recorded digest. Index feeds are NOT used (event-time semantics unresolved): index features stay missing. Quarantine/anomaly
    intervals are passed explicitly and recorded in the manifest."""
    if not isinstance(snapshot, RawSnapshot) or snapshot.manifest.get('source_sha256') != expected_source_sha256:
        raise SnapshotRejected('snapshot is not bound to the externally recorded expected digest')
    ap = snapshot.approval
    binding = dict(mode=RESEARCH_MODE, source_sha256=expected_source_sha256, approval_sha256=ap.approval_sha256, snapshot_id=ap.snapshot_id,
                   cohort=sorted(ap.cohort), event_start=_kst(ap.event_start).isoformat(), event_end=_kst(ap.event_end).isoformat(),
                   collected_cutoff=_kst(ap.collected_cutoff).isoformat(), stock_source=ap.stock_source, index_features_used=False,
                   assumptions=sorted(ap.assumptions))
    return rl._build(snapshot.stock_bars, origin=RAW_RESEARCH, allowed_source=ap.stock_source, spec=spec, index_bars=None,
                     exclude_intervals=exclude_intervals, source_binding=binding)


# ---- synthetic-fixture sensitivity (reporting only) --------------------------------------------------------------------------------------

def lag_sensitivity(bars: Iterable[RawCandle], *, windows: Sequence[int] = DEFAULT_THRESHOLDS, spec: rl.LabelSpec | None = None,
                    index_bars: Mapping | None = None) -> dict:
    """For each current-bar freshness window (seconds): decision-eligible observations, labelable rows (keep_all, before any overlap
    sampling) split into WAIT / ENTER-reference, non-overlapping rows, late-decision exclusions. SYNTHETIC fixtures only (build_dataset
    refuses RAW). NO window is recommended."""
    items = list(bars)
    base = spec or rl.LabelSpec()
    out = dict(windows={}, lag=lag_profile([b for b in items if isinstance(b, RawCandle)], windows),
               denominator_note='eligible = decision-time eligible observations (after warm-up and every knowable gate); labelable = eligible minus ex-post exclusions',
               recommendation=None, note='sensitivity only; no optimal threshold is chosen from counts or volume')
    for w in windows:
        keep = rl.build_dataset(items, origin=rl.SYNTHETIC, spec=replace(base, max_bar_lateness_seconds=w, overlap='keep_all'), index_bars=index_bars)
        non = rl.build_dataset(items, origin=rl.SYNTHETIC, spec=replace(base, max_bar_lateness_seconds=w, overlap='non_overlapping'), index_bars=index_bars)
        m = keep.manifest
        enter = sum(1 for r in keep.rows if r['features']['ref_ma_cross_up'])
        out['windows'][str(w)] = dict(
            eligible=m['decision_eligible_observations'], labelable=m['rows'], wait=m['rows'] - enter, enter_reference=enter,
            non_overlapping=non.manifest['rows'], late_decision_bar=m['row_exclusions'].get('LATE_DECISION_BAR', 0),
            superseded=sum(v for k, v in m['row_exclusions'].items() if k.startswith('SUPERSEDED')),
            ex_post=sum(m['ex_post_exclusions'].values()))
    return out
