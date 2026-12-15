"""DATA-07: trading-day calendar input for market_sessions. Fail closed, never guessed.

* A date becomes a session row ONLY from an explicit calendar entry (broker calendar payload or a caller-supplied
  entry with its source). Weekdays/weekends/holidays are never inferred; a date without a row stays UNKNOWN.
* Toss calendar day shape (as already parsed by auto_trader.market_hours): {"date", "integrated": null | {
  "regularMarket": {"startTime","endTime"} | null, ...}}. integrated == null is the broker's closed-day signal.
  Anything else that does not match this shape raises CalendarError and nothing is written for that day.
* Session kind: REGULAR only for exactly 09:00-15:30 KST. A later open is LATE_OPEN, an earlier close is
  EARLY_CLOSE. Any other shape (earlier open, later close, both changed) is a special session we do not
  model -> CalendarError (UNKNOWN), never coerced.
* expected_1m_bars is not supplied by any source; it is recorded as minutes+1 (inclusive bar grid, the DATA-02
  convention of 391 for a regular day) and the row carries a note saying so. Daily collection does not use it.
* verified_at is set to OUR receipt time only for entries read from the broker payload; rows from a caller
  without verified_at stay unverified and are ignored by verified-only collection.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Callable, Iterable
from zoneinfo import ZoneInfo

from .collection_ledger import LedgerConflict, bound_transaction, upsert_market_session

KST = ZoneInfo("Asia/Seoul")
MARKET = "KR"
REGULAR_OPEN, REGULAR_CLOSE = time(9, 0), time(15, 30)
BARS_NOTE = "expected_1m_bars=minutes+1 (derived, not provider-supplied)"


class CalendarError(ValueError):
    """The calendar entry is missing, malformed or a session shape we do not model."""


@dataclass(frozen=True)
class CalendarEntry:
    trade_date: date
    is_open: bool
    session_kind: str
    open_at: datetime | None
    close_at: datetime | None
    source: str
    verified_at: datetime | None = None
    note: str | None = None

    @property
    def expected_1m_bars(self) -> int:
        if not self.is_open:
            return 0
        return int((self.close_at - self.open_at).total_seconds() // 60) + 1


def _time(value, name: str) -> datetime:
    if not isinstance(value, str):
        raise CalendarError(f"{name} 시각이 없습니다.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise CalendarError(f"{name} 시각 형식 오류") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CalendarError(f"{name}에 시간대가 없습니다.")
    return parsed


def parse_toss_day(day: dict, *, expect: date, received_at: datetime, source: str = "TOSS:market-calendar") -> CalendarEntry:
    """Parse one broker calendar day. `expect` must equal the payload date (a shifted/foreign day is refused)."""
    if received_at.tzinfo is None:
        raise CalendarError("received_at에 시간대가 필요합니다.")
    if not isinstance(day, dict) or "integrated" not in day:
        raise CalendarError("달력 응답 형식 오류")
    try:
        stated = date.fromisoformat(str(day.get("date")))
    except ValueError as exc:
        raise CalendarError("달력 날짜 형식 오류") from exc
    if stated != expect:
        raise CalendarError(f"달력 날짜 불일치: 요청 {expect}, 응답 {stated}")
    container = day["integrated"]
    if container is None:
        return CalendarEntry(expect, False, "HOLIDAY", None, None, source, received_at)
    if not isinstance(container, dict) or "regularMarket" not in container:
        raise CalendarError("정규장 정보가 없습니다.")
    regular = container["regularMarket"]
    if regular is None:
        if any(value is not None for key, value in container.items() if key != "regularMarket"):
            raise CalendarError("정규장은 없지만 다른 세션이 있어 휴장으로 확정할 수 없습니다(UNKNOWN).")
        return CalendarEntry(expect, False, "HOLIDAY", None, None, source, received_at)
    if not isinstance(regular, dict):
        raise CalendarError("정규장 형식 오류")
    start, end = _time(regular.get("startTime"), "startTime"), _time(regular.get("endTime"), "endTime")
    if end <= start or start.astimezone(KST).date() != expect or end.astimezone(KST).date() != expect:
        raise CalendarError("정규장 시각이 해당 거래일을 벗어나거나 순서가 잘못됐습니다.")
    open_t, close_t = start.astimezone(KST).time(), end.astimezone(KST).time()
    if open_t < REGULAR_OPEN or close_t > REGULAR_CLOSE:
        raise CalendarError("정규 시간 밖으로 확장된 특별장은 지원하지 않습니다(UNKNOWN).")
    if open_t == REGULAR_OPEN and close_t == REGULAR_CLOSE:
        kind = "REGULAR"
    elif close_t == REGULAR_CLOSE:
        kind = "LATE_OPEN"
    elif open_t == REGULAR_OPEN:
        kind = "EARLY_CLOSE"
    else:
        raise CalendarError("개장 지연과 조기 종료가 동시에 있는 특별장은 지원하지 않습니다(UNKNOWN).")
    return CalendarEntry(expect, True, kind, start, end, source, received_at, BARS_NOTE)


def write_entries(conn, entries: Iterable[CalendarEntry], *, market: str = MARKET) -> dict:
    """Idempotent upsert. A verified row that would change is reported as a conflict and kept as is."""
    out = {"INSERTED": 0, "UNCHANGED": 0, "UPDATED": 0, "conflicts": []}
    for entry in entries:
        try:
            out[upsert_market_session(
                conn, market=market, trade_date=entry.trade_date, is_open=entry.is_open,
                session_kind=entry.session_kind, open_at=entry.open_at, close_at=entry.close_at,
                expected_1m_bars=entry.expected_1m_bars if entry.is_open else 0, source=entry.source,
                verified_at=entry.verified_at, note=entry.note)] += 1
        except LedgerConflict:
            out["conflicts"].append(entry.trade_date.isoformat())
    return out


def missing_dates(conn, start: date, end: date, *, market: str = MARKET, verified_only: bool = True) -> list[date]:
    """Dates in start..end without a (verified) session row: these are UNKNOWN and need a calendar entry."""
    rows = conn.execute("SELECT trade_date,verified_at FROM market_sessions WHERE market=%s AND trade_date BETWEEN %s AND %s",
                        (market, start, end)).fetchall()
    have = {r["trade_date"] for r in rows if r["verified_at"] is not None or not verified_only}
    return [start + timedelta(days=i) for i in range((end - start).days + 1) if start + timedelta(days=i) not in have]


def sync_calendar(connect: Callable, fetch_day: Callable[[date], dict], start: date, end: date, *,
                  clock: Callable[[], datetime], max_requests: int = 10, market: str = MARKET,
                  should_stop: Callable[[], bool] | None = None,
                  db_wait: Callable[[], float] | float = 30.0) -> dict:
    """Fetch (via the injected fetcher, one request per missing date, capped) and store the missing dates only.
    A fetch/parse failure leaves that date UNKNOWN and is reported; it never aborts the others and never
    stops at a guess. Dates already verified are not re-requested. `should_stop` (shutdown / lost ownership /
    spent cycle budget) and an exception marked `stop_cycle` end the loop; the rest stay UNKNOWN."""
    if max_requests < 1:
        raise ValueError("max_requests는 1 이상이어야 합니다.")
    def wait() -> float:          # lock_timeout/statement_timeout for ONE calendar transaction (seconds)
        return float(db_wait() if callable(db_wait) else db_wait)

    with connect() as conn:
        bound_transaction(conn, wait())
        todo = missing_dates(conn, start, end, market=market)
    requested = 0
    entries: list[CalendarEntry] = []
    errors: dict[str, str] = {}
    rate_limited = False
    stopped = None
    for day in todo:
        if stopped:
            errors[day.isoformat()] = f"skipped:{stopped}"
            continue
        if should_stop is not None and should_stop():
            stopped = "stop_requested"
            errors[day.isoformat()] = f"skipped:{stopped}"
            continue
        if requested >= max_requests:
            errors[day.isoformat()] = "skipped:request_budget"
            continue
        requested += 1
        try:
            entries.append(parse_toss_day(fetch_day(day), expect=day, received_at=clock()))
        except Exception as exc:
            errors[day.isoformat()] = f"{type(exc).__name__}: {str(exc)[:200]}"
            if getattr(exc, "stop_cycle", False):
                stopped = "cycle_budget"
                continue
            if getattr(exc, "status_code", None) == 429:
                rate_limited = True
                for rest in todo[todo.index(day) + 1:]:
                    errors[rest.isoformat()] = "skipped:rate_limit"
                break
    with connect() as conn:
        bound_transaction(conn, wait())
        written = write_entries(conn, entries, market=market)
    return {"requested": requested, "written": written, "errors": errors, "unknown": sorted(errors),
            "rate_limited": rate_limited, "stopped": stopped}
