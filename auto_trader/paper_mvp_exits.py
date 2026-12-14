"""FOLIO-BASELINE-05: per-strategy (scalp / swing) lot tags and exit rules for the PAPER-MVP. Pure functions: no I/O, no DB,
no network, no clock (callers pass `now`), no orders. Orders still go through the existing engine `_sell` and `PaperBroker`.

A lot is "strategy-tagged" only when the automatic entry came out of a strategy pool whose OWN signal was LONG; the tag lives in the
lot's existing `context` dict (already persisted with the account state, so it survives a restart; no schema or DB change). A lot
without a tag (legacy automatic, manual, adopted) is never given one and keeps exactly the exit rules it had.

The existing forced protections (stop / take / max holding days stored per lot) always run FIRST and are never removed; tagged lots
only get ADDITIONAL rules below, and any rule whose data is missing is skipped (never guessed) so the forced protections stay in charge.

Evidence and honesty (nothing here is validated on Korean data; every number is an EXPERIMENT parameter, `EXIT_V1`):
* Intraday ORB exits: Zarattini, Barbon, Aziz (2024) trade the opening-range breakout with a volatility (ATR) based stop and flatten at
  the close. Taken from memory of the paper (original NOT re-read; US data, daily ATR). Here: same-day flat, ORB-failure invalidation,
  a 1-minute ATR stop and trail (a different scale than the paper's daily ATR, so numbers are not comparable).
* Volatility-scaled stops / chandelier-style trailing: general practice (Wilder ATR); only the idea is used.
* Swing: completed-daily-bar trend invalidation (close under its N-day mean by a band), a close-to-close absolute-change average as an
  ATR PROXY (daily highs/lows are not in the existing daily contract), a trailing stop from the high-water mark, a short max holding time.
* No existing ATR/trailing helper exists in this repository; these are the smallest pure helpers, local to the MVP.
* Trailing high-water marks: FOLIO-BASELINE-06 stores the mark in the lot's existing `context` (`peak_price`, raised atomically by
  `PaperBroker.raise_lot_peak`), so a restart resumes the trail from the stored mark instead of the then-current price. The write is
  rate-limited, so after a hard crash the stored mark may lag the true one by a few seconds of rises (a slightly looser trail, never a
  tighter one); the fixed volatility stop and the forced protections are persisted with the lot as before.
* Same-day flat (BASELINE-06): the fixed flat time (15:10) and last-entry time (14:50) are upper bounds. When a trusted calendar says
  today's session ends EARLIER, the flat time moves to `close - scalp_close_margin` and the last entry to `flat - scalp_entry_lead`.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from .paper_mvp_signals import KST, DailyBar

SCALP, SWING = "SCALP", "SWING"
KINDS = (SCALP, SWING)
SWING_ENV = "FOLIO_MVP_SWING_EXECUTION"      # must equal "ENABLED"; anything else = swing entries stay blocked
TAG_KEYS = ("strategy_kind", "orb_high", "atr", "catr", "tag_as_of", "exit_params", "max_holding_days")


@dataclass(frozen=True)
class ExitParams:
    # scalp (same-day; intraday volatility from completed 1m bars)
    scalp_flat_time: time = time(15, 10)        # EXPERIMENT: flat before the engine's default 15:20 end
    scalp_last_entry: time = time(14, 50)       # EXPERIMENT: no NEW scalp entry after this (it needs time to be flattened the same day)
    scalp_stop_atr: Decimal = Decimal(3)        # EXPERIMENT: exit at entry - 3 x ATR(1m)
    scalp_trail_atr: Decimal = Decimal(2)       # EXPERIMENT: after a gain, exit at high-water - 2 x ATR(1m)
    scalp_invalid_atr: Decimal = Decimal(1)     # EXPERIMENT: completed-bar close below ORB high - 1 x ATR = breakout failed
    scalp_atr_min_bars: int = 5                 # fewer true ranges = no ATR (those rules are skipped)
    scalp_atr_bars: int = 14
    scalp_max_days: int = 1                     # backstop through the existing per-lot max holding days
    scalp_close_margin: timedelta = timedelta(minutes=10)   # flat this long before the real close (= the 15:20 default end minus 15:10)
    scalp_entry_lead: timedelta = timedelta(minutes=20)     # no NEW scalp this close to the flat time (= 15:10 minus 14:50)
    # swing (completed daily bars)
    swing_stop_atr: Decimal = Decimal(2)        # EXPERIMENT: exit at entry - 2 x close-based ATR proxy
    swing_trail_atr: Decimal = Decimal(3)       # EXPERIMENT: after a gain, exit at high-water - 3 x proxy
    swing_trend_days: int = 50                  # same window the entry signal uses
    swing_exit_band: Decimal = Decimal("0.02")  # EXPERIMENT: close below the mean by more than 2 % = trend invalidated
    swing_atr_days: int = 14
    swing_max_days: int = 10                    # EXPERIMENT: "several days"; the existing default is 20


EXIT_V1 = ExitParams()


def swing_enabled(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return env.get(SWING_ENV) == "ENABLED"


def _good(v) -> bool:
    return isinstance(v, Decimal) and v.is_finite() and v > 0


def atr_1m(bars, p: ExitParams = EXIT_V1):
    """Mean true range of the last `scalp_atr_bars` completed 1m bars (high/low/close), or None below `scalp_atr_min_bars` true ranges
    or on any invalid bar. `bars` are chronological objects/rows with high/low/close."""
    series = []
    for b in bars or ():
        get = b.get if isinstance(b, dict) else (lambda k, b=b: getattr(b, k, None))
        hi, lo, cl = get("high_price"), get("low_price"), get("close_price")
        if not (_good(hi) and _good(lo) and _good(cl)) or lo > hi:
            return None
        series.append((hi, lo, cl))
    if len(series) < p.scalp_atr_min_bars + 1:
        return None
    ranges = [max(hi - lo, abs(hi - series[i][2]), abs(lo - series[i][2])) for i, (hi, lo, _) in enumerate(series[1:])]
    ranges = ranges[-p.scalp_atr_bars:]
    return sum(ranges, Decimal(0)) / len(ranges)


def catr(closes, p: ExitParams = EXIT_V1):
    """Close-based ATR PROXY: mean |close-to-close change| of the last `swing_atr_days` changes; None when too short/invalid.
    (Not Wilder's ATR: the existing daily contract has no highs/lows.)"""
    closes = list(closes or ())
    if len(closes) < p.swing_atr_days + 1 or not all(_good(c) for c in closes[-(p.swing_atr_days + 1):]):
        return None
    tail = closes[-(p.swing_atr_days + 1):]
    return sum((abs(tail[i] - tail[i - 1]) for i in range(1, len(tail))), Decimal(0)) / p.swing_atr_days


# ------------------------------------------------------------------------------------------------------------------ tags
def scalp_tag(facts, as_of: datetime, p: ExitParams = EXIT_V1) -> dict | None:
    """Tag of a lot entered from the SCALP pool. None (= no entry) unless the signal supplied the breakout level it must be invalidated by."""
    high = (facts or {}).get("orb_high")
    if not _good(high):
        return None
    atr = (facts or {}).get("atr_1m")
    return dict(strategy_kind=SCALP, orb_high=str(high), atr=str(atr) if _good(atr) else None, tag_as_of=as_of.isoformat(),
                exit_params="EXIT_V1", max_holding_days=p.scalp_max_days)


def swing_tag(facts, as_of: datetime, p: ExitParams = EXIT_V1) -> dict | None:
    """Tag of a lot entered from the SWING pool. Needs the volatility proxy (its signal history already guarantees it); otherwise no entry."""
    proxy = (facts or {}).get("catr")
    if not _good(proxy):
        return None
    return dict(strategy_kind=SWING, catr=str(proxy), tag_as_of=as_of.isoformat(), exit_params="EXIT_V1", max_holding_days=p.swing_max_days)


def scalp_deadlines(day: datetime, session_close: datetime | None, p: ExitParams = EXIT_V1) -> tuple:
    """(last_entry, flat) as aware KST datetimes of `day`'s KST date. Without a trusted close: the fixed experiment times. With one: the
    fixed times are only UPPER bounds, so an early close pulls both earlier. A close that is not on the same KST date, or so early that
    no entry window is left, simply leaves last_entry <= flat <= close (callers treat `now >= last_entry` as closed)."""
    local = day.astimezone(KST)
    last = local.replace(hour=p.scalp_last_entry.hour, minute=p.scalp_last_entry.minute, second=0, microsecond=0)
    flat = local.replace(hour=p.scalp_flat_time.hour, minute=p.scalp_flat_time.minute, second=0, microsecond=0)
    if isinstance(session_close, datetime) and session_close.utcoffset() is not None and session_close.astimezone(KST).date() == local.date():
        flat = min(flat, session_close.astimezone(KST) - p.scalp_close_margin)
        last = min(last, flat - p.scalp_entry_lead)
    return last, flat


def kind_of(context) -> str | None:
    kind = (context or {}).get("strategy_kind")
    return kind if kind in KINDS else None


# ------------------------------------------------------------------------------------------------------------------ exits
def _dec(value):
    try:
        number = Decimal(str(value))
    except Exception:
        return None
    return number if number.is_finite() and number > 0 else None


def completed_daily_closes(bars, now: datetime):
    """Closes of DailyBar dated strictly before the KST date of `now` (today's bar is still forming), ascending. None on invalid data."""
    today = now.astimezone(KST).date()
    out = {}
    for b in bars or ():
        if (not isinstance(b, DailyBar) or not isinstance(b.day, date) or isinstance(b.day, datetime)
                or not _good(b.close) or b.day in out):
            return None
        if b.day < today:
            out[b.day] = b.close
    return [out[d] for d in sorted(out)]


def strategy_exit(lot: dict, price: Decimal, now: datetime, *, bars=None, daily_bars=None, peak: Decimal | None = None,
                  session_close: datetime | None = None, p: ExitParams = EXIT_V1) -> str | None:
    """Reason to sell a TAGGED lot, or None. Missing inputs skip only the rule that needs them. `bars` = recent completed 1m bars
    (chronological), `daily_bars` = optional DailyBar tuple, `peak` = highest fresh price seen (persisted with the lot),
    `session_close` = today's trusted session end (None = no calendar: the fixed flat time applies)."""
    context = lot.get("context") or {}
    kind = kind_of(context)
    if kind is None or not _good(price):
        return None
    entry = _dec(lot.get("average_price"))
    local = now.astimezone(KST)
    try:
        opened = datetime.fromisoformat(lot["opened_at"]).astimezone(KST)
    except (KeyError, TypeError, ValueError):
        opened = None
    trailing_up = entry is not None and peak is not None and peak > entry
    if kind == SCALP:
        if opened is not None and local.date() > opened.date():
            return "단타 당일 청산 기한 경과(전일 보유분) · SCALP_CARRIED_OVER"
        flat_at = scalp_deadlines(now, session_close, p)[1]
        if local >= flat_at:
            return f"단타 당일 청산 시각 {flat_at:%H:%M} 도달 · SCALP_EOD_FLAT"
        atr = _dec(context.get("atr"))
        if entry is not None and atr is not None:
            if price <= entry - p.scalp_stop_atr * atr:
                return f"단타 변동성 손절(ATR {p.scalp_stop_atr}배) · SCALP_VOL_STOP"
            if trailing_up and price <= peak - p.scalp_trail_atr * atr:
                return f"단타 추적 청산(고점 대비 ATR {p.scalp_trail_atr}배) · SCALP_TRAILING"
        high = _dec(context.get("orb_high"))
        last = getattr(bars[-1], "close_price", None) if bars else None
        if high is not None and _good(last) and last < high - (p.scalp_invalid_atr * atr if atr is not None else Decimal(0)):
            return "단타 돌파 무효화(시가범위 상단 아래 마감) · SCALP_ORB_FAILED"
        return None
    proxy = _dec(context.get("catr"))
    if entry is not None and proxy is not None:
        if price <= entry - p.swing_stop_atr * proxy:
            return f"스윙 변동성 손절(변동성 {p.swing_stop_atr}배) · SWING_VOL_STOP"
        if trailing_up and price <= peak - p.swing_trail_atr * proxy:
            return f"스윙 추적 청산(고점 대비 변동성 {p.swing_trail_atr}배) · SWING_TRAILING"
    closes = completed_daily_closes(daily_bars, now) if daily_bars else None
    if closes and len(closes) >= p.swing_trend_days:
        mean = sum(closes[-p.swing_trend_days:], Decimal(0)) / p.swing_trend_days
        if closes[-1] < mean * (1 - p.swing_exit_band):
            return "스윙 추세 무효화(완료 일봉 종가가 이동평균 아래) · SWING_TREND_INVALIDATED"
    return None
