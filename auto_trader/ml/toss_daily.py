"""DATA-08: Toss adapters for daily candles and the market calendar (network only via the injected client).

Daily candle contract (from local fixtures/docs; the live semantics are NOT verified by a real call):
* Toss returns {"timestamp", open/high/low/closePrice, volume} per candle. For interval 1d the stored trade
  date is the KST date of `timestamp`; only timestamps at 00:00 or 09:00 KST are accepted (both appear in the
  repo fixtures). Any other time-of-day is ambiguous -> DailyCandleError (fail closed).
* The response carries no adjustment flag and no turnover/amount: price_adjustment stays UNKNOWN and turnover
  is never derived (the ledger run records both).
* The ORIGINAL `timestamp` of each candle must be ISO-8601 text with an explicit offset (epoch numbers, date-only
  or offset-less text are refused: the shared parser would otherwise convert them silently; see verify_raw_timestamps).
* volume 0 is refused: the shared Toss parser turns a missing field into 0, so a real 0 cannot be told apart
  (the day stays missing and retriable instead of storing an invented 0).
* One fetch is one HTTP page (<= 200 candles). A wider window is truncated, not paged, so the request budget
  of the caller is exact; older missing days stay open tasks.
* The Toss transport itself may retry a GET (429 / chart timeouts / 5xx, plus one token refresh), so "one fetch"
  is not "one HTTP attempt". When a `CycleBudget` is given, every fetch runs under a RequestBudget that caps the
  REAL HTTP attempts and the wall-clock time of the whole cycle (calendar + candles together). Exhausting it
  raises CycleBudgetExhausted, which stops the cycle (fail closed) instead of being retried.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time
from time import monotonic
from decimal import Decimal
from zoneinfo import ZoneInfo

from ..brokers.toss.request_budget import RequestBudget, RequestBudgetExceeded, current_payload_tap
from ..brokers.toss.types import TossApiError
from ..models import LiveStockCandle

KST = ZoneInfo("Asia/Seoul")
ALLOWED_TIMES = (time(0, 0), time(9, 0))
MAX_PAGE = 200
_ISO_WITH_OFFSET = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})")


class DailyCandleError(ValueError):
    """Daily candle response is ambiguous or inconsistent."""


class CycleBudgetExhausted(DailyCandleError):
    """The cycle's time / real-HTTP-request budget is used up. `attempted` tells whether the call that hit the
    limit had already sent a request (False -> nothing was tried, so no task attempt may be consumed)."""
    stop_cycle = True

    def __init__(self, reason: str, attempted: bool):
        super().__init__(f"수집 주기 예산 소진: {reason}")
        self.reason, self.attempted = reason, attempted


class CycleBudget:
    """One shared RequestBudget for a whole daily cycle (calendar + candles): total seconds and real HTTP attempts."""

    def __init__(self, seconds: float, max_http_requests: int, abort=None):
        self.budget = RequestBudget(seconds, 1, max_requests=max_http_requests, abort=abort)

    def remaining_seconds(self) -> float:
        return max(0.0, self.budget.deadline - monotonic())

    def _elapsed(self) -> float:
        return monotonic() - self.budget.started

    def exhausted(self) -> bool:
        return self._elapsed() >= self.budget.seconds or (
            self.budget.max_requests is not None and self.budget.requests >= self.budget.max_requests)

    def call(self, func, *args, **kwargs):
        before = self.budget.requests
        try:
            with self.budget.activate():
                return func(*args, **kwargs)
        except RequestBudgetExceeded as exc:
            raise CycleBudgetExhausted(str(exc) or "budget", self.budget.requests > before) from exc
        except TossApiError as exc:
            if exc.status_code == 429 and self.budget.requests == before:     # local cool-down: nothing was sent
                raise CycleBudgetExhausted("local_rate_limit_cooldown", False) from exc
            raise

    def summary(self) -> dict:
        return {"http_requests": self.budget.requests, "max_http_requests": self.budget.max_requests,
                "seconds": round(self._elapsed(), 3), "max_seconds": self.budget.seconds,
                "wait_seconds": round(self.budget.wait_seconds, 3)}


def normalize_daily(candles: list[LiveStockCandle]) -> list[LiveStockCandle]:
    seen: dict[date, LiveStockCandle] = {}
    for candle in candles:
        ts = candle.timestamp
        if not isinstance(ts, datetime) or ts.tzinfo is None or ts.utcoffset() is None:
            raise DailyCandleError("일봉 시각에 시간대 정보가 없습니다.")
        local = ts.astimezone(KST)
        if local.time() not in ALLOWED_TIMES:
            raise DailyCandleError(f"일봉 시각이 모호합니다: {local.isoformat()}")
        for name in ("open_price", "high_price", "low_price", "close_price", "volume"):
            value = getattr(candle, name)
            if not isinstance(value, Decimal) or not value.is_finite():
                raise DailyCandleError(f"{name} 값이 올바르지 않습니다.")
        if candle.volume <= 0:      # Toss parser maps a missing volume to 0: indistinguishable -> fail closed
            raise DailyCandleError("거래량이 0이거나 누락되어 확인할 수 없습니다.")
        day = local.date()
        if day in seen:
            raise DailyCandleError(f"같은 거래일의 일봉이 중복됩니다: {day}")
        seen[day] = candle
    return list(seen.values())


def verify_raw_timestamps(raw_rows: list, candles: list[LiveStockCandle], count: int | None = None) -> None:
    """The shared parser converts whatever `timestamp` the provider sent (an epoch number, a date-only text, ...) into a
    datetime and the original is gone. Daily storage must not rest on that conversion, so the ORIGINAL value of EVERY
    raw row must be an ISO-8601 text with an explicit UTC offset, and the returned candles must equal the parsed raw
    instants. Numbers (epoch seconds/milliseconds), booleans, offset-less or date-only text are refused, never guessed."""
    parsed = []
    for item in raw_rows:
        raw = item.get("timestamp") if isinstance(item, dict) else None
        if not isinstance(raw, str) or not _ISO_WITH_OFFSET.fullmatch(raw):
            raise DailyCandleError(f"일봉 원본 시각이 오프셋이 있는 ISO 문자열이 아니라 확인할 수 없습니다: {type(raw).__name__}")
        try:
            instant = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise DailyCandleError("일봉 원본 시각을 해석할 수 없습니다.") from exc
        if instant.tzinfo is None:
            raise DailyCandleError("일봉 원본 시각에 오프셋이 없습니다.")
        parsed.append(instant)
    wanted = len(parsed) if count is None else min(len(parsed), count)
    expected = list(reversed(parsed))[-wanted:] if wanted else []
    if len(expected) != len(candles):
        raise DailyCandleError("일봉 원본 응답과 변환된 일봉 개수가 달라 시각을 검증할 수 없습니다.")
    for instant, candle in zip(expected, candles):
        if instant != candle.timestamp:
            raise DailyCandleError("일봉 원본 시각과 변환된 시각이 일치하지 않습니다.")


class TossDailyFetcher:
    """Callable (symbol, window) -> candles. Exactly one Toss candle request per call."""

    def __init__(self, client, budget: CycleBudget | None = None):
        self.client, self.budget = client, budget

    def __call__(self, symbol: str, window: int) -> list[LiveStockCandle]:
        count = min(max(int(window), 1), MAX_PAGE)
        fetch = lambda: self.client._domestic_candles(symbol, "1d", count, cache_seconds=0)
        real = callable(getattr(self.client, "_authorized_json_request", None))   # a stub client has no raw response
        seen: list = []

        def tap(url, payload):
            result = payload.get("result") if isinstance(payload, dict) else None
            rows = result.get("candles") if isinstance(result, dict) else None
            if "/api/v1/candles" in url and isinstance(rows, list):
                seen.append(rows)

        token = current_payload_tap.set(tap)
        try:
            candles = self.budget.call(fetch) if self.budget else fetch()
        finally:
            current_payload_tap.reset(token)
        if real or seen:
            if len(seen) != 1:      # one page expected (count <= 200); anything else cannot be matched to the result
                raise DailyCandleError("일봉 원본 응답을 확인하지 못했습니다.")
            verify_raw_timestamps(seen[0], candles, count)
        return normalize_daily(candles)


class TossCalendarFetcher:
    """Callable date -> the broker's `today` calendar day for that date (one request)."""

    def __init__(self, client, budget: CycleBudget | None = None):
        self.client, self.budget = client, budget

    def __call__(self, day: date) -> dict:
        from urllib.parse import urlencode
        url = f"{self.client.base_url}/api/v1/market-calendar/KR?{urlencode({'date': day.isoformat()})}"
        payload = self.budget.call(self.client._authorized_json_request, url) if self.budget \
            else self.client._authorized_json_request(url)
        result = payload.get("result") if isinstance(payload, dict) else None
        today = result.get("today") if isinstance(result, dict) else None
        if not isinstance(today, dict):
            raise DailyCandleError("토스 장 운영 응답 형식이 예상과 다릅니다.")
        return today
