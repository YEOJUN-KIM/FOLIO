"""DATA-09/10/11: automatic daily-candle collection + missing-day recovery cycle and its worker (default OFF).

One cycle = (1) fill missing calendar dates from the broker calendar (capped requests), (2) run the ledger's
daily collection over the last `lookback_days` using ONLY verified, closed, open sessions. Missing/old days are
recovered by the same path: their task stays PENDING/PARTIAL/FAILED and is retried on later cycles until the
attempt cap abandons it; a stored candle is never rewritten and no day is ever filled in.

Limits (all explicit): symbols<=30, calendar requests<=10, candle requests<=30, ONE total time budget for the
whole cycle (calendar included) and, with a CycleBudget, a hard cap on real HTTP attempts (transport retries
included); per-task lease and attempt cap; rate-limit and budget stop. Nothing is collected unless enabled=True
AND the env switch is on. DATA-11: the worker is wired into the app lifespan (runtime/lifecycle) but stays OFF
unless ML_DAILY_COLLECTION_ENABLED=1, explicit symbols are configured and this process owns the single-instance lock.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
from contextlib import suppress
from datetime import datetime, time, timedelta, timezone
from time import monotonic
from typing import Callable
from zoneinfo import ZoneInfo

from .collection_ledger import (DB_WAIT_CAP_SECONDS, MAX_REQUESTS, MAX_SYMBOLS, _aware, bound_transaction, collect_daily,
                                recover_stale)
from .market_calendar import MARKET, sync_calendar

KST = ZoneInfo("Asia/Seoul")
ENV_SWITCH = "ML_DAILY_COLLECTION_ENABLED"
RUN_AT = time(16, 10)            # after close; sessions are still decided by market_sessions, not by this clock
SETTLE_SECONDS = 1800            # a closed day is collected only 30 min after its close
MAX_LOOKBACK = 60
MAX_CALENDAR_REQUESTS = 60
MAX_TOTAL_SECONDS = 900.0
BUSY_RETRY_SECONDS = 600
BUSY_RETRIES = 3
STOP_WAIT_SECONDS = 30.0
logger = logging.getLogger(__name__)


def env_enabled(environ=os.environ) -> bool:
    return str(environ.get(ENV_SWITCH, "")).strip().lower() in {"1", "true", "yes", "on"}


def run_daily_cycle(connect: Callable, fetch_day: Callable, fetch_candles: Callable, symbols, *,
                    enabled: bool = False, lookback_days: int = 10,
                    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                    max_calendar_requests: int = 10, max_requests: int = 30,
                    total_seconds: float = 240.0, time_budget_seconds: float | None = None,
                    max_attempts: int = 5, lease_seconds: int = 300,
                    settle_seconds: int = SETTLE_SECONDS, market: str = MARKET,
                    budget=None, should_stop: Callable[[], bool] | None = None,
                    monotonic_clock: Callable[[], float] = monotonic) -> dict:
    """`total_seconds` bounds calendar + candles TOGETHER (`time_budget_seconds` is the old name of the same
    limit). `budget` (toss_daily.CycleBudget) additionally caps real HTTP attempts and ends the cycle when spent."""
    if not (enabled and env_enabled()):
        return {"status": "SKIPPED_DISABLED", "reason": f"일봉 자동 수집은 기본 OFF입니다(enabled=True와 {ENV_SWITCH}=1 필요)."}
    if time_budget_seconds is not None:
        total_seconds = time_budget_seconds
    if not 1 <= lookback_days <= MAX_LOOKBACK:
        raise ValueError(f"lookback_days는 1~{MAX_LOOKBACK}이어야 합니다.")
    names = list(symbols)
    if not names or len(names) > MAX_SYMBOLS:
        raise ValueError(f"종목은 1~{MAX_SYMBOLS}개여야 합니다.")
    if not 1 <= max_calendar_requests <= MAX_CALENDAR_REQUESTS or not 1 <= max_requests <= MAX_REQUESTS:
        raise ValueError("요청 상한이 허용 범위를 벗어났습니다.")
    if not 0 < total_seconds <= MAX_TOTAL_SECONDS:
        raise ValueError(f"전체 시간 한도는 0초 초과 {int(MAX_TOTAL_SECONDS)}초 이하여야 합니다.")
    began = monotonic_clock()

    def stop() -> bool:
        return (monotonic_clock() - began >= total_seconds or (budget is not None and budget.exhausted())
                or (should_stop is not None and should_stop()))

    today = clock().astimezone(KST).date()
    start = today - timedelta(days=lookback_days)
    budget_info = budget.summary if budget is not None else (lambda: None)

    def db_wait() -> float:       # same 5..30 s cap rule as collect_daily: what is left of the cycle budget
        return max(5.0, min(DB_WAIT_CAP_SECONDS, total_seconds - (monotonic_clock() - began)))

    if should_stop is not None and should_stop():     # lost ownership / shutdown: not even the recovery UPDATE may run
        return {"status": "STOPPED_BUDGET", "calendar": None, "candles": None, "budget": budget_info(),
                "recovered": None}
    with connect() as conn:       # heal dead work BEFORE any calendar request, so a calendar stop cannot postpone it
        bound_transaction(conn, db_wait())
        recovered = recover_stale(conn, now=_aware("clock", clock()))
    calendar = sync_calendar(connect, fetch_day, start, today, clock=clock, max_requests=max_calendar_requests,
                             market=market, should_stop=stop, db_wait=db_wait)
    budget_info = budget.summary if budget is not None else (lambda: None)
    if calendar["rate_limited"]:          # do not continue to candle requests after a 429
        return {"status": "STOPPED_RATE_LIMIT", "calendar": calendar, "candles": None, "budget": budget_info(),
                "recovered": recovered}
    if calendar["stopped"] or stop():     # time/request budget or shutdown: fail closed, no candle request
        return {"status": "STOPPED_BUDGET", "calendar": calendar, "candles": None, "budget": budget_info(),
                "recovered": recovered}
    collected = collect_daily(connect, fetch_candles, names, market=market, start=start, end=today,
                              enabled=True, clock=clock, max_requests=max_requests,
                              time_budget_seconds=max(0.001, total_seconds - (monotonic_clock() - began)),
                              max_attempts=max_attempts, lease_seconds=lease_seconds, require_verified=True,
                              settle_seconds=settle_seconds, should_stop=stop, should_abort=should_stop)
    return {"status": collected["status"], "calendar": calendar, "candles": collected, "budget": budget_info(), "recovered": recovered}


def next_run_at(now: datetime) -> datetime:
    local = now.astimezone(KST)
    candidate = datetime.combine(local.date(), RUN_AT, KST)
    return candidate if candidate > local else candidate + timedelta(days=1)


class DailyCollectionWorker:
    """start/stop/status like the other ML workers. Disabled unless enabled=True and the env switch is on.

    * `fetchers(budget)` (optional) builds (fetch_day, fetch_candles) for ONE cycle from the current `client`, so a
      reconnect is picked up and every cycle gets a fresh CycleBudget; without it the fixed fetchers are used.
    * `guard()` -> False means this process no longer owns the single-instance lock: the cycle is skipped / stopped.
    * `busy()` -> True while another collector (the 1-minute worker) is mid-run: the cycle yields and retries later.
    * One cycle at a time; every exception stays inside the cycle; stop() ends the loop and waits (bounded)
      for a running cycle, which checks the stop flag between requests."""

    def __init__(self, connect, fetch_day, fetch_candles, symbols, *, enabled: bool = False, client=None,
                 fetchers: Callable | None = None, guard: Callable[[], bool] | None = None,
                 busy: Callable[[], bool] | None = None, max_http_requests: int | None = None, **limits):
        self.connect, self.fetch_day, self.fetch_candles = connect, fetch_day, fetch_candles
        self.symbols = tuple(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))
        self.enabled = bool(enabled) and env_enabled()
        self.client, self.fetchers, self.guard, self.busy = client, fetchers, guard, busy
        self.max_http_requests = max_http_requests
        self.limits = limits
        self._task: asyncio.Task | None = None
        self._cycle: asyncio.Future | None = None
        self._stop = threading.Event()
        self._status = {"enabled": self.enabled, "running": False, "phase": "idle" if self.enabled else "disabled",
                        "symbols": list(self.symbols), "next_run_at": None, "last_status": None,
                        "last_error": None, "last_budget": None}

    def status(self) -> dict:
        return dict(self._status)

    async def start(self) -> None:
        if not self.enabled or not self.symbols or len(self.symbols) > MAX_SYMBOLS:
            self._status.update(phase="disabled", message="설정이 꺼져 있거나 종목 구성이 올바르지 않습니다.")
            return
        if self._cycle is not None and not self._cycle.done():      # a stopping cycle still owns the flag
            self._status.update(message="이전 수집 주기가 아직 종료되지 않아 시작하지 않습니다.")
            return
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run(), name="ml-daily-collection")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._task
        self._task = None
        cycle = self._cycle
        if cycle is not None and not cycle.done():       # the cycle thread sees the flag between requests
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.shield(cycle), STOP_WAIT_SECONDS)
        alive = cycle is not None and not cycle.done()
        self._status.update(running=alive, phase="stopping" if alive else "stopped", next_run_at=None)
        if alive:            # the caller (lifespan) fences the process instead of releasing ownership under a live thread
            raise RuntimeError(f"daily collection cycle still running {STOP_WAIT_SECONDS:g}s after stop")

    def _should_stop(self) -> bool:
        return self._stop.is_set() or (self.guard is not None and not self.guard())

    def _blocking_cycle(self) -> dict:
        budget = None
        fetch_day, fetch_candles = self.fetch_day, self.fetch_candles
        if self.fetchers is not None:
            from .toss_daily import CycleBudget
            budget = CycleBudget(float(self.limits.get("total_seconds", 240.0)), self.max_http_requests or 60,
                                 abort=self._should_stop)
            fetch_day, fetch_candles = self.fetchers(budget)
        return run_daily_cycle(self.connect, fetch_day, fetch_candles, self.symbols, enabled=self.enabled,
                               budget=budget, should_stop=self._should_stop, **self.limits)

    async def run_once(self) -> dict:
        if self._cycle is not None and not self._cycle.done():
            return {"status": "SKIPPED_ALREADY_RUNNING"}
        if self._should_stop():
            result = {"status": "SKIPPED_NOT_OWNER" if not self._stop.is_set() else "SKIPPED_STOPPING"}
            self._status.update(last_status=result["status"])
            return result
        if self.busy is not None and self.busy():
            self._status.update(last_status="SKIPPED_BUSY")
            return {"status": "SKIPPED_BUSY"}
        self._status.update(running=True, phase="collecting")
        self._cycle = asyncio.ensure_future(asyncio.to_thread(self._blocking_cycle))
        try:
            result = await asyncio.shield(self._cycle)
            self._status.update(last_status=result["status"], last_error=None, last_budget=result.get("budget"))
            return result
        except asyncio.CancelledError:
            raise
        except Exception as exc:                      # a failed cycle never kills the loop; it retries next day
            logger.warning("daily collection failed: %s", exc)
            self._status.update(last_status="FAILED", last_error=str(exc)[:300])
            return {"status": "FAILED", "error": str(exc)}
        finally:
            self._status.update(running=False, phase="waiting")

    async def _run(self) -> None:
        while True:
            at = next_run_at(datetime.now(timezone.utc))
            self._status.update(phase="waiting", next_run_at=at)
            await asyncio.sleep(max(0.0, (at - datetime.now(timezone.utc)).total_seconds()))
            for _ in range(BUSY_RETRIES + 1):
                try:
                    result = await self.run_once()
                except asyncio.CancelledError:
                    raise
                except Exception:                     # never let one day's failure end the loop
                    logger.exception("daily collection loop error")
                    break
                if result["status"] != "SKIPPED_BUSY":
                    break
                await asyncio.sleep(BUSY_RETRY_SECONDS)
