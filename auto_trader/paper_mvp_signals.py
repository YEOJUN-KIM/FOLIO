"""FOLIO-STRATEGY-BASELINE-V1: PAPER-only, default-OFF *signal* layer (market / scalp / swing). Pure functions: no I/O, no DB,
no network, no orders, no clock (the caller passes `as_of`). It produces labelled signals and, through the existing allocation
interface (`AllocationSignals`), may only LOWER the automatic operating amount. It never sizes, buys or sells, and never touches
held lots' exits, the emergency latch, manual orders or LIVE.

Baseline v1 = "a research-informed first strategy to be improved by PAPER results"; first-period returns are NOT an acceptance
criterion. Every number below is an EXPERIMENT parameter (`BASELINE_V1`), none is validated on Korean data here.

Evidence (what was and was not verified; this module's author had no network access, so nothing was re-read from the sources):
* ORB  - Zarattini, Barbon, Aziz (2024) "Can Day Trading Really Be Profitable?" (US ETF/stocks-in-play, 5-minute opening range,
  trade the breakout direction, "relative volume >= 100 % of the 14-day average" as stocks-in-play filter, stop 10 % of ATR14).
  Taken from memory of the paper and its public QuantConnect re-implementation; the original text was NOT re-verified; US data,
  not KRX. Used here: 5 one-minute bars as the opening range, long breakout only, relative-volume >= 1.0 over 14 prior days.
  NOT used: short side (not available in this PAPER engine), ATR stop (no daily ATR contract) -> reported, not invented.
* Volatility-managed exposure - Moreira & Muir (2017, J. Finance): scale risk inversely to recent realised variance. Only the
  idea is used: realised volatility is REPORTED (`vol_scale`, record-only); the market state uses a ratio gate. Constant c unvalidated.
* Korean short-term reversal / momentum (KCI ART002987582) and KOSPI intraday momentum (MDPI JRFM 15(11):523): NOT readable in
  this session. Only the general direction is assumed: short-horizon reversal, medium-horizon trend. Parameters are unvalidated.
* Qlib / Freqtrade / LEAN: concepts only (point-in-time features, no look-ahead, strategy/execution separation). No code copied.

Time rule: intraday uses only bars whose minute ended (plus declared clock uncertainty) at `as_of`; daily uses only dates strictly
before the KST date of `as_of` (the same-day daily bar is still forming). Missing data -> `UNAVAILABLE`, never a guessed score.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Mapping, Sequence

KST = timezone(timedelta(hours=9))
MINUTE = timedelta(minutes=1)
LONG, NONE, UNAVAILABLE = "LONG", "NONE", "UNAVAILABLE"
ENV = "FOLIO_MVP_SIGNALS"          # must equal "BASELINE_V1"; anything else = OFF


@dataclass(frozen=True)
class SignalParams:
    # scalp (ORB / relative volume / approximate VWAP / spread)
    opening_range_minutes: int = 5          # Zarattini 5-min opening range (US); KRX suitability unverified
    min_rel_volume: Decimal = Decimal(1)    # Zarattini "stocks in play" >= 100 % of 14-day average
    rel_volume_days: int = 14               # Zarattini; days of same-time history required (fewer -> UNAVAILABLE)
    max_spread_pct: Decimal = Decimal("0.5")  # EXPERIMENT; Scout's own gate (default 1 %) still applies first
    require_rel_volume: bool = True         # without same-time history the scalp signal stays UNAVAILABLE
    # swing (completed daily bars)
    trend_days: int = 50                    # EXPERIMENT: close above its 50-day mean
    rs_days: int = 60                       # EXPERIMENT: stock return over benchmark return, same window
    reversal_days: int = 5                  # EXPERIMENT: assumed short-horizon reversal -> prefer a pullback
    reversal_max_return: Decimal = Decimal(0)  # 5-day return must be <= this (no chasing)
    # market (benchmark daily closes)
    market_trend_days: int = 60             # EXPERIMENT
    vol_days: int = 20                      # realised-vol window
    vol_ref_days: int = 120                 # reference window for the vol ratio
    max_vol_ratio: Decimal = Decimal("1.5")  # UP only if recent vol <= 1.5x reference; else FLAT
    flat_band: Decimal = Decimal("0.02")    # within +-2 % of the trend mean = FLAT


BASELINE_V1 = SignalParams()


def from_environment(environ=None) -> SignalParams | None:
    env = os.environ if environ is None else environ
    return BASELINE_V1 if env.get(ENV) == "BASELINE_V1" else None


@dataclass(frozen=True)
class Signal:
    state: str                       # LONG | NONE | UNAVAILABLE
    reasons: tuple = ()
    facts: Mapping = field(default_factory=dict)


@dataclass(frozen=True)
class DailyBar:
    day: date                        # KST trading date
    close: Decimal
    volume: Decimal | None = None


@dataclass(frozen=True)
class DailyContext:
    """What a data source may supply (optional hook `source.daily_context(now)`; no source implements it today)."""
    benchmarks: Mapping[str, Sequence[DailyBar]] = field(default_factory=dict)      # "KOSPI"/"KOSDAQ" -> daily bars
    stocks: Mapping[str, Sequence[DailyBar]] = field(default_factory=dict)          # symbol -> daily bars
    market_of: Mapping[str, str] = field(default_factory=dict)                      # symbol -> benchmark key
    volume_history: Mapping[str, Sequence[Decimal]] = field(default_factory=dict)   # symbol -> prior days' cumulative volume at the same minute


def _num(v):
    return v if isinstance(v, Decimal) and v.is_finite() else None


def _closes(bars, as_of: datetime):
    """Completed daily closes strictly before the KST date of `as_of`, ascending, deduplicated; None on any invalid/duplicate data."""
    today = as_of.astimezone(KST).date()
    out, seen = [], set()
    for b in bars or ():
        if not isinstance(b, DailyBar) or not isinstance(b.day, date) or _num(b.close) is None or b.close <= 0 or b.day in seen:
            return None
        seen.add(b.day)
        if b.day < today:
            out.append((b.day, b.close))
    out.sort()
    return [c for _, c in out]


def _mean(xs):
    return sum(xs) / Decimal(len(xs))


# ------------------------------------------------------------------------------------------------------- market
def market_signal(bars, as_of: datetime, p: SignalParams = BASELINE_V1) -> Signal:
    """UP / FLAT / DOWN from one benchmark's completed daily closes (state in `facts['state']`; `state` is LONG=UP, NONE=FLAT/DOWN)."""
    closes = _closes(bars, as_of)
    need = max(p.market_trend_days, p.vol_ref_days + 1)
    if closes is None:
        return Signal(UNAVAILABLE, ("MARKET_DATA_INVALID",))
    if len(closes) < need:
        return Signal(UNAVAILABLE, ("MARKET_HISTORY_SHORT",), {"have": len(closes), "need": need})
    mean = _mean(closes[-p.market_trend_days:])
    last = closes[-1]
    rets = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]

    def stdev(xs):
        m = _mean(xs)
        return (sum((x - m) ** 2 for x in xs) / Decimal(len(xs) - 1)).sqrt()
    recent, ref = stdev(rets[-p.vol_days:]), stdev(rets[-p.vol_ref_days:])
    ratio = recent / ref if ref > 0 else None
    # Moreira-Muir idea, record only: exposure multiplier inversely proportional to recent vol relative to its reference (capped at 1)
    vol_scale = min(Decimal(1), ref / recent) if recent > 0 else Decimal(1)
    gap = last / mean - 1
    facts = dict(last=last, mean=mean, gap=gap, vol_ratio=ratio, vol_scale=vol_scale)
    if gap < -p.flat_band:
        return Signal(NONE, ("MARKET_DOWN",), {**facts, "state": "DOWN"})
    if gap > p.flat_band and ratio is not None and ratio <= p.max_vol_ratio:
        return Signal(LONG, ("MARKET_UP",), {**facts, "state": "UP"})
    return Signal(NONE, ("MARKET_FLAT_OR_VOLATILE",), {**facts, "state": "FLAT"})


def sector_signal(*_a, **_k) -> Signal:
    return Signal(UNAVAILABLE, ("NO_SECTOR_SERIES_CONTRACT",))      # no existing daily sector series contract


# -------------------------------------------------------------------------------------------------------- swing
def swing_signal(symbol, ctx: DailyContext, as_of: datetime, p: SignalParams = BASELINE_V1) -> Signal:
    """Pullback inside an uptrend with positive relative strength, on COMPLETED daily bars only. Independent of the scalp signal."""
    closes = _closes(ctx.stocks.get(symbol), as_of)
    bench_key = ctx.market_of.get(symbol)
    bench = _closes(ctx.benchmarks.get(bench_key), as_of) if bench_key else None
    if closes is None or bench is None:
        return Signal(UNAVAILABLE, ("SWING_DATA_UNAVAILABLE",))
    need = max(p.trend_days, p.rs_days + 1, p.reversal_days + 1)
    if len(closes) < need or len(bench) < p.rs_days + 1:
        return Signal(UNAVAILABLE, ("SWING_HISTORY_SHORT",), {"have": len(closes), "need": need})
    trend = closes[-1] > _mean(closes[-p.trend_days:])
    rs = (closes[-1] / closes[-1 - p.rs_days] - 1) - (bench[-1] / bench[-1 - p.rs_days] - 1)
    rev = closes[-1] / closes[-1 - p.reversal_days] - 1
    from .paper_mvp_exits import catr               # lazy: that module imports this one
    facts = dict(trend_up=trend, relative_strength=rs, reversal_return=rev, catr=catr(closes))   # BASELINE-05: exit input
    reasons = tuple(r for ok, r in ((trend, "TREND_NOT_UP"), (rs > 0, "RS_NOT_POSITIVE"), (rev <= p.reversal_max_return, "NO_PULLBACK")) if not ok)
    return Signal(NONE if reasons else LONG, reasons or ("SWING_OK",), facts)


# -------------------------------------------------------------------------------------------------------- scalp
def scalp_signal(symbol, rows, orderbook, as_of: datetime, clock_uncertainty, ctx: DailyContext | None = None,
                 p: SignalParams = BASELINE_V1) -> Signal:
    """Long-only ORB breakout + above approximate VWAP + same-time relative volume + spread, from today's completed 1m rows.
    `components` lists each part as LONG/NONE/UNAVAILABLE so what is really connected stays visible."""
    guard = clock_uncertainty if isinstance(clock_uncertainty, timedelta) and clock_uncertainty > timedelta(0) else None
    if guard is None:
        return Signal(UNAVAILABLE, ("CLOCK_UNCERTAINTY_UNDECLARED",))
    local = as_of.astimezone(KST)
    open_at = local.replace(hour=9, minute=0, second=0, microsecond=0)
    bars = {}
    for r in rows or ():
        ev, price = r.get("event_at"), r.get("close_price")
        if r.get("symbol") != symbol or not isinstance(ev, datetime) or ev.utcoffset() is None:
            continue
        avail = r.get("available_at")
        if isinstance(avail, datetime) and avail > as_of:
            continue                                                    # not yet known at as_of (no look-ahead)
        k = ev.astimezone(KST)
        if k < open_at or k.date() != open_at.date() or ev + MINUTE + guard > as_of or _num(price) is None:
            continue
        bars[k] = r
    n = p.opening_range_minutes
    opening = [open_at + i * MINUTE for i in range(n)]
    comp = {}
    if any(m not in bars for m in opening) or any(_num(bars[m].get(k)) is None for m in opening for k in ("high_price", "low_price")):
        comp["orb"] = Signal(UNAVAILABLE, ("OPENING_RANGE_INCOMPLETE",))
    else:
        hi = max(bars[m]["high_price"] for m in opening)
        later = sorted(k for k in bars if k >= open_at + n * MINUTE)
        if not later:
            comp["orb"] = Signal(NONE, ("OPENING_RANGE_STILL_FORMING",), {"high": hi})
        else:
            last = bars[later[-1]]["close_price"]
            comp["orb"] = Signal(LONG if last > hi else NONE, ("ORB_BREAKOUT",) if last > hi else ("NO_BREAKOUT",), {"high": hi, "last": last})
    vol = Decimal(0)
    pv = Decimal(0)
    exact = True
    for k in sorted(bars):
        r = bars[k]
        v = r.get("volume")
        if _num(v) is None or v < 0 or any(_num(r.get(f)) is None for f in ("high_price", "low_price")):
            vol = None
            break
        t = r.get("turnover")
        if _num(t) is not None and t >= 0:
            pv += t
        else:
            exact = False
            pv += (r["high_price"] + r["low_price"] + r["close_price"]) / 3 * v
        vol += v
    if vol is None or not bars or vol <= 0:
        comp["vwap"] = Signal(UNAVAILABLE, ("VWAP_NO_VOLUME",))
    else:
        vwap = pv / vol
        last = bars[max(bars)]["close_price"]
        comp["vwap"] = Signal(LONG if last > vwap else NONE, ("ABOVE_VWAP",) if last > vwap else ("BELOW_VWAP",),
                              {"vwap": vwap, "basis": "EXACT_TURNOVER" if exact else "TYPICAL_APPROXIMATION"})
    hist = (ctx.volume_history.get(symbol) if ctx else None)
    hist = [h for h in (hist or ()) if _num(h) is not None and h >= 0]
    cum = sum((bars[m]["volume"] for m in opening if m in bars and _num(bars[m].get("volume")) is not None), Decimal(0))
    if len(hist) < p.rel_volume_days or any(m not in bars for m in opening) or _mean(hist[-p.rel_volume_days:]) <= 0:
        comp["rel_volume"] = Signal(UNAVAILABLE, ("NO_SAME_TIME_VOLUME_HISTORY",), {"have": len(hist), "need": p.rel_volume_days})
    else:
        rel = cum / _mean(hist[-p.rel_volume_days:])
        comp["rel_volume"] = Signal(LONG if rel >= p.min_rel_volume else NONE, ("REL_VOLUME_OK",) if rel >= p.min_rel_volume else ("REL_VOLUME_LOW",), {"rel": rel})
    sp = getattr(orderbook, "spread_pct", None) if getattr(orderbook, "status", None) == "OK" else None
    if _num(sp) is None:
        comp["spread"] = Signal(UNAVAILABLE, ("SPREAD_UNKNOWN",))
    else:
        comp["spread"] = Signal(LONG if sp <= p.max_spread_pct else NONE, ("SPREAD_OK",) if sp <= p.max_spread_pct else ("SPREAD_WIDE",), {"spread_pct": sp})
    required = ["orb", "vwap", "spread"] + (["rel_volume"] if p.require_rel_volume else [])
    from .paper_mvp_exits import atr_1m             # lazy: that module imports this one
    facts = {"components": {k: dict(state=v.state, reasons=v.reasons) for k, v in comp.items()},
             "orb_high": comp["orb"].facts.get("high"), "atr_1m": atr_1m([bars[k] for k in sorted(bars)])}   # BASELINE-05: exit inputs
    missing = tuple(f"{k.upper()}_UNAVAILABLE" for k in required if comp[k].state == UNAVAILABLE)
    if missing:
        return Signal(UNAVAILABLE, missing, facts)
    failed = tuple(r for k in required if comp[k].state == NONE for r in comp[k].reasons)
    return Signal(NONE if failed else LONG, failed or ("SCALP_OK",), facts)


# ------------------------------------------------------------------------------------------------------ aggregate
@dataclass(frozen=True)
class SignalReport:
    market: Signal                   # kept for older callers: the single benchmark's signal when exactly one is involved, else UNAVAILABLE
    sector: Signal
    scalp: Mapping[str, Signal]
    swing: Mapping[str, Signal]
    market_state: str | None         # "UP"|"FLAT"|"DOWN"|None  -> AllocationSignals.market (see `evaluate`; NOT a whole-market claim)
    scalp_score: float | None        # share of checked symbols with a LONG scalp signal; None unless EVERY symbol is evaluable
    swing_score: float | None
    params: str = "BASELINE_V1"
    # FOLIO-BASELINE-05: each symbol is judged against ITS OWN benchmark (KOSPI or KOSDAQ). None = a report built by hand (older tests):
    # no per-symbol gate then. `evaluate` always fills it, and a symbol without a clear benchmark is UNAVAILABLE (= blocked).
    market_by_symbol: Mapping[str, Signal] | None = None


def evaluate(symbols, pipeline_input, as_of: datetime, ctx: DailyContext | None, p: SignalParams = BASELINE_V1) -> SignalReport:
    books = {getattr(b, "symbol", None): b for b in getattr(pipeline_input, "orderbooks", ())}
    rows = tuple(getattr(pipeline_input, "candle_rows", ()))
    unc = getattr(pipeline_input, "clock_uncertainty", None)
    scalp = {s: scalp_signal(s, rows, books.get(s), as_of, unc, ctx, p) for s in symbols}
    swing = {s: swing_signal(s, ctx, as_of, p) if ctx else Signal(UNAVAILABLE, ("NO_DAILY_CONTEXT",)) for s in symbols}
    by_key, per = {}, {}
    for s in symbols:
        key = ctx.market_of.get(s) if ctx else None
        if ctx is None:
            per[s] = Signal(UNAVAILABLE, ("NO_DAILY_CONTEXT",))
        elif key is None or key not in ctx.benchmarks:
            per[s] = Signal(UNAVAILABLE, ("MARKET_BENCHMARK_UNKNOWN",))      # ambiguous or missing mapping: this symbol is blocked
        else:
            if key not in by_key:
                by_key[key] = market_signal(ctx.benchmarks[key], as_of, p)
            per[s] = by_key[key]
    states = {s: (v.facts.get("state") if v.state != UNAVAILABLE else None) for s, v in per.items()}
    open_states = [v for v in states.values() if v in ("UP", "FLAT")]
    # AllocationSignals.market is only a gate for "is there any symbol whose OWN market allows an entry": UP if one is UP, FLAT if only
    # flat ones, DOWN if every judged symbol's market is down, None (uncertain) otherwise. Per-symbol detail stays in `market_by_symbol`.
    if open_states:
        state = "UP" if "UP" in open_states else "FLAT"
    elif states and all(v == "DOWN" for v in states.values()):
        state = "DOWN"
    else:
        state = None
    keys = {ctx.market_of.get(s) for s in symbols} if ctx else set()
    mk = (by_key[next(iter(keys))] if len(keys) == 1 and next(iter(keys)) in by_key else
          Signal(UNAVAILABLE, ("NO_DAILY_CONTEXT",) if ctx is None else ("MARKET_MIXED_OR_UNKNOWN",)))

    def score(group):
        if not group or any(s.state == UNAVAILABLE for s in group.values()):
            return None                                                 # a partial score would be an invented number
        return sum(s.state == LONG for s in group.values()) / len(group)
    return SignalReport(mk, sector_signal(), scalp, swing, state, score(scalp), score(swing), market_by_symbol=per)


def market_allows(report: SignalReport, symbol: str) -> bool:
    """A symbol may be entered only if ITS benchmark is judged and not DOWN (FLAT/UP both allow, as the single-market gate always did)."""
    if report.market_by_symbol is None:
        return True
    sig = report.market_by_symbol.get(symbol)
    return sig is not None and sig.state != UNAVAILABLE and sig.facts.get("state") in ("UP", "FLAT")


def entry_symbols(report: SignalReport, held=()) -> tuple:
    """(scalp symbols, swing symbols, not_entered {symbol: why}). A symbol is eligible for a strategy ONLY when that strategy's own
    signal is LONG: NONE and UNAVAILABLE (uncertain) both mean no new entry for that strategy. Symbols already held (automatic or
    manual) are never eligible (no second allocation/order on the same symbol)."""
    held = set(held)
    scalp = tuple(s for s, v in report.scalp.items() if v.state == LONG and s not in held and market_allows(report, s))
    swing = tuple(s for s, v in report.swing.items() if v.state == LONG and s not in held and market_allows(report, s))
    why = {}
    for s in report.scalp:
        if s in held:
            why[s] = "ALREADY_HELD"
        elif not market_allows(report, s):
            why[s] = "MARKET_BLOCKED"
        elif s not in scalp and s not in swing:
            why[s] = "SCALP_" + report.scalp[s].state + "/SWING_" + report.swing[s].state
    return scalp, swing, why


def to_allocation(base, report: SignalReport, held=()):
    """Fill only what is connected. Scores go in only as a PAIR (allocation treats one without the other as a conflict -> cash).
    Per-strategy candidate symbols are always supplied once a report exists (BASELINE-04), so uncertain symbols can never be entered."""
    both = report.scalp_score is not None and report.swing_score is not None
    scalp, swing, _ = entry_symbols(report, held)
    return replace(base, market=report.market_state, scalp_score=report.scalp_score if both else None,
                   swing_score=report.swing_score if both else None, scalp_symbols=scalp, swing_symbols=swing)


def summary(report: SignalReport) -> dict:
    per = report.market_by_symbol or {}
    judged = {v.facts.get("state") for v in per.values() if v.state != UNAVAILABLE}         # states of symbols whose benchmark WAS judged
    unjudged = sorted(s for s, v in per.items() if v.state == UNAVAILABLE)
    # `mixed` = the judged symbols disagree (e.g. one UP and one DOWN). A symbol without a judged benchmark is not a state: it is listed
    # in `unjudged` (and is blocked from entry), so {UP + unknown} is NOT "mixed". A gate for "some symbol may enter", never a whole-market statement.
    return dict(params=report.params,
                market=dict(state=report.market_state, reasons=list(report.market.reasons), scope="PER_SYMBOL_BENCHMARK",
                            mixed=len(judged) > 1, judged_states=sorted(str(x) for x in judged), unjudged=unjudged),
                sector=dict(state=report.sector.state, reasons=list(report.sector.reasons)),
                scalp={s: dict(state=v.state, reasons=list(v.reasons)) for s, v in report.scalp.items()},
                swing={s: dict(state=v.state, reasons=list(v.reasons)) for s, v in report.swing.items()},
                scalp_symbols=[s for s, v in report.scalp.items() if v.state == LONG],
                swing_symbols=[s for s, v in report.swing.items() if v.state == LONG],
                scalp_score=report.scalp_score, swing_score=report.swing_score, real_data_verified=False,
                market_by_symbol=None if report.market_by_symbol is None else
                {s: dict(state=v.facts.get("state") if v.state != UNAVAILABLE else None, reasons=list(v.reasons))
                 for s, v in report.market_by_symbol.items()},
                evidence="EXPERIMENT_UNVALIDATED")
