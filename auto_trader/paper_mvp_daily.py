"""FOLIO-BASELINE-02: pure builders turning EXISTING Toss 1d candles / index 1d candles / stored 1m history into the signal layer's
`DailyContext`. No I/O, no clock, no network. Nothing here is verified against real responses: every limit below is a fail-closed
sanity check, not a provider contract. What is NOT confirmed (and therefore reported, never assumed): whether daily closes are split-/
rights-adjusted, what a daily bar's timestamp labels, the KRX trading calendar for past days, and sector series (no endpoint is used).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal

from .paper_mvp_signals import KST, DailyBar, DailyContext, SignalParams, BASELINE_V1

MARKETS = ("KOSPI", "KOSDAQ")                 # the only index series the existing client supports (1m/1d)
DAILY_COUNT = 200                             # one page (the measured/allowed page size); >= market need (121) + margin
MAX_CLOSE_JUMP = Decimal("0.30")              # KRX daily price limit is +-30 %: a larger close-to-close move = unadjusted split/rights suspect
MAX_CALENDAR_GAP = timedelta(days=10)         # longest plausible closure (holiday streak); a calendar is NOT available for past days
ADJUSTMENT = "UNCONFIRMED"                    # whether the provider adjusts past closes is not documented in this repository
LABEL_SEMANTICS = "UNCONFIRMED"               # whether the 1d timestamp is the session start, end or a date label


def daily_bars(candles, fetch_started: datetime, p: SignalParams = BASELINE_V1):
    """Provider 1d candles -> (tuple[DailyBar] ascending, reason or None). Only bars whose KST date is BEFORE the KST date the request
    started count as complete (the same-day bar may still be forming). Any malformed/duplicate/weekend/discontinuous data -> (None, reason)."""
    if fetch_started.utcoffset() is None:
        return None, "FETCH_TIME_NAIVE"
    today = fetch_started.astimezone(KST).date()
    out, seen = [], set()
    for c in candles or ():
        ts = getattr(c, "timestamp", None)
        if isinstance(ts, str):
            try:
                ts = datetime.fromisoformat(ts)
            except ValueError:
                return None, "BAD_TIMESTAMP"
        close, vol = getattr(c, "close_price", None), getattr(c, "volume", None)
        if not isinstance(ts, datetime) or ts.utcoffset() is None:
            return None, "BAD_TIMESTAMP"
        if not isinstance(close, Decimal) or not close.is_finite() or close <= 0:
            return None, "BAD_CLOSE"
        if vol is not None and not (isinstance(vol, Decimal) and vol.is_finite() and vol >= 0):
            return None, "BAD_VOLUME"
        day = ts.astimezone(KST).date()
        if day in seen:
            return None, "DUPLICATE_DAY"
        seen.add(day)
        if day.weekday() >= 5:
            return None, "WEEKEND_BAR"
        if day < today:
            out.append(DailyBar(day, close, vol))
    out.sort(key=lambda b: b.day)
    for a, b in zip(out, out[1:]):
        if abs(b.close / a.close - 1) > MAX_CLOSE_JUMP:
            return None, "CLOSE_JUMP_SPLIT_OR_ADJUSTMENT_SUSPECT"
        if b.day - a.day > MAX_CALENDAR_GAP:
            return None, "CALENDAR_GAP"
    if not out:
        return None, "NO_COMPLETED_BARS"
    if today - out[-1].day > MAX_CALENDAR_GAP:
        return None, "STALE_SERIES"
    return tuple(out), None


def aligned(stock, bench, p: SignalParams = BASELINE_V1) -> bool:
    """The signal layer indexes stock and benchmark by position, so the last rs_days+1 dates must be identical."""
    n = p.rs_days + 1
    return len(stock) >= n and len(bench) >= n and [b.day for b in stock[-n:]] == [b.day for b in bench[-n:]]


def volume_history(rows, symbol: str, as_of: datetime, p: SignalParams = BASELINE_V1):
    """Stored/prior-session 1m rows -> opening-range volume per PRIOR KST session (oldest first, last `rel_volume_days` kept),
    or None when fewer complete sessions exist. A session counts only if every opening minute (09:00 .. 09:00+n-1) is present, finite,
    non-negative, was available at `as_of` and ended before `as_of`; a partial session would understate the average (fail closed)."""
    if as_of.utcoffset() is None:
        return None
    today = as_of.astimezone(KST).date()
    n, per_day = p.opening_range_minutes, {}
    for r in rows or ():
        ev, vol = r.get("event_at"), r.get("volume")
        if r.get("symbol") != symbol or not isinstance(ev, datetime) or ev.utcoffset() is None:
            continue
        avail = r.get("available_at")
        if isinstance(avail, datetime) and avail > as_of:
            continue
        k = ev.astimezone(KST)
        if k.date() >= today or k.second or k.microsecond or not isinstance(vol, Decimal) or not vol.is_finite() or vol < 0:
            continue
        minute = (k.hour * 60 + k.minute) - 9 * 60
        if 0 <= minute < n:
            per_day.setdefault(k.date(), {})[minute] = vol
    sessions = [sum(m.values(), Decimal(0)) for _, m in sorted(per_day.items()) if len(m) == n]
    return sessions[-p.rel_volume_days:] if len(sessions) >= p.rel_volume_days else None


def build_context(stock_bars, index_bars, market_of, history, p: SignalParams = BASELINE_V1):
    """(DailyContext, notes {dataset: reason}). Per-symbol failures drop only that symbol; sector is never supplied."""
    notes, stocks, bench, mapping = {}, {}, {}, {}
    for key, (bars, why) in index_bars.items():
        if bars is None:
            notes[f"index:{key}"] = why
        else:
            bench[key] = bars
    for symbol, (bars, why) in stock_bars.items():
        market = market_of.get(symbol)
        if bars is None:
            notes[f"daily:{symbol}"] = why
        elif market not in bench:
            notes[f"daily:{symbol}"] = "NO_BENCHMARK_FOR_MARKET"
        elif not aligned(bars, bench[market], p):
            notes[f"daily:{symbol}"] = "DATES_NOT_ALIGNED_WITH_BENCHMARK"
        else:
            stocks[symbol], mapping[symbol] = bars, market
    vh = {s: h for s, h in (history or {}).items() if h is not None}
    for s in (history or {}):
        if s not in vh:
            notes[f"volume_history:{s}"] = "FEWER_COMPLETE_SESSIONS_THAN_REQUIRED"
    notes["sector"] = "NO_SECTOR_SERIES_CONTRACT"
    return DailyContext(benchmarks=bench, stocks=stocks, market_of=mapping, volume_history=vh), notes
