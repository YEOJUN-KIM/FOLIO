"""DATA-06 L2: ledger + daily-candle collection over the DATA-02 tables (no schema change).

Writes market_sessions / instrument_facts / ml_universe_members / ml_quote_snapshots /
ml_collection_tasks and runs the daily (1d) candle + missing-day recollection path.

Rules enforced here
* ml_raw_candles is append-only: INSERT .. ON CONFLICT DO NOTHING, never UPDATE/DELETE. A repeated key
  whose values differ is counted as a conflict (evidence) and never overwritten.
* No interpolation: a day the provider did not return stays missing (task PARTIAL), never filled.
* PIT: available_at = OUR receipt time, never the event time. Unknown stays NULL (facts) / UNKNOWN (run).
* Only days whose session is known (market_sessions, is_open) and already closed are tasked or stored;
  a date without a session row is reported UNKNOWN_SESSION, no calendar is guessed.
* price_adjustment is recorded UNKNOWN and turnover/amount is never derived (Toss gives neither).
* Real collection is OFF unless the caller passes enabled=True. Nothing here opens a network
  connection itself: the fetcher and the connection factory are injected.
* Guards: symbol cap, request cap, time budget, per-task lease + attempt cap, stop on rate limit.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable, Iterable, Sequence
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

from .collection_errors import error_category, error_detail
from .data_pipeline import RawCandle

KST = ZoneInfo("Asia/Seoul")
SOURCE = "TOSS"
DAILY = "1d"
TASK_KIND = "STOCK_CANDLE"
SESSION_KINDS = ("REGULAR", "LATE_OPEN", "EARLY_CLOSE", "HOLIDAY")
UNIVERSE_REASONS = ("FIXED", "RANKING", "MANUAL")
OPEN_STATUSES = ("PENDING", "PARTIAL", "FAILED")
MAX_SYMBOLS = 30
MAX_REQUESTS = 60
MAX_CANDLES = 400
LEASE_SECONDS = 300
MAX_ATTEMPTS = 5
STALE_RUN_SECONDS = 3600      # > the 900 s cycle cap + 300 s lease: an older RUNNING run with no live lease is dead
DB_WAIT_CAP_SECONDS = 30.0
DB_CLOCK_SHIFT = timedelta(0)     # production: ALWAYS zero (pure DB clock). Only tests with a synthetic clock patch it.


class CycleAborted(Exception):
    """Shutdown or lost ownership while a response was in hand: it is discarded and the task released."""
    stop_cycle = True
    attempted = False


class LedgerConflict(ValueError):
    """An existing verified row would have to change."""


def _aware(name: str, value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name}에는 시간대 정보가 필요합니다.")
    return value


def _symbol(value: str) -> str:
    text = value.strip().upper() if isinstance(value, str) else ""
    if not text:
        raise ValueError("종목 코드가 필요합니다.")
    return text


# ---------------------------------------------------------------- market_sessions
def upsert_market_session(conn, *, market: str, trade_date: date, is_open: bool, session_kind: str,
                          open_at: datetime | None, close_at: datetime | None,
                          expected_1m_bars: int | None, source: str,
                          verified_at: datetime | None = None, note: str | None = None) -> str:
    """Returns INSERTED / UNCHANGED / UPDATED. A verified row is never changed (LedgerConflict);
    an unverified one may be replaced by a differing value. Mirrors the table CHECKs up front."""
    if not market or not source:
        raise ValueError("market, source는 비어 있을 수 없습니다.")
    if session_kind not in SESSION_KINDS:
        raise ValueError("session_kind 값이 올바르지 않습니다.")
    if is_open:
        if (session_kind == "HOLIDAY" or open_at is None or close_at is None
                or _aware("close_at", close_at) <= _aware("open_at", open_at)
                or not expected_1m_bars or expected_1m_bars <= 0):
            raise ValueError("개장일에는 open_at < close_at 과 양수 expected_1m_bars가 필요합니다.")
    elif session_kind != "HOLIDAY" or (expected_1m_bars or 0) != 0:
        raise ValueError("휴장일은 HOLIDAY, 기대 1분봉 0이어야 합니다.")
    if verified_at is not None:
        _aware("verified_at", verified_at)
    wanted = (is_open, session_kind, open_at, close_at, expected_1m_bars, source, verified_at, note)
    row = conn.execute(
        "SELECT is_open,session_kind,open_at,close_at,expected_1m_bars,source,verified_at,note "
        "FROM market_sessions WHERE market=%s AND trade_date=%s FOR UPDATE", (market, trade_date)).fetchone()
    if row is None:
        done = conn.execute(
            "INSERT INTO market_sessions(market,trade_date,is_open,session_kind,open_at,close_at,"
            "expected_1m_bars,source,verified_at,note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT DO NOTHING RETURNING 1", (market, trade_date, *wanted)).fetchone()
        if done is not None:
            return "INSERTED"
        row = conn.execute(
            "SELECT is_open,session_kind,open_at,close_at,expected_1m_bars,source,verified_at,note "
            "FROM market_sessions WHERE market=%s AND trade_date=%s FOR UPDATE", (market, trade_date)).fetchone()
    current = (row["is_open"], row["session_kind"], row["open_at"], row["close_at"],
               row["expected_1m_bars"], row["source"], row["verified_at"], row["note"])
    if current == wanted:
        return "UNCHANGED"
    if row["verified_at"] is not None:
        raise LedgerConflict("검증된 세션 행은 변경하지 않습니다.")
    conn.execute(
        "UPDATE market_sessions SET is_open=%s,session_kind=%s,open_at=%s,close_at=%s,expected_1m_bars=%s,"
        "source=%s,verified_at=%s,note=%s WHERE market=%s AND trade_date=%s", (*wanted, market, trade_date))
    return "UPDATED"


# ---------------------------------------------------------------- instrument_facts
def save_instrument_fact(conn, fact, *, raw_payload: dict, source: str, run_id: int | None = None) -> bool:
    """`fact` is a day01_scout.InstrumentFacts-like object (unknown fields None). observed_at is our
    receipt time. Append-only: an existing (symbol, observed_at) is left untouched. True if inserted."""
    if not isinstance(raw_payload, dict) or not source:
        raise ValueError("raw_payload(dict)와 source가 필요합니다.")
    symbol = _symbol(fact.symbol)
    observed = _aware("observed_at", fact.observed_at)
    row = conn.execute(
        "INSERT INTO instrument_facts(symbol,observed_at,name,market,currency,security_type,is_common_share,"
        "status,krx_trading_suspended,liquidation_trading,source,collection_run_id,raw_payload) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (symbol,observed_at) DO NOTHING RETURNING 1",
        (symbol, observed, fact.name, fact.market, fact.currency, fact.security_type, fact.is_common_share,
         fact.status, fact.krx_trading_suspended, fact.liquidation_trading, source, run_id,
         Jsonb(raw_payload))).fetchone()
    return row is not None


# ---------------------------------------------------------------- ml_universe_members
def record_universe(conn, universe_key: str, members: Sequence[tuple[str, str, int | None]], *,
                    valid_from: datetime, observed_at: datetime, run_id: int | None = None) -> dict:
    """members = (symbol, reason, rank). Idempotent per (key, symbol, valid_from). Open memberships of
    symbols that left the set are closed at valid_from (valid_to only; nothing else is rewritten).
    A snapshot older than an already-open membership is refused (no back-dating)."""
    if not universe_key:
        raise ValueError("universe_key가 필요합니다.")
    _aware("valid_from", valid_from)
    _aware("observed_at", observed_at)
    if observed_at < valid_from:
        raise ValueError("observed_at은 valid_from보다 이르면 안 됩니다.")
    clean: dict[str, tuple[str, int | None]] = {}
    for symbol, reason, rank in members:
        symbol = _symbol(symbol)
        if reason not in UNIVERSE_REASONS or (rank is not None and rank <= 0):
            raise ValueError("reason/rank 값이 올바르지 않습니다.")
        if symbol in clean:
            raise ValueError(f"중복 종목: {symbol}")
        clean[symbol] = (reason, rank)
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("universe:" + universe_key,))
    latest = conn.execute("SELECT max(valid_from) AS m FROM ml_universe_members WHERE universe_key=%s",
                          (universe_key,)).fetchone()["m"]
    if latest is not None and valid_from < latest:
        raise LedgerConflict("valid_from이 기존 구성원보다 과거입니다.")
    added = 0
    for symbol, (reason, rank) in clean.items():
        row = conn.execute(
            "INSERT INTO ml_universe_members(universe_key,symbol,valid_from,valid_to,reason,rank,observed_at,"
            "collection_run_id) VALUES (%s,%s,%s,NULL,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING 1",
            (universe_key, symbol, valid_from, reason, rank, observed_at, run_id)).fetchone()
        added += int(row is not None)
    closed = conn.execute(
        "UPDATE ml_universe_members SET valid_to=%s WHERE universe_key=%s AND valid_to IS NULL "
        "AND valid_from < %s AND NOT (symbol = ANY(%s)) RETURNING 1",
        (valid_from, universe_key, valid_from, list(clean))).fetchall()
    return {"added": added, "closed": len(closed)}


# ---------------------------------------------------------------- ml_quote_snapshots
def save_quote_snapshot(conn, *, symbol: str, observed_at: datetime, available_at: datetime,
                        collected_at: datetime, price: Decimal, raw_payload: dict, source: str = SOURCE,
                        best_bid: Decimal | None = None, best_ask: Decimal | None = None,
                        bid_qty: Decimal | None = None, ask_qty: Decimal | None = None,
                        day_turnover_cum: Decimal | None = None, day_volume_cum: Decimal | None = None,
                        provider_at: datetime | None = None, decision_key: str | None = None) -> bool:
    """day_*_cum are stored only as the provider supplied them (None = not supplied; never derived)."""
    symbol = _symbol(symbol)
    for name, value in (("observed_at", observed_at), ("available_at", available_at), ("collected_at", collected_at)):
        _aware(name, value)
    if not observed_at <= available_at <= collected_at:
        raise ValueError("observed_at <= available_at <= collected_at 순서여야 합니다.")
    for name, value, positive in (("price", price, True), ("best_bid", best_bid, True), ("best_ask", best_ask, True),
                                  ("bid_qty", bid_qty, False), ("ask_qty", ask_qty, False),
                                  ("day_turnover_cum", day_turnover_cum, False),
                                  ("day_volume_cum", day_volume_cum, False)):
        if value is None:
            continue
        if not isinstance(value, Decimal) or not value.is_finite() or value < 0 or (positive and value == 0):
            raise ValueError(f"{name} 값이 올바르지 않습니다.")
    if best_bid is not None and best_ask is not None and best_ask < best_bid:
        raise ValueError("매도호가가 매수호가보다 낮습니다.")
    row = conn.execute(
        "INSERT INTO ml_quote_snapshots(source,symbol,observed_at,price,best_bid,best_ask,bid_qty,ask_qty,"
        "day_turnover_cum,day_volume_cum,provider_at,available_at,collected_at,decision_key,raw_payload) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (source,symbol,observed_at) DO NOTHING "
        "RETURNING 1", (source, symbol, observed_at, price, best_bid, best_ask, bid_qty, ask_qty,
                        day_turnover_cum, day_volume_cum, provider_at, available_at, collected_at, decision_key,
                        Jsonb(raw_payload))).fetchone()
    return row is not None


# ---------------------------------------------------------------- ml_collection_runs
def start_run(conn, *, source: str, interval: str, symbols: list[str], started_at: datetime,
              params: dict, trade_date: date | None = None) -> int:
    if not symbols:
        raise ValueError("requested_symbols가 비어 있습니다.")
    return int(conn.execute(
        "INSERT INTO ml_collection_runs(source,interval,requested_symbols,requested_count,status,started_at,"
        "params,price_adjustment,provider_ref,trade_date) VALUES (%s,%s,%s,%s,'RUNNING',%s,%s,'UNKNOWN',%s,%s) "
        "RETURNING id", (source, interval, Jsonb(symbols), len(symbols), started_at, Jsonb(params),
                         "toss:/api/v1/candles", trade_date)).fetchone()["id"])


def finish_run(conn, run_id: int, *, inserted: int, duplicates: int, errors: dict, finished_at: datetime,
               diagnostics: dict | None = None) -> str:
    status = "COMPLETED" if not errors else ("PARTIAL" if inserted or duplicates else "FAILED")
    errors = {**errors, "_diagnostics": diagnostics} if diagnostics is not None else errors
    conn.execute("UPDATE ml_collection_runs SET status=%s,inserted_rows=%s,duplicate_rows=%s,errors=%s,"
                 "finished_at=%s WHERE id=%s AND status='RUNNING'",
                 (status, inserted, duplicates, Jsonb(errors), finished_at, run_id))
    return status


# ---------------------------------------------------------------- ml_collection_tasks
@dataclass(frozen=True)
class TaskKey:
    kind: str
    source: str
    symbol: str
    interval: str
    trade_date: date

    def args(self):
        return (self.kind, self.source, self.symbol, self.interval, self.trade_date)


def ensure_task(conn, key: TaskKey, *, expected_count: int | None = None) -> bool:
    """Create PENDING if absent. An existing task (whatever its state) is untouched, so re-planning never
    resets DONE/ABANDONED work."""
    row = conn.execute(
        "INSERT INTO ml_collection_tasks(kind,source,symbol,interval,trade_date,status,expected_count) "
        "VALUES (%s,%s,%s,%s,%s,'PENDING',%s) ON CONFLICT DO NOTHING RETURNING 1", (*key.args(), expected_count)
    ).fetchone()
    return row is not None


def claim_task(conn, key: TaskKey, *, now: datetime, lease_seconds: int = LEASE_SECONDS,
               max_attempts: int = MAX_ATTEMPTS, run_id: int | None = None) -> bool:
    """Atomically take an open task (PENDING/PARTIAL/FAILED, or RUNNING with an expired lease). DONE and
    ABANDONED are never claimable. A task out of attempts becomes ABANDONED instead of being claimed."""
    _aware("now", now)
    conn.execute(
        "UPDATE ml_collection_tasks SET status='ABANDONED',lease_until=NULL,updated_at=%s,"
        "last_error=coalesce(last_error,'max attempts')  WHERE kind=%s AND source=%s AND symbol=%s AND interval=%s "
        "AND trade_date=%s AND attempts>=%s AND (status IN ('PENDING','PARTIAL','FAILED') "
        "OR (status='RUNNING' AND lease_until<=%s))", (now, *key.args(), max_attempts, now))
    row = conn.execute(
        "UPDATE ml_collection_tasks SET status='RUNNING',attempts=attempts+1,lease_until=%s,"
        "collection_run_id=%s,updated_at=%s "
        "WHERE kind=%s AND source=%s AND symbol=%s AND interval=%s AND trade_date=%s AND attempts<%s "
        "AND (status IN ('PENDING','PARTIAL','FAILED') OR (status='RUNNING' AND lease_until<=%s)) RETURNING 1",
        (now + timedelta(seconds=lease_seconds), run_id, now, *key.args(), max_attempts, now)).fetchone()
    return row is not None


def finish_task(conn, key: TaskKey, *, now: datetime, got_count: int | None = None,
                expected_count: int | None = None, error: str | None = None, run_id: int | None = None,
                verify_lease: "LeaseCheck | None" = None) -> str:
    """Only a RUNNING task finishes. error -> FAILED (count kept as is); else DONE when got>=expected,
    PARTIAL otherwise. Counts come from the data actually stored, never assumed."""
    if error is not None:
        status = "FAILED"
        error = error[:500] or "error"
    else:
        if expected_count is None or got_count is None:
            raise ValueError("DONE/PARTIAL에는 expected_count와 got_count가 필요합니다.")
        status = "DONE" if got_count >= expected_count else "PARTIAL"
    if run_id is not None and not _own_locked(conn, key, run_id, **_lease_args(verify_lease, now)):
        raise LedgerConflict("lease가 유효하지 않아 작업을 종료할 수 없습니다.")
    row = conn.execute(
        "UPDATE ml_collection_tasks SET status=%s,expected_count=coalesce(%s,expected_count),"
        "got_count=coalesce(%s,got_count),last_error=%s,lease_until=NULL,updated_at=%s "
        "WHERE kind=%s AND source=%s AND symbol=%s AND interval=%s AND trade_date=%s AND status='RUNNING' "
        "AND (%s::bigint IS NULL OR collection_run_id=%s) RETURNING 1",
        (status, expected_count, got_count, error, now, *key.args(), run_id, run_id)).fetchone()
    if row is None:
        raise LedgerConflict("RUNNING이 아닌 작업은 종료할 수 없습니다.")
    return status


def release_task(conn, key: TaskKey, *, now: datetime, reason: str, run_id: int | None = None,
                 verify_lease: "LeaseCheck | None" = None) -> bool:
    """Give back a task claimed by THIS run that was never tried (no request was sent): RUNNING -> PENDING and
    the attempt this claim consumed is returned, so a stop (shutdown / budget) never pushes a day toward ABANDONED."""
    if run_id is not None and not _own_locked(conn, key, run_id, **_lease_args(verify_lease, now)):
        return False
    row = conn.execute(
        "UPDATE ml_collection_tasks SET status='PENDING',attempts=greatest(attempts-1,0),lease_until=NULL,"
        "last_error=%s,updated_at=%s WHERE kind=%s AND source=%s AND symbol=%s AND interval=%s AND trade_date=%s "
        "AND status='RUNNING' AND (%s::bigint IS NULL OR collection_run_id=%s) RETURNING 1",
        (reason[:500], now, *key.args(), run_id, run_id)).fetchone()
    return row is not None


@dataclass(frozen=True)
class LeaseCheck:
    """Fresh reading of the caller's clock plus its fixed offset to the DB clock; see _own_locked."""
    now: datetime
    db_shift: timedelta = timedelta(0)


def _lease_args(check: "LeaseCheck | None", now: datetime) -> dict:
    """A run-bound write is ALWAYS lease-checked; without an explicit LeaseCheck the call's `now` and DB_CLOCK_SHIFT apply."""
    check = check or LeaseCheck(now, DB_CLOCK_SHIFT)
    return {"now": check.now, "db_shift": check.db_shift}


def _own_locked(conn, key: TaskKey, run_id: int, *, now: datetime, db_shift: timedelta = timedelta(0)) -> bool:
    """Take the task row lock FIRST, then judge the lease against the DATABASE clock as it is after the lock was granted.
    A single `WHERE lease_until>now()` is not enough: now() is the transaction start and the predicate is evaluated before
    a lock wait, so an owner that waited for the lock could pass with a lease that expired meanwhile. clock_timestamp()
    in a second statement runs only once the lock is held. The lease must be valid by the caller's clock (`now`, a fresh
    reading) AND by the DB clock; the stricter decides. `db_shift` maps the DB clock into the injected clock's frame and is
    zero in production (module constant DB_CLOCK_SHIFT, patched only by tests that use a synthetic clock; never inferred)."""
    row = conn.execute(
        "SELECT lease_until FROM ml_collection_tasks WHERE kind=%s AND source=%s AND symbol=%s AND interval=%s "
        "AND trade_date=%s AND status='RUNNING' AND collection_run_id=%s FOR UPDATE", (*key.args(), run_id)).fetchone()
    if row is None or row["lease_until"] is None or row["lease_until"] <= now:
        return False
    return bool(conn.execute("SELECT %s::timestamptz > clock_timestamp() + %s::interval AS valid",
                             (row["lease_until"], db_shift)).fetchone()["valid"])


def fence_task(conn, key: TaskKey, *, now: datetime, run_id: int, db_shift: timedelta | None = None) -> bool:
    """Lock the task row and confirm THIS run still owns it: RUNNING, claimed by `run_id`, lease not expired (checked
    after the lock is held, against the DB clock and `now`). Called inside the same transaction as the RAW write +
    finish_task, so a previous owner whose lease expired (and whose task another run re-claimed or finished) can neither
    store a candle nor change the state: the row lock makes the re-claim wait for this transaction, or makes this check
    see the new owner."""
    _aware("now", now)
    return _own_locked(conn, key, run_id, now=now, db_shift=DB_CLOCK_SHIFT if db_shift is None else db_shift)


def bound_transaction(conn, seconds: float) -> None:
    """Cap lock waits and statement time of the CURRENT transaction (SET LOCAL semantics). Without it a DB lock held
    elsewhere can stall the cycle far beyond its time budget. The injected `connect` still decides connect_timeout."""
    millis = max(1000, int(seconds * 1000))
    conn.execute("SELECT set_config('lock_timeout', %s, true), set_config('statement_timeout', %s, true)",
                 (f"{millis}ms", f"{millis}ms"))


def recover_stale(conn, *, now: datetime, run_grace_seconds: int = STALE_RUN_SECONDS) -> dict:
    """Heal what a DB outage / crash left behind. Only provably dead work is touched:
    * a daily-candle RUNNING task whose lease has expired -> FAILED (attempts kept; claim_task applies the caller's own
      attempt cap and abandons it later). A valid (unexpired) lease is never touched.
    * a RUNNING daily run (interval 1d, source TOSS) older than `run_grace_seconds` that has no RUNNING task with a live lease -> FAILED, evidence kept in
      errors. A younger run, or one that still holds a live lease, belongs to a live owner and is left alone.
    Idempotent and safe to run concurrently (guarded UPDATEs); never deletes, never writes RAW."""
    _aware("now", now)
    tasks = conn.execute(
        "UPDATE ml_collection_tasks SET status='FAILED',lease_until=NULL,updated_at=%s,"
        "last_error=coalesce(last_error,'')||'; stale lease recovered' "
        "WHERE status='RUNNING' AND lease_until<=%s AND kind=%s AND source=%s AND interval=%s RETURNING 1",
        (now, now, TASK_KIND, SOURCE, DAILY)).fetchall()
    runs = conn.execute(
        "UPDATE ml_collection_runs r SET status='FAILED',finished_at=%s,"
        "errors=r.errors||jsonb_build_object('_recovered','stale RUNNING run closed') "
        "WHERE r.status='RUNNING' AND r.source=%s AND r.interval=%s AND r.started_at<=%s AND NOT EXISTS (SELECT 1 FROM ml_collection_tasks t "
        "WHERE t.collection_run_id=r.id AND t.status='RUNNING' AND t.lease_until>%s) RETURNING 1",
        (now, SOURCE, DAILY, now - timedelta(seconds=run_grace_seconds), now)).fetchall()
    return {"tasks": len(tasks), "runs": len(runs)}


# ---------------------------------------------------------------- daily collection
def closed_open_sessions(conn, market: str, start: date, end: date, *, as_of: datetime,
                         require_verified: bool = False):
    """Returns (open_closed_dates, holidays, unknown_dates, not_yet_closed) for start..end inclusive.
    Only market_sessions rows decide; a date without a row is UNKNOWN (no calendar is guessed).
    require_verified=True also treats a row with verified_at NULL as UNKNOWN (fail closed)."""
    rows = conn.execute("SELECT trade_date,is_open,close_at,verified_at FROM market_sessions WHERE market=%s "
                        "AND trade_date BETWEEN %s AND %s", (market, start, end)).fetchall()
    known = {r["trade_date"]: r for r in rows}
    ready, holidays, unknown, early = [], [], [], []
    day = start
    while day <= end:
        row = known.get(day)
        if row is None or (require_verified and row["verified_at"] is None):
            unknown.append(day)
        elif not row["is_open"]:
            holidays.append(day)
        elif row["close_at"] <= as_of:
            ready.append(day)
        else:
            early.append(day)
        day += timedelta(days=1)
    return ready, holidays, unknown, early


def plan_daily_tasks(conn, symbols: Iterable[str], market: str, start: date, end: date, *,
                     as_of: datetime, require_verified: bool = False) -> dict:
    """Create PENDING 1d tasks (expected_count=1) for every symbol x closed open-session day."""
    _aware("as_of", as_of)
    if end < start:
        raise ValueError("end는 start 이후여야 합니다.")
    ready, holidays, unknown, early = closed_open_sessions(conn, market, start, end, as_of=as_of,
                                                              require_verified=require_verified)
    created = 0
    for symbol in dict.fromkeys(_symbol(s) for s in symbols):
        for day in ready:
            created += int(ensure_task(conn, TaskKey(TASK_KIND, SOURCE, symbol, DAILY, day), expected_count=1))
    return {"created": created, "task_dates": ready, "holidays": holidays,
            "unknown_session": unknown, "not_yet_closed": early}


def _daily_row(symbol: str, candle, received_at: datetime) -> tuple[date, RawCandle]:
    ts = candle.timestamp
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError("일봉 시각에 시간대 정보가 없습니다.")
    raw = RawCandle(SOURCE, symbol, DAILY, ts, received_at, received_at, candle.open_price, candle.high_price,
                    candle.low_price, candle.close_price, candle.volume)
    raw.validate()
    return ts.astimezone(KST).date(), raw


def _insert_raw(conn, raw: RawCandle, run_id: int) -> str:
    """Append-only. A 1d candle of a KST day that already has a row (even under another event_at spelling,
    e.g. 00:00 vs 09:00) is never added a second time: equal values -> duplicate, else conflict (kept)."""
    day_start = raw.event_at.astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0)
    old = conn.execute("SELECT open_price,high_price,low_price,close_price,volume FROM ml_raw_candles "
                       "WHERE source=%s AND symbol=%s AND interval=%s AND event_at>=%s AND event_at<%s "
                       "ORDER BY event_at LIMIT 1",
                       (raw.source, raw.symbol, raw.interval, day_start, day_start + timedelta(days=1))).fetchone()
    if old is None:
        row = conn.execute(
            "INSERT INTO ml_raw_candles(source,symbol,interval,event_at,available_at,collected_at,open_price,"
            "high_price,low_price,close_price,volume,collection_run_id,raw_payload) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (source,symbol,interval,event_at) "
            "DO NOTHING RETURNING 1",
            (raw.source, raw.symbol, raw.interval, raw.event_at, raw.available_at, raw.collected_at,
             raw.open_price, raw.high_price, raw.low_price, raw.close_price, raw.volume, run_id,
             Jsonb(raw.raw_payload()))).fetchone()
        if row is not None:
            return "inserted"
        old = conn.execute("SELECT open_price,high_price,low_price,close_price,volume FROM ml_raw_candles "
                           "WHERE source=%s AND symbol=%s AND interval=%s AND event_at=%s",
                           (raw.source, raw.symbol, raw.interval, raw.event_at)).fetchone()
    same = old is not None and (old["open_price"], old["high_price"], old["low_price"], old["close_price"],
                                old["volume"]) == (raw.open_price, raw.high_price, raw.low_price,
                                                   raw.close_price, raw.volume)
    return "duplicate" if same else "conflict"


def collect_daily(connect: Callable, fetch: Callable[[str, int], list], symbols: Sequence[str], *,
                  market: str, start: date, end: date, enabled: bool = False,
                  clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                  max_symbols: int = MAX_SYMBOLS, max_requests: int = MAX_REQUESTS,
                  time_budget_seconds: float = 120.0, max_attempts: int = MAX_ATTEMPTS,
                  lease_seconds: int = LEASE_SECONDS, monotonic: Callable[[], float] = time.monotonic,
                  require_verified: bool = False, settle_seconds: int = 0,
                  should_stop: Callable[[], bool] | None = None,
                  should_abort: Callable[[], bool] | None = None) -> dict:
    """One run: plan tasks, then per symbol claim its open tasks, fetch ONE window, store only candles of
    tasked, closed dates, and settle each task from what was actually stored/seen. Re-running resumes
    (DONE tasks are skipped, expired leases are retaken); missing days are re-requested only while their
    task is open and attempts remain."""
    if not enabled:
        return {"status": "SKIPPED_DISABLED", "reason": "실수집은 기본 OFF입니다. enabled=True가 필요합니다."}
    if settle_seconds < 0:
        raise ValueError("settle_seconds는 0 이상이어야 합니다.")
    names = list(dict.fromkeys(_symbol(s) for s in symbols))
    if not names or len(names) > max_symbols:
        raise ValueError(f"종목은 1~{max_symbols}개여야 합니다.")
    if (end - start).days + 1 > MAX_CANDLES:
        raise ValueError("조회 기간이 상한을 넘습니다.")
    began = monotonic()
    now = _aware("clock", clock())
    db_shift = DB_CLOCK_SHIFT

    def lease_check() -> LeaseCheck:
        return LeaseCheck(clock(), db_shift)

    def db_wait() -> float:       # lock/statement cap for one transaction: what is left of the budget, 5..30 s
        return max(5.0, min(DB_WAIT_CAP_SECONDS, time_budget_seconds - (monotonic() - began)))

    with connect() as conn:
        bound_transaction(conn, db_wait())
        recovered = recover_stale(conn, now=now)
        plan = plan_daily_tasks(conn, names, market, start, end, as_of=now - timedelta(seconds=settle_seconds),
                                require_verified=require_verified)
        run_id = start_run(conn, source=SOURCE, interval=DAILY, symbols=names, started_at=now, trade_date=end,
                           params={"market": market, "start": start.isoformat(), "end": end.isoformat(),
                                   "price_adjustment": "UNKNOWN", "turnover": "NOT_SUPPLIED",
                                   "available_at": "RECEIPT_TIME", "kind": "daily_recollect"})
    inserted = duplicates = conflicts = requests = 0
    errors: dict = {}
    details: dict = {}
    stopped = None
    tasked = {d: None for d in plan["task_dates"]}
    for symbol in names:
        if requests >= max_requests:
            stopped = stopped or "request_budget"
        if monotonic() - began >= time_budget_seconds:
            stopped = stopped or "time_budget"
        if should_stop is not None and should_stop():
            stopped = stopped or "stop_requested"
        if stopped:
            errors[symbol] = f"skipped:{stopped}"
            continue
        claimed: list[TaskKey] = []
        with connect() as conn:
            bound_transaction(conn, db_wait())
            for day in tasked:
                key = TaskKey(TASK_KIND, SOURCE, symbol, DAILY, day)
                if claim_task(conn, key, now=clock(), lease_seconds=lease_seconds, max_attempts=max_attempts,
                              run_id=run_id):
                    claimed.append(key)
        if not claimed:
            continue
        if monotonic() - began >= time_budget_seconds or (should_stop is not None and should_stop()):
            with connect() as conn:         # the claim itself used up the budget: nothing was sent, give the tasks back
                bound_transaction(conn, db_wait())
                for key in claimed:
                    release_task(conn, key, now=clock(), reason="stopped before request", run_id=run_id,
                                 verify_lease=lease_check())
            stopped = stopped or "time_budget"
            errors[symbol] = f"skipped:{stopped}"
            continue
        wanted_days = {k.trade_date for k in claimed}
        window = (clock().astimezone(KST).date() - min(wanted_days)).days + 1
        requests += 1
        try:
            candles = fetch(symbol, min(max(window, 1), MAX_CANDLES))
            received_at = _aware("clock", clock())
            if should_abort is not None and should_abort():     # shutdown / ownership lost: store nothing
                raise CycleAborted("stopped before storing the response")
            found: dict[date, RawCandle] = {}
            for candle in candles:
                day, raw = _daily_row(symbol, candle, received_at)
                if day in wanted_days:
                    found[day] = raw
            stored = {"inserted": 0, "duplicates": 0, "conflicts": 0}
            notes: dict = {}
            with connect() as conn:         # ONE transaction: fence + RAW + task state commit or roll back together
                bound_transaction(conn, db_wait())
                for key in claimed:
                    label = f"{symbol}:{key.trade_date}"
                    if not fence_task(conn, key, now=clock(), run_id=run_id, db_shift=db_shift):
                        # lease expired / re-claimed / finished by someone else: write NOTHING for this task
                        notes[label] = "lease lost; result left to the new owner"
                        continue
                    raw = found.get(key.trade_date)
                    got = 0
                    if raw is not None:
                        outcome = _insert_raw(conn, raw, run_id)
                        stored["inserted"] += outcome == "inserted"
                        stored["duplicates"] += outcome == "duplicate"
                        if outcome == "conflict":
                            stored["conflicts"] += 1
                            notes[label] = "stored candle differs from provider (kept)"
                        got = 1 if outcome != "conflict" else 0
                    finish_task(conn, key, now=received_at, got_count=got, expected_count=1, run_id=run_id,
                                verify_lease=lease_check())
            inserted += stored["inserted"]          # counted only after the transaction committed
            duplicates += stored["duplicates"]
            conflicts += stored["conflicts"]
            errors.update(notes)
        except Exception as exc:
            category = error_category(exc)
            errors[symbol] = str(exc)[:300]
            details[symbol] = error_detail(exc)
            budget_stop = bool(getattr(exc, "stop_cycle", False))
            untried = budget_stop and not getattr(exc, "attempted", True)
            if isinstance(exc, CycleAborted):
                budget_stop = untried = True
            with connect() as conn:
                bound_transaction(conn, db_wait())
                for key in claimed:
                    try:
                        if untried:
                            release_task(conn, key, now=clock(), reason=f"stopped: {exc}", run_id=run_id,
                                         verify_lease=lease_check())
                        else:
                            finish_task(conn, key, now=clock(), error=f"{category}: {exc}", run_id=run_id,
                                        verify_lease=lease_check())
                    except LedgerConflict:
                        pass
            if budget_stop:
                stopped = "cycle_budget"
            elif isinstance(exc, psycopg.Error):        # a sick DB: stop the cycle, leftovers are recovered next cycle
                stopped = "db_error"
            elif category == "RATE_LIMIT":
                stopped = "rate_limit"
    with connect() as conn:
        bound_transaction(conn, db_wait())
        status = finish_run(conn, run_id, inserted=inserted, duplicates=duplicates, errors=errors,
                            finished_at=clock(),
                            diagnostics={"error_details": details, "stopped": stopped, "requests": requests,
                                         "conflicts": conflicts,
                                         "plan": {k: [d.isoformat() for d in v] if isinstance(v, list) else v
                                                  for k, v in plan.items()}})
    return {"status": status, "run_id": run_id, "inserted": inserted, "duplicates": duplicates,
            "conflicts": conflicts, "requests": requests, "stopped": stopped, "errors": errors,
            "unknown_session": plan["unknown_session"], "recovered": recovered}
