"""FOLIO-SCOUT-01: opt-in, injectable market-data source for PAPER-MVP (default: disabled -> NO_DATA_SOURCE hold).

Nothing here makes an external request, reads credentials or touches the DB. A real source is only used when BOTH hold:
  1. the operator sets FOLIO_MVP_SCOUT_SOURCE=ENABLED, and
  2. code registered a provider with `register_provider(factory)` (a zero-argument callable returning an `MvpDataSource`).
No provider ships with FOLIO yet: the real Toss adapter (`day01_scout_source`) only covers rankings, while the pipeline also needs
instrument facts, 1-minute candles, order books and a declared clock uncertainty (see docs/technical/DAY01_SCOUT_LIVE_SOURCE.md §6).
Every failure of a registered source (error, stale/future/naive `as_of`, bad shape) degrades to "no new entries"; held lots and
the emergency stop are untouched because this only feeds new-entry candidates and prices through the existing paths.
"""
from __future__ import annotations

import logging
import os
import threading
from collections import deque
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Callable

from .paper_mvp import STALE_AFTER, MvpDataSource, PipelineInput

ENABLE_ENV, ENABLED = "FOLIO_MVP_SCOUT_SOURCE", "ENABLED"
_provider: Callable[[], MvpDataSource] | None = None
_log = logging.getLogger("auto_trader.paper_mvp_source")
_lock = threading.RLock()
_resolved: "GuardedSource | None" = None       # one guarded source (and one set of budgets) per registration, not per API request
MAX_CLOCK_UNCERTAINTY = timedelta(seconds=5)   # beyond this the receipt/event ordering cannot be trusted
# Per rolling minute, counted per call into the wrapped source. Entry discovery (rankings, facts, candles, order books) is
# expensive, so it has a small budget; price/bar reads for HELD lots have their own, so entry discovery can never starve exits.
DEFAULT_ENTRY_CALLS_PER_MIN, DEFAULT_PRICE_CALLS_PER_MIN = 4, 240


def _close_resolved(old) -> None:
    """FOLIO-SCOUT-07: a replaced/cleared provider (a GuardedSource or a raw provider) may own worker threads and caches; stop them
    (best effort, never raises)."""
    close = getattr(getattr(old, "_inner", old), "close", None)
    if callable(close):
        try:
            close()
        except Exception as exc:
            _log.warning("scout provider close failed (%s)", type(exc).__name__)


def register_provider(factory: Callable[[], MvpDataSource]) -> None:
    global _provider, _resolved
    with _lock:
        old, _provider, _resolved = _resolved, factory, None
    _close_resolved(old)


def clear_provider() -> None:
    global _provider, _resolved
    with _lock:
        old, _provider, _resolved = _resolved, None, None
    _close_resolved(old)


def enabled() -> bool:
    return os.environ.get(ENABLE_ENV) == ENABLED


class CallBudget:
    """Rolling-window call cap driven by the caller's own `now` (injectable, no wall clock). Over budget = refuse (fail closed)."""

    def __init__(self, max_calls: int, window: timedelta = timedelta(minutes=1)):
        self.max_calls, self.window, self._at = max_calls, window, deque()

    def allow(self, now: datetime) -> bool:
        if self._at and now < self._at[-1]:        # time went backwards: cannot count a window, refuse
            return False
        while self._at and now - self._at[0] >= self.window:
            self._at.popleft()
        if len(self._at) >= self.max_calls:
            return False
        self._at.append(now)
        return True


def _good_decimal(value) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


class GuardedSource:
    """Fail-closed wrapper: any problem with the wrapped source becomes "no data" instead of an exception or stale input."""
    data_source_label = "SCOUT"          # status label; not SYNTHETIC, and real_data_verified stays False

    def __init__(self, inner: MvpDataSource, *, entry_calls_per_min: int = DEFAULT_ENTRY_CALLS_PER_MIN,
                 price_calls_per_min: int = DEFAULT_PRICE_CALLS_PER_MIN):
        self._inner = inner
        try:
            self._cache_only = getattr(inner, "cache_only", False) is True
        except Exception:
            self._cache_only = False
        self._entry, self._price = CallBudget(entry_calls_per_min), CallBudget(price_calls_per_min)
        self.refused = 0                 # calls refused by a budget (visible to tests / future status)

    def _allowed(self, budget: CallBudget, now) -> bool:
        # A provider with `cache_only = True` answers reads from memory and throttles its own network refreshes; counting its
        # reads against a per-minute budget would only starve held-lot price reads (exits), so it skips the budget, not the time check.
        ok = isinstance(now, datetime) and now.utcoffset() is not None and (
            self._cache_only or budget.allow(now))
        if not ok:
            self.refused += 1
        return ok

    def pipeline_input(self, now: datetime):
        if not self._allowed(self._entry, now):
            return None
        try:
            data = self._inner.pipeline_input(now)
            if data is None:
                return None
            if not isinstance(data, PipelineInput) or data.as_of.utcoffset() is None:
                raise ValueError("bad pipeline input")
            if data.as_of > now or now - data.as_of > STALE_AFTER:
                return None              # PaperMvp would hold as DATA_STALE; refuse here too (defence in depth)
            cu = data.clock_uncertainty
            if cu is not None and (not isinstance(cu, timedelta) or cu < timedelta(0) or cu > MAX_CLOCK_UNCERTAINTY):
                return None              # undeclared stays None (Scout holds with its own reason); absurd values fail closed
            return data
        except Exception as exc:
            _log.warning("scout source failed (%s); no new entries", type(exc).__name__)
            return None

    def bars(self, symbol, now, count):
        if not self._allowed(self._price, now):
            return []
        try:
            good = []
            for b in self._inner.bars(symbol, now, count):
                ts = b.timestamp
                if (isinstance(ts, datetime) and ts.utcoffset() is not None and ts <= now
                        and _good_decimal(b.close_price) and b.close_price > 0 and _good_decimal(b.volume) and b.volume >= 0):
                    good.append(b)
            return good
        except Exception:
            return []

    def price(self, symbol, now):
        if not self._allowed(self._price, now):
            return None
        try:
            value = self._inner.price(symbol, now)
            return value if _good_decimal(value) and value > 0 else None
        except Exception:
            return None

    def daily_context(self, now, data=None):
        """Optional signal-layer contract. Only a `DailyContext` from a wrapped source that implements the hook passes; a source
        without it, a bad `now` or any failure = None (signals stay UNAVAILABLE). Counted against the entry budget unless cache-only.
        `data` (the pipeline input of the decision being made) is handed on only to a hook that declares a `data` parameter."""
        hook = getattr(self._inner, "daily_context", None)
        if not callable(hook) or not self._allowed(self._entry, now):
            return None
        try:
            import inspect
            from .paper_mvp_signals import DailyContext
            ctx = hook(now, data) if data is not None and "data" in inspect.signature(hook).parameters else hook(now)
            return ctx if isinstance(ctx, DailyContext) else None
        except Exception:
            return None

    @property
    def supports_exit_daily(self) -> bool:
        """True only when the wrapped source really implements the optional `exit_daily` hook AND says it can supply it (a provider
        without a daily fetcher declares `supports_exit_daily = False`); swing exits' trend rule needs it."""
        try:
            declared = getattr(self._inner, "supports_exit_daily", False)      # no declaration = not supported
            return callable(getattr(self._inner, "exit_daily", None)) and declared is True
        except Exception:
            return False

    def price_fresh(self, symbol, now, price=None):
        """None = the wrapped source has no freshness judgement of its own; otherwise whether ITS stored price (which must equal `price`
        when given) is fresh (a price may exist for valuation yet be judged stale by the provider-timestamp rule). Any failure = False."""
        try:
            hook = getattr(self._inner, "price_fresh", None)
            if not callable(hook):
                return None
            return bool(hook(symbol, now, price))
        except Exception:
            return False

    def exit_daily(self, symbol, now):
        """Optional: completed daily bars (tuple of DailyBar) of a HELD symbol for a swing lot's trend rule, from a cache-only hook.
        Anything but a tuple of DailyBar, a bad `now` or any failure = None (that rule is skipped; forced protections stay)."""
        hook = getattr(self._inner, "exit_daily", None)
        if not callable(hook) or not isinstance(now, datetime) or now.utcoffset() is None:
            return None
        try:
            from decimal import Decimal
            from datetime import date as date_type
            from .paper_mvp_signals import DailyBar
            bars = hook(symbol, now)
            good = (isinstance(bars, tuple) and bars and all(
                isinstance(b, DailyBar) and isinstance(b.day, date_type) and not isinstance(b.day, datetime)
                and isinstance(b.close, Decimal) and b.close.is_finite() and b.close > 0 for b in bars))
            return tuple(bars) if good else None
        except Exception:
            return None

    def coverage_report(self):
        """What the wrapped source says about its own scope (None when it has none or fails)."""
        try:
            report = getattr(self._inner, "coverage_report", None)
            return report() if callable(report) else None
        except Exception:
            return None

    def name(self, symbol):
        try:
            return str(self._inner.name(symbol))
        except Exception:
            return symbol


def resolve_source() -> GuardedSource | None:
    """None (-> NO_DATA_SOURCE hold) unless explicitly enabled AND a provider is registered AND it builds."""
    global _resolved
    if not enabled() or _provider is None:
        return None
    if _resolved is not None:            # the API asks on every request; build the provider (and its budgets) once
        return _resolved
    with _lock:                          # concurrent first requests must not build two providers (two workers, two budgets)
        if _resolved is not None:
            return _resolved
        factory = _provider
        try:
            inner = factory()            # a registered factory must be cheap and do no I/O: the emergency-stop request resolves it too
        except Exception as exc:
            _log.warning("scout source provider failed (%s); disabled", type(exc).__name__)
            return None
        if _provider is not factory:     # cleared or replaced while it was building: do not publish the obsolete one
            _close_resolved(inner)
            return None
        _resolved = None if inner is None else GuardedSource(inner)
        return _resolved
