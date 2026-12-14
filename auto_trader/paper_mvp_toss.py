"""FOLIO-SCOUT-03: Toss-shaped `MvpDataSource` assembled from the EXISTING DAY-01 read adapters (not registered anywhere).

Nothing here creates a client, reads credentials or contacts a network by itself. The caller must pass already-built
`Fetchers`; `toss_fetchers(client, clock)` wires the existing adapters to an already-built (and, for order books, already
fenced) client. The real provider stays disabled until someone both registers it (`paper_mvp_source.register_provider`)
and sets FOLIO_MVP_SCOUT_SOURCE=ENABLED. Neither happens in this repository.

Why a cache: `PaperMvp._select` is called by the engine ON THE EVENT LOOP (`candidate_provider(now)`), so a network call there would
freeze every request, the emergency stop included. Reads below therefore NEVER do network I/O: they return the last completed
result (or "no data") and wake a one-thread background worker. Entry discovery and held-lot price/bar refresh use two separate
workers, so a slow discovery cannot delay price reads for held lots. Anything old, from the future, or incomplete = no data
(fail closed). Held lots and the emergency stop are not touched by this module.
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from collections import deque
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Callable
from urllib.parse import urlencode

from .day01_scout import FetchResult, snapshot_from_payload
from .day01_scout_orderbook import MAX_SYMBOLS, valid_symbol
from .models import LiveStockCandle
from .day01_scout_source import _FENCE_LOCK, fence_intact
from .paper_mvp import PipelineInput
from . import paper_mvp_daily as daily
from .trading import KST

_log = logging.getLogger("auto_trader.paper_mvp_toss")
MINUTE = timedelta(minutes=1)
SESSION_MINUTES = 390
# Entry discovery requests per refresh (upper bound without client-internal 429/401 retries):
#   rankings 1 + stocks 1 + candles <=2/symbol (<=400 bars at 200/page) + order books 1/symbol + prices 1  = 3*K + 3 (K<=4 -> 15)
# This is the LOGICAL count. The client may add 429 retries and token requests; the hard wire cap is the fence's max_requests/path_caps,
# which the activation step must set.
ENTRY_REFRESH_INTERVAL, WATCH_REFRESH_INTERVAL = 30.0, 5.0       # seconds (monotonic), per worker
ENTRY_DEADLINE = 45.0                                            # a refresh older than this is abandoned, never published
PRICE_MAX_AGE, BARS_MAX_AGE = timedelta(seconds=20), timedelta(seconds=90)
INPUT_MAX_AGE = timedelta(seconds=10)                            # Scout judges books/facts AT as_of, so a cached input must be young
WATCH_DEADLINE = 20.0
MAX_BARS = 400                                                   # <= 2 candle pages of 200
WATCH_TTL = 300.0                                                # a symbol nobody asked about for 5 min leaves the watch set
MAX_WATCH = 40
PRICE_PROVENANCE = "REQUEST_START_RECEIPT_ONLY"                  # the /prices adapter exposes no provider timestamp (see quote_info)
UNIVERSE_SCOPE = "RANKING_TOP_BY_TRADING_AMOUNT"                 # NOT the whole market: only symbols the ranking endpoint returned
RANKING_TYPE = "MARKET_TRADING_AMOUNT"                           # the ONLY ranking type the existing client/adapters request
VOLUME_RANKING = "NOT_SUPPORTED_BY_EXISTING_CLIENT_CONTRACT"     # no trading-volume ranking is requested or merged
# FOLIO-SCOUT-09 (measured once, 2026-12-11, one symbol, 1m: count=200 -> 200 rows newest-first, string timestamps with +09:00,
# `nextBefore` = the minute right before the page's oldest row, and `before=nextBefore` returned a page that starts AT that minute).
# Whether a cursor is inclusive or exclusive in general, and what a bar's label means (start or end of its minute), are NOT known.
CANDLE_PAGE_ROWS = 200                                           # the only page size ever requested (smaller counts are unmeasured)
MAX_CANDLE_PAGES = 2                                             # hard stop per symbol and refresh (MAX_BARS = 2 x 200)
PROVIDER_PRICE_MAX_AGE = timedelta(seconds=30)                   # entry only; the meaning of /prices `timestamp` is unconfirmed
QUOTE_FRESH = "PROVIDER_TS_FRESH"
# FOLIO-BASELINE-02: daily context (completed 1d bars, KOSPI/KOSDAQ 1d, prior-session opening volume). Cache-only reads, own worker.
# FOLIO-BASELINE-03 (measured once, 2026-12-11, 4 HTTP calls: 1 auth + 005930 1d + KOSPI index 1d + stocks[005930,247540]): 1d and index 1d
# `count=200` -> 200 rows, NEWEST-FIRST, string OHLCV, `timestamp` = KST midnight (`...T00:00:00.000+09:00`), the same-day (forming) bar IS included,
# no duplicate dates/weekends; stock rows also carry `currency`; /stocks `market` = "KOSPI" | "KOSDAQ" (005930 / 247540). Range = 2026-02-20..2026-12-11
# (~9.7 months), so split/adjustment behaviour is UNCONFIRMED (no known split inside it); trading-day/label semantics stay UNCONFIRMED; no sector data.
DAILY_REFRESH_INTERVAL = 600.0                                   # seconds between attempts while the context is missing/incomplete
DAILY_DEADLINE = 60.0
DAILY_MAX_AGE = timedelta(hours=10)                              # and it must be fetched on the SAME KST date as the as_of it serves
MAX_EXIT_SYMBOLS = 20                                            # FOLIO-BASELINE-05: held swing symbols tracked for exit data (bounded by MAX_WATCH-like caps)
EXIT_FETCH_PER_RUN = 6                                           # one 1d page per symbol, at most this many symbols per worker run (oldest attempt first)
EXIT_REFRESH_INTERVAL = 30.0                                     # worker wake-up spacing; one symbol is retried only every DAILY_REFRESH_INTERVAL
INDEX_PATHS = tuple(f"/api/v1/market-indicators/{m}/candles" for m in daily.MARKETS)   # exact GET paths (existing client contract)


class FenceWindow:
    """FOLIO-SCOUT-07: the fences' `max_requests`/path caps are process-lifetime totals, so a long-running provider would hit
    "request cap reached" for good. A window renews those counters (under the fence lock) at most `max_renewals_per_minute`
    times per rolling minute, so the hard ceiling becomes renewals/min x the fence's own max_requests. When the renewal budget is
    used up it refuses (fail closed: that refresh is skipped and nothing is sent). Only counters of the expected shape are reset."""
    def __init__(self, counters, *, max_renewals_per_minute: int, monotonic: Callable[[], float] = time.monotonic):
        if type(max_renewals_per_minute) is not int or max_renewals_per_minute < 1:
            raise ValueError("max_renewals_per_minute must be a positive int")
        self._counters, self._max, self._mono = tuple(counters), max_renewals_per_minute, monotonic
        self._at: deque = deque()
        self.refused = 0

    def renew(self) -> bool:
        with _FENCE_LOCK:
            now = self._mono()
            while self._at and now - self._at[0] >= 60.0:
                self._at.popleft()
            shaped = all(isinstance(c, dict) and "total" in c and isinstance(c.get("paths"), dict) for c in self._counters)
            if len(self._at) >= self._max or not shaped:
                self.refused += 1
                return False
            self._at.append(now)
            for counts in self._counters:
                counts["total"] = 0
                counts["paths"].clear()
            return True


class CandlePageError(ValueError):
    """A candle page or page chain broke the measured contract. The WHOLE fetch for that symbol is dropped (fail closed)."""


def _dec(value) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise CandlePageError("bad number")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise CandlePageError("bad number") from None
    if not number.is_finite():
        raise CandlePageError("bad number")
    return number


def _aware(text) -> datetime:
    if not isinstance(text, str):
        raise CandlePageError("bad timestamp")
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        raise CandlePageError("bad timestamp") from None
    if stamp.utcoffset() is None:
        raise CandlePageError("naive timestamp")
    return stamp


def parse_candle_page(result) -> tuple:
    """`result` of one `/candles` page -> (candles newest-first, raw nextBefore or None). Anything unexpected raises CandlePageError:
    non-list/oversized page, naive or non-minute timestamps, rows not strictly newest-first (duplicates), non-finite/non-positive
    prices, inconsistent OHLC, negative volume."""
    rows = result.get("candles") if isinstance(result, dict) else None
    if not isinstance(rows, list) or len(rows) > CANDLE_PAGE_ROWS:
        raise CandlePageError("bad page shape")
    out = []
    for item in rows:
        if not isinstance(item, dict):
            raise CandlePageError("bad row")
        stamp = _aware(item.get("timestamp"))
        if stamp.second or stamp.microsecond:
            raise CandlePageError("not minute aligned")
        o, h, low, c = (_dec(item.get(k)) for k in ("openPrice", "highPrice", "lowPrice", "closePrice"))
        volume = _dec(item.get("volume"))
        if min(o, h, low, c) <= 0 or volume < 0 or not (low <= o <= h and low <= c <= h):
            raise CandlePageError("inconsistent bar")
        if out and stamp >= out[-1].timestamp:
            raise CandlePageError("not strictly newest-first")
        out.append(LiveStockCandle(timestamp=stamp, open_price=o, high_price=h, low_price=low, close_price=c, volume=volume))
    cursor = result.get("nextBefore")
    if cursor is not None and (not isinstance(cursor, str) or not cursor):
        raise CandlePageError("bad cursor")
    return out, cursor


def collect_candles(fetch_page: Callable[[str | None], object], count: int) -> list:
    """Chronological candles (at most `count`, newest kept) from up to MAX_CANDLE_PAGES pages, newest page first.
    `fetch_page(cursor)` returns one page's `result` (cursor None = newest page). Fail closed (CandlePageError, nothing returned) on:
    a cursor that does not parse, is repeated or does not move strictly back in time (loop); a cursor with an empty page; a page whose
    newest bar is not exactly one minute before the previous page's oldest bar (overlap/duplicate or a gap at the seam). Reaching the
    page cap without enough bars just returns what was proven contiguous (the coverage report shows the shortfall). Only the measured
    behaviour is assumed: which side of the cursor is inclusive is NOT, which is why overlap is rejected instead of merged."""
    if type(count) is not int or count < 1:
        raise ValueError("count must be a positive int")
    want = min(count, MAX_BARS)
    pages = min(MAX_CANDLE_PAGES, -(-want // CANDLE_PAGE_ROWS))
    got, cursor, seen = [], None, set()
    for _ in range(pages):
        rows, following = parse_candle_page(fetch_page(cursor))
        if rows:
            if got and rows[0].timestamp != got[-1].timestamp - MINUTE:
                raise CandlePageError("overlap, duplicate or gap at the page seam")
            got.extend(rows)
        if len(got) >= want or following is None:
            break
        if not rows:
            raise CandlePageError("cursor without rows")
        if following in seen or _aware(following) >= rows[-1].timestamp:
            raise CandlePageError("cursor loop or no progress")
        seen.add(following)
        cursor = following
    return list(reversed(got[:want]))


@dataclass(frozen=True)
class Quote:
    """One `/prices` row. `provider_ts` is the provider's own `timestamp` (None if absent/unparseable/naive); what it denotes
    (last trade, quote, snapshot) is UNCONFIRMED. It is kept apart from the local receipt time."""
    price: Decimal
    provider_ts: datetime | None
    currency: str


def parse_price_quotes(result, symbols) -> dict:
    """`/prices` result list -> {symbol: Quote}. Unrequested, duplicated, non-KRW or non-positive/non-finite rows are dropped."""
    if not isinstance(result, list):
        raise ValueError("bad prices shape")
    wanted, seen, bad, out = set(symbols), set(), set(), {}
    for item in result:
        symbol = item.get("symbol") if isinstance(item, dict) else None
        if not isinstance(symbol, str) or symbol not in wanted:
            continue
        if symbol in seen:
            bad.add(symbol)
        seen.add(symbol)
        try:
            price = _dec(item.get("lastPrice"))
        except CandlePageError:
            bad.add(symbol)
            continue
        if price <= 0 or item.get("currency") != "KRW":
            bad.add(symbol)
            continue
        try:
            stamp = _aware(item.get("timestamp"))
        except CandlePageError:
            stamp = None
        out[symbol] = Quote(price, stamp, "KRW")
    return {s: q for s, q in out.items() if s not in bad}


def judge_quote(quote: Quote, received_at: datetime, clock_uncertainty) -> tuple:
    """(status, provider age in seconds or None). Age is measured to the local RECEIPT of the response (never to the request start),
    so slow responses look older. Only QUOTE_FRESH may feed a NEW entry."""
    guard = clock_uncertainty if isinstance(clock_uncertainty, timedelta) and clock_uncertainty > timedelta(0) else timedelta(0)
    if quote.provider_ts is None:
        return "PROVIDER_TS_INVALID", None
    age = received_at - quote.provider_ts
    if age < timedelta(0):                                   # no tolerance (same rule as the order-book adapter): after receipt = future
        return "PROVIDER_TS_FUTURE", age.total_seconds()
    return ("PROVIDER_TS_STALE" if age > PROVIDER_PRICE_MAX_AGE + guard else QUOTE_FRESH), age.total_seconds()


@dataclass(frozen=True)
class Fetchers:
    """Injected, synchronous, read-only. Each may raise; every failure degrades to "no data" for that part."""
    ranking: Callable[[], FetchResult]                          # existing RankingFetcher (stamps the receipt time)
    facts: Callable[[tuple, tuple, datetime], tuple]            # (symbols, raw ranking rows, ranking received_at) -> (facts, notes)
    candles: Callable[[str, int], list]                         # (symbol, count) -> chronological candles, NEVER cached/replayed
    recent_bars: Callable[[str, int], list]                     # same data for held/watched symbols (separate client lock key)
    orderbooks: Callable[[tuple], tuple]                        # (symbols) -> (results, stopped)
    prices: Callable[[tuple], dict]                             # (symbols) -> {symbol: Decimal}
    quotes: Callable[[tuple], dict] | None = None               # (symbols) -> {symbol: Quote}; when set it replaces `prices` and gates NEW entries
    daily: Callable[[str, int], list] | None = None             # (symbol, count) -> 1d candles (ONE page); None = no daily data
    index_daily: Callable[[str, int], list] | None = None       # ("KOSPI"|"KOSDAQ", count) -> index 1d candles (ONE page)
    history_rows: Callable[[str, datetime], list] | None = None  # (symbol, as_of) -> prior-session 1m rows from STORED data (never the API)


STORED_LOOKBACK_DAYS = 45                                        # calendar days of prior sessions read (>= rel_volume_days trading days + holidays)


def stored_history_reader(query: Callable[[str, tuple], list], *, lookback_days: int = STORED_LOOKBACK_DAYS) -> Callable[[str, datetime], list]:
    """`Fetchers.history_rows` over EXISTING stored 1m rows (`ml_raw_candles`, source TOSS). READ-ONLY and bounded: one SELECT per symbol,
    prior KST sessions only, opening minutes only, rows already available (available_at and collected_at <= as_of), at most
    lookback_days x opening minutes (+1 to detect truncation -> error -> history UNAVAILABLE). `query(sql, params)` is injected (no DB is
    opened here). Conflicting duplicates of a minute drop that minute (the session then counts as incomplete in `daily.volume_history`)."""
    from .paper_mvp_signals import BASELINE_V1 as P
    n = P.opening_range_minutes
    limit = lookback_days * n

    def read(symbol: str, as_of: datetime) -> list:
        if not valid_symbol(symbol) or not isinstance(as_of, datetime) or as_of.utcoffset() is None:
            raise ValueError("bad history request")
        today = as_of.astimezone(KST).replace(hour=0, minute=0, second=0, microsecond=0)
        rows = query(
            "SELECT symbol, event_at, available_at, collected_at, volume FROM ml_raw_candles "
            "WHERE source = 'TOSS' AND interval = '1m' AND symbol = %s AND event_at >= %s AND event_at < %s "
            "AND available_at <= %s AND collected_at <= %s "
            "AND (event_at AT TIME ZONE 'Asia/Seoul')::time >= TIME '09:00' "
            "AND (event_at AT TIME ZONE 'Asia/Seoul')::time < (TIME '09:00' + %s * INTERVAL '1 minute') "
            "ORDER BY event_at LIMIT %s",
            (symbol, today - timedelta(days=lookback_days), today, as_of, as_of, n, limit + 1))
        if len(rows) > limit:
            raise ValueError("stored history exceeds the bound")
        seen, bad = {}, set()
        for r in rows:
            key = r.get("event_at")
            if key in seen and seen[key].get("volume") != r.get("volume"):
                bad.add(key)
            seen.setdefault(key, r)
        return [r for k, r in seen.items() if k not in bad and r.get("symbol") == symbol]
    return read


def toss_fetchers(client, clock: Callable[[], datetime], *, orderbook_client=None, history_query: Callable | None = None) -> Fetchers:
    """Existing adapters. `client` serves rankings/stocks/candles/prices and must be fenced for exactly those GETs (e.g.
    `guard_toss_client(..., also_allow=...)`). The order-book fence (`guard_toss_orderbook_client`) allows ONLY token + order-book
    requests, so it needs its OWN client instance: pass it as `orderbook_client`. Without it (or if it is not fenced) there are no
    order books, the spread stays UNKNOWN and Scout holds."""
    from .day01_scout_facts import InstrumentFactsSource, toss_stocks_source
    from .day01_scout_orderbook import fetch_orderbook_results
    from .day01_scout_source import RankingFetcher, toss_ranking_source
    from .brokers.toss.request_budget import RequestBudget
    ranking = RankingFetcher(toss_ranking_source(client), clock=clock)
    facts_source = InstrumentFactsSource(toss_stocks_source(client), clock=clock)   # no /stocks/all directory request

    def prices(symbols):
        with RequestBudget(15.0, 1).activate():
            return client.current_prices(list(symbols))
    def quotes(symbols):
        wanted = tuple(dict.fromkeys(s for s in symbols if valid_symbol(s)))
        if not wanted:
            return {}
        with RequestBudget(15.0, 1).activate():
            payload = client._authorized_json_request(f"{client.base_url}/api/v1/prices?{urlencode({'symbols': ','.join(wanted)})}")
        return parse_price_quotes(payload.get("result") if isinstance(payload, dict) else None, wanted)

    def candles(symbol, count):
        if not valid_symbol(symbol):
            raise ValueError("bad symbol")

        def page(cursor):
            query = {"symbol": symbol, "interval": "1m", "count": CANDLE_PAGE_ROWS}   # always the measured page size
            if cursor is not None:
                query["before"] = cursor
            with RequestBudget(15.0, 1).activate():
                payload = client._authorized_json_request(f"{client.base_url}/api/v1/candles?{urlencode(query)}")
            return payload.get("result") if isinstance(payload, dict) else None
        return collect_candles(page, count)                        # no adapter cache; cursor/seam violations raise

    def _one_page(path, query):
        with RequestBudget(15.0, 1).activate():
            payload = client._authorized_json_request(f"{client.base_url}{path}?{urlencode(query)}")
        result = payload.get("result") if isinstance(payload, dict) else None
        rows = result.get("candles") if isinstance(result, dict) else None
        if not isinstance(rows, list) or len(rows) > daily.DAILY_COUNT:
            raise CandlePageError("bad daily page shape")
        out = []
        for item in rows:
            if not isinstance(item, dict):
                raise CandlePageError("bad row")
            out.append(LiveStockCandle(timestamp=_aware(item.get("timestamp")), open_price=_dec(item.get("openPrice")),
                                       high_price=_dec(item.get("highPrice")), low_price=_dec(item.get("lowPrice")),
                                       close_price=_dec(item.get("closePrice")), volume=_dec(item.get("volume"))))
        return sorted(out, key=lambda x: x.timestamp)

    def daily_candles(symbol, count):
        if not valid_symbol(symbol) or count != daily.DAILY_COUNT:
            raise ValueError("bad daily request")
        return _one_page("/api/v1/candles", {"symbol": symbol, "interval": "1d", "count": count})

    def index_daily(market, count):
        if market not in daily.MARKETS or count != daily.DAILY_COUNT:
            raise ValueError("bad index request")
        return _one_page(f"/api/v1/market-indicators/{market}/candles", {"interval": "1d", "count": count})
    return Fetchers(
        daily=daily_candles, index_daily=index_daily,
        history_rows=None if history_query is None else stored_history_reader(history_query),
        ranking=ranking,
        facts=lambda symbols, rows, at: facts_source.collect(symbols, ranking_rows=rows, ranking_received_at=at),
        candles=candles,
        recent_bars=candles,
        orderbooks=lambda symbols: fetch_orderbook_results(orderbook_client, symbols, clock=clock),
        prices=prices, quotes=quotes)


def toss_provider_factory(client, orderbook_client, clock: Callable[[], datetime], *, clock_uncertainty: timedelta | None,
                          fence_window: "FenceWindow | None" = None, history_query: Callable | None = None, **kw) -> Callable[[], "TossScoutSource"]:
    """Zero-argument factory for `paper_mvp_source.register_provider`. It is NOT registered or called here, builds no client and does
    no I/O. Both clients must already be fenced (read client: `guard_toss_client`; order-book client: a SEPARATE instance still
    `fence_intact` after `guard_toss_orderbook_client`); anything else is refused when the factory is made."""
    if getattr(client, "_day01_fence_installed", None) is None:
        raise ValueError("read client is not fenced (guard_toss_client)")
    if orderbook_client is client or not fence_intact(orderbook_client):
        raise ValueError("order-book client must be a separate, intact guard_toss_orderbook_client instance")
    return lambda: TossScoutSource(toss_fetchers(client, clock, orderbook_client=orderbook_client, history_query=history_query), clock=clock,
                                   clock_uncertainty=clock_uncertainty, fence_window=fence_window, **kw)


def session_coverage(candles, cutoff: datetime, clock_uncertainty) -> dict:
    """What the completed 1m bars cover of today's [09:00, 15:30) KST session, judged at `cutoff`. Reporting only (Scout still
    judges gaps): a short or truncated response becomes visible instead of looking like a quiet symbol."""
    local = cutoff.astimezone(KST)
    open_at = local.replace(hour=9, minute=0, second=0, microsecond=0)
    done = {c.timestamp.astimezone(KST) for c in completed(candles, cutoff, clock_uncertainty)}
    guard = clock_uncertainty if isinstance(clock_uncertainty, timedelta) and clock_uncertainty > timedelta(0) else timedelta(0)
    expected = [open_at + i * MINUTE for i in range(SESSION_MINUTES) if open_at + i * MINUTE + MINUTE + guard <= local]
    missing = [m for m in expected if m not in done]
    prefix = 0
    while prefix < len(expected) and expected[prefix] in done:
        prefix += 1
    return dict(expected=len(expected), present=len(expected) - len(missing), missing=len(missing), contiguous_from_open=prefix,
                first_missing=missing[0] if missing else None, complete=bool(expected) and not missing)


def completed(candles, cutoff, clock_uncertainty) -> list:
    """Bars whose minute (plus declared clock uncertainty) had ended when the request STARTED (`cutoff`): a response built just
    before the minute closed can arrive after it, so the receipt time is not a safe cutoff. Others may still be partial.
    FOLIO-SCOUT-09: whether a bar's timestamp labels the START or the END of its minute is unconfirmed (a still-forming 15:30 bar
    existed at 15:29). "timestamp + 1 minute <= cutoff" is safe under both readings (under an end label it merely lags one minute).
    Bars before 09:00 KST or from another KST date are dropped too: their market segment (pre-market vs regular) is unconfirmed."""
    guard = clock_uncertainty if isinstance(clock_uncertainty, timedelta) and clock_uncertainty > timedelta(0) else timedelta(0)
    local = cutoff.astimezone(KST)
    opened = local.replace(hour=9, minute=0, second=0, microsecond=0)
    return [c for c in candles if isinstance(getattr(c, "timestamp", None), datetime) and c.timestamp.utcoffset() is not None
            and c.timestamp + MINUTE + guard <= cutoff and c.timestamp.astimezone(KST) >= opened]


def candle_rows(symbol, candles, received_at, clock_uncertainty, cutoff=None) -> list:
    """Completed bars only -> DAY-01 raw rows. `available_at`/`collected_at` = OUR receipt stamp (an upper bound); a bar whose
    minute (plus declared clock uncertainty) had not ended at receipt is dropped. Toss candles carry no turnover, so
    `turnover` is only set if the fetcher supplies one (then exact VWAP is possible; otherwise the pipeline cannot pass it)."""
    rows = []
    for c in completed(candles, received_at if cutoff is None else cutoff, clock_uncertainty):
        row = dict(source="TOSS", symbol=symbol, interval="1m", event_at=c.timestamp, available_at=received_at,
                   collected_at=received_at, open_price=c.open_price, high_price=c.high_price, low_price=c.low_price,
                   close_price=c.close_price, volume=c.volume)
        turnover = getattr(c, "turnover", None)
        if turnover is not None:
            row["turnover"] = turnover
        rows.append(row)
    return rows


class TossScoutSource:
    """`MvpDataSource` whose reads are cache-only; see the module docstring."""
    cache_only = True                                            # GuardedSource: reads cost no network, so no per-read budget
    def __init__(self, fetchers: Fetchers, *, clock: Callable[[], datetime], clock_uncertainty: timedelta | None = None,
                 max_symbols: int = MAX_SYMBOLS, monotonic: Callable[[], float] = time.monotonic,
                 entry_interval: float = ENTRY_REFRESH_INTERVAL, watch_interval: float = WATCH_REFRESH_INTERVAL,
                 fence_window: FenceWindow | None = None):
        if type(max_symbols) is not int or not 1 <= max_symbols <= MAX_SYMBOLS:
            raise ValueError(f"max_symbols must be 1..{MAX_SYMBOLS} (the order-book adapter's own cap)")
        self._f, self._clock, self._mono = fetchers, clock, monotonic
        self.clock_uncertainty = clock_uncertainty               # None = undeclared -> Scout HOLD (no default is ever invented)
        self._k, self._entry_every, self._watch_every = max_symbols, entry_interval, watch_interval
        self._lock = threading.Lock()
        self._input: PipelineInput | None = None
        self._names: dict = {}
        self._prices: dict = {}                                   # symbol -> (stamp, Decimal)
        self._bars: dict = {}                                     # symbol -> (stamp, [LiveStockCandle-like])
        self._watch: dict = {}                                    # symbol -> (last monotonic ask, max bars wanted)
        self._busy = {"entry": False, "watch": False, "bars": False, "daily": False, "exitdaily": False}
        self._last = {"entry": None, "watch": None, "bars": None, "daily": None, "exitdaily": None}
        self._exit_ask: dict = {}                                 # held symbol -> last monotonic ask (swing exit data)
        self._exit_try: dict = {}                                 # held symbol -> monotonic time of its last fetch attempt
        self._exit_daily: dict = {}                               # held symbol -> (KST date, fetched_at, bars)
        self._pools: dict = {}
        self.refresh_failures = 0
        self._closed = False
        self._window = fence_window
        self._coverage: dict = {}                                 # symbol -> session_coverage of its latest accepted fetch
        self._universe: dict = {}
        self._quote: dict = {}                                    # symbol -> provenance of the stored price
        self._quote_detail: dict = {}                             # symbol -> provider timestamp / local receipt / age (kept apart)
        self._entry_excluded: dict = {}                           # symbol -> why it was kept out of the last entry input
        self._daily = None                                        # (KST date, fetched_at, DailyContext, notes, symbols) of the last build
        self._daily_try = None                                    # (KST date, symbols, attempt slot) already attempted
        self._markets: dict = {}                                  # symbol -> facts.market of the last entry input

    # ------------------------------------------------------------------ non-blocking reads (engine / event loop)
    def pipeline_input(self, now):
        self._kick("entry", self._entry_every, self.refresh_entry)
        with self._lock:
            data = self._input
        return data if data is not None and data.as_of <= now and now - data.as_of <= INPUT_MAX_AGE else None

    def daily_context(self, now, data=None):
        """FOLIO-BASELINE-06: with `data` (the pipeline input the caller is deciding on) the symbols and benchmark mapping that the cached
        context must match are taken from THAT input's own instrument facts, not from whatever input a concurrent refresh published
        last; without it the latest published input is used (as before).
        Cache-only. `DailyContext` for the symbols of the last entry input, or None. It must have been fetched on the SAME KST
        date as `now` (so every bar in it is a completed prior session), not from the future and not older than DAILY_MAX_AGE.
        Wakes the daily worker when something is missing; this method itself never does I/O."""
        if self._f.daily is None or self._f.index_daily is None or not isinstance(now, datetime) or now.utcoffset() is None:
            return None
        today = now.astimezone(KST).date()
        with self._lock:
            wanted = tuple(self._universe.get("evaluated", ()))
            hit, tried = self._daily, self._daily_try
            current = dict(self._markets)
        need = wanted
        if data is not None:
            current = {getattr(f, "symbol", None): getattr(f, "market", None) for f in getattr(data, "instruments", ())}
            need = tuple(s for s in current if s)
        have = (hit is not None and hit[0] == today and hit[1] <= now and now - hit[1] <= DAILY_MAX_AGE and set(need) <= set(hit[4])
                and all(hit[5].get(s) == current.get(s) for s in need))        # benchmark mapping must match the decision's own facts
        if wanted and not have and tried != (today, wanted, self._mono() // DAILY_REFRESH_INTERVAL):
            self._kick("daily", DAILY_REFRESH_INTERVAL, self.refresh_daily)
        return hit[2] if have else None

    def exit_daily(self, symbol, now):
        """Cache-only (never I/O here). Completed 1d bars (tuple of DailyBar) of a HELD symbol for a swing lot's trend rule, fetched on the
        SAME KST date as `now`, not from the future, not older than DAILY_MAX_AGE; otherwise None (and the exit-data worker is woken).
        The symbol need not be in the ranking: only symbols the PAPER engine asks about (held swing lots) are fetched, at most
        MAX_EXIT_SYMBOLS, one 1d page each. Benchmark/adjustment/calendar caveats are those of `paper_mvp_daily`."""
        if self._f.daily is None or not valid_symbol(symbol) or not isinstance(now, datetime) or now.utcoffset() is None:
            return None
        today = now.astimezone(KST).date()
        with self._lock:
            if symbol not in self._exit_ask and len(self._exit_ask) >= MAX_EXIT_SYMBOLS:
                del self._exit_ask[min(self._exit_ask, key=lambda k: self._exit_ask[k])]
            self._exit_ask[symbol] = self._mono()
            hit = self._exit_daily.get(symbol)
        have = hit is not None and hit[0] == today and hit[1] <= now and now - hit[1] <= DAILY_MAX_AGE
        if not have:
            self._kick("exitdaily", EXIT_REFRESH_INTERVAL, self.refresh_exit_daily)
        return hit[2] if have else None

    @property
    def supports_exit_daily(self) -> bool:
        """Honest capability: swing exit data exists only when a daily fetcher was supplied."""
        return self._f.daily is not None

    def price_fresh(self, symbol, now, price=None):
        """True only for a stored price that is locally young, whose provider timestamp was judged fresh when it arrived AND is still within
        the allowed provider age now (the provider-timestamp-less path and STALE/FUTURE/INVALID judgements are NOT fresh). When `price`
        is given it must be exactly the stored one (one snapshot under one lock). Exits that act without 1m bars need this."""
        with self._lock:
            hit, why, detail = self._prices.get(symbol), self._quote.get(symbol), self._quote_detail.get(symbol)
        if not (hit and hit[0] <= now and now - hit[0] <= PRICE_MAX_AGE and why == QUOTE_FRESH and detail):
            return False
        if price is not None and hit[1] != price:
            return False
        age, received = detail.get("provider_age_seconds"), detail.get("received_at")
        if age is None or not isinstance(received, datetime) or now < received:
            return False
        return timedelta(seconds=age) + (now - received) <= PROVIDER_PRICE_MAX_AGE + (
            self.clock_uncertainty if isinstance(self.clock_uncertainty, timedelta) else timedelta(0))

    def refresh_exit_daily(self):
        """One 1d page per asked-for held symbol (<= MAX_EXIT_SYMBOLS). A failed symbol only drops itself; a late or midnight-crossing
        result is discarded. Uses the same validation as the entry-side daily bars."""
        deadline = self._mono() + DAILY_DEADLINE
        now = self._mono()
        today = self._clock().astimezone(KST).date()
        with self._lock:
            # asked-for symbols still lacking today's bars and not tried within DAILY_REFRESH_INTERVAL; oldest attempt first
            wanted = [s for s, at in self._exit_ask.items() if now - at <= WATCH_TTL
                      and not (self._exit_daily.get(s) and self._exit_daily[s][0] == today
                               and self._clock() - self._exit_daily[s][1] <= DAILY_MAX_AGE)       # same validity rule as the read side
                      and now - self._exit_try.get(s, -DAILY_REFRESH_INTERVAL) >= DAILY_REFRESH_INTERVAL]
            symbols = tuple(sorted(wanted, key=lambda s: self._exit_try.get(s, -DAILY_REFRESH_INTERVAL))[:EXIT_FETCH_PER_RUN])
            for gone in [s for s in list(self._exit_try) + list(self._exit_daily) if s not in self._exit_ask]:   # evicted symbols leave no state
                self._exit_try.pop(gone, None)
                self._exit_daily.pop(gone, None)
        for symbol in symbols:
            if self._mono() > deadline:
                raise TimeoutError("exit daily refresh deadline")
            with self._lock:
                self._exit_try[symbol] = self._mono()                       # recorded right before the call, never for a skipped symbol
            started = self._clock()
            try:
                bars, why = daily.daily_bars(self._f.daily(symbol, daily.DAILY_COUNT), started)
            except Exception as exc:
                _log.warning("toss scout exit daily failed (%s)", type(exc).__name__)
                continue
            fetched = self._clock()
            if bars is None or self._mono() > deadline or fetched < started or fetched.astimezone(KST).date() != started.astimezone(KST).date():
                continue
            with self._lock:
                if not self._closed:
                    self._exit_daily[symbol] = (started.astimezone(KST).date(), fetched, bars)

    def price(self, symbol, now):
        self._touch(symbol, 0)
        with self._lock:
            hit = self._prices.get(symbol)
        return hit[1] if hit and hit[0] <= now and now - hit[0] <= PRICE_MAX_AGE else None

    def bars(self, symbol, now, count):
        self._touch(symbol, count)
        with self._lock:
            hit = self._bars.get(symbol)
        if not hit or hit[0] > now or now - hit[0] > BARS_MAX_AGE:
            return []
        return [b for b in hit[1] if b.timestamp + MINUTE <= now][-count:]

    def name(self, symbol):
        with self._lock:
            return self._names.get(symbol, symbol)

    def close(self):
        """Stop scheduling, drop queued work and forget every cache. A job already running cannot be interrupted, but it publishes
        nothing after this (checked under the lock) and its network calls are bounded by the deadlines."""
        with self._lock:
            self._closed = True
            pools = list(self._pools.values())
            self._input, self._names, self._prices, self._bars = None, {}, {}, {}
            self._watch, self._coverage, self._universe, self._quote = {}, {}, {}, {}
            self._quote_detail, self._entry_excluded = {}, {}
            self._daily, self._daily_try, self._markets = None, None, {}
            self._exit_ask, self._exit_daily, self._exit_try = {}, {}, {}
        for pool in pools:
            pool.shutdown(wait=False, cancel_futures=True)

    def quote_info(self, symbol):
        """(stamp, provenance) of the stored price. The stamp is when the request STARTED; /prices gives no provider timestamp
        through the adapter, so the quote's own age at the provider is unknown (the provenance label says so)."""
        with self._lock:
            hit, why = self._prices.get(symbol), self._quote.get(symbol)
        return (hit[0], why) if hit and why else None

    def quote_detail(self, symbol):
        """Provider timestamp, local request start, local receipt and provider age of the stored price (all separate; the
        provider timestamp's meaning is UNCONFIRMED). None when the quote has no provider timestamp source."""
        with self._lock:
            hit = self._quote_detail.get(symbol)
        return dict(hit) if hit else None

    def coverage_report(self) -> dict:
        """Honest scope: a top-by-trading-amount ranking sample, never "the whole market", plus per-symbol 1m session coverage."""
        with self._lock:
            d = self._daily
            daily_report = dict(available=d is not None, fetched_date=None if d is None else d[0].isoformat(),
                                notes=dict(d[3]) if d else {}, symbols=list(d[4]) if d else [],
                                adjustment=daily.ADJUSTMENT, daily_label_semantics=daily.LABEL_SEMANTICS,
                                trading_calendar="UNVERIFIED_PAST_DAYS", sector="UNSUPPORTED_NO_ENDPOINT",
                                same_time_volume="NEEDS_STORED_HISTORY_READER" if self._f.history_rows is None else "STORED_HISTORY",
                                data="REAL_PROVIDER_UNVERIFIED",
                                # BASELINE-06: the held-symbol 1d path (`exit_daily`) is verified with synthetic fetchers only; no real call was measured
                                swing_exit_daily="SYNTHETIC_VERIFIED_REAL_UNMEASURED" if self._f.daily is not None else "NO_DAILY_FETCHER")
            return dict(universe=dict(self._universe, market_wide=False, entry_excluded=dict(self._entry_excluded)),
                        coverage=dict(self._coverage), candle_label_semantics="UNCONFIRMED_START_OR_END", daily=daily_report)

    # ------------------------------------------------------------------ scheduling
    def _touch(self, symbol, count):
        if not valid_symbol(symbol):
            return
        with self._lock:
            if symbol not in self._watch and len(self._watch) >= MAX_WATCH:       # make room: drop the longest-unasked symbol
                del self._watch[min(self._watch, key=lambda k: self._watch[k][0])]
            self._watch[symbol] = (self._mono(), max(count, self._watch.get(symbol, (0, 0))[1]))
        self._kick("watch", self._watch_every, self.refresh_watch)       # prices: one request, never behind a candle call
        self._kick("bars", self._watch_every, self.refresh_bars)         # bars: slower, own worker

    def _kick(self, channel, every, job):
        with self._lock:
            now = self._mono()
            last = self._last[channel]
            if self._closed or self._busy[channel] or (last is not None and now - last < every):
                return
            if self._window is not None and not self._window.renew():
                return                                              # request budget used up: skip this refresh, the cache just ages out
            self._busy[channel] = True
            self._last[channel] = now
            pool = self._pools.get(channel)
            if pool is None:
                pool = self._pools[channel] = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"mvp-toss-{channel}")

        def run():
            try:
                job()
            except Exception as exc:                              # never leaks into the engine; stale cache just ages out
                self.refresh_failures += 1
                _log.warning("toss scout %s refresh failed (%s)", channel, type(exc).__name__)
            finally:
                with self._lock:
                    self._busy[channel] = False
        try:
            pool.submit(run)
        except RuntimeError:                                       # closed between the check and the submit
            with self._lock:
                self._busy[channel] = False

    # ------------------------------------------------------------------ background jobs (also callable directly in tests)
    def refresh_entry(self):
        deadline = self._mono() + ENTRY_DEADLINE

        def alive():
            if self._mono() > deadline:
                raise TimeoutError("entry refresh deadline")
        fetched = self._f.ranking()
        snapshot = snapshot_from_payload(fetched.payload, received_at=fetched.received_at, requested_count=100)
        raw_rows = tuple(fetched.payload[1]) if isinstance(fetched.payload, tuple) else ()
        symbols = []
        for row in sorted(snapshot.rows, key=lambda r: r.rank):
            if valid_symbol(row.symbol) and row.symbol not in symbols:
                symbols.append(row.symbol)
            if len(symbols) == self._k:
                break
        symbols = tuple(symbols)
        universe = dict(scope=UNIVERSE_SCOPE, ranking_type=RANKING_TYPE, volume_ranking=VOLUME_RANKING,
                        ranking_rows=len(snapshot.rows), evaluated=symbols, ranking_received_at=fetched.received_at)
        if not symbols:
            raise ValueError("no usable ranking symbols")
        alive()
        facts, _notes = self._f.facts(symbols, raw_rows, fetched.received_at)
        alive()
        count = self._session_bars(self._clock())
        rows, bars, coverage = [], {}, {}
        for symbol in symbols:
            alive()
            started = self._clock()
            try:
                got = self._f.candles(symbol, count)
            except Exception as exc:                              # this symbol simply has no candles -> Scout excludes it
                _log.warning("toss scout candles failed (%s)", type(exc).__name__)
                continue
            stamp = self._clock()
            rows.extend(candle_rows(symbol, got, stamp, self.clock_uncertainty, cutoff=started))
            bars[symbol] = (stamp, completed(got, started, self.clock_uncertainty))
            coverage[symbol] = session_coverage(got, started, self.clock_uncertainty)
        alive()
        try:
            books, _stopped = self._f.orderbooks(symbols)
        except Exception as exc:                                  # unfenced client, clock problem, ...: no books -> spread UNKNOWN
            _log.warning("toss scout order books failed (%s)", type(exc).__name__)
            books = []
        alive()
        prices, details = self._read_prices(symbols)
        names = {}
        for fact in facts:
            name = getattr(fact, "name", None)
            if isinstance(name, str) and name:
                names[fact.symbol] = name
        blocked = {}
        if self._f.quotes is not None:
            # NEW entries only: a candidate whose provider quote is not provably fresh is withheld from Scout (no bars, books or
            # facts -> it cannot PASS). Held lots keep their receipt-fresh price through `price()`; nothing here touches exits.
            blocked = {s: (details.get(s) or {}).get("provenance", "NO_QUOTE") for s in symbols
                       if (details.get(s) or {}).get("provenance") != QUOTE_FRESH}
            if blocked:
                rows = [r for r in rows if r["symbol"] not in blocked]
                books = [b for b in books if getattr(b, "symbol", None) not in blocked]
                facts = tuple(f for f in facts if getattr(f, "symbol", None) not in blocked)
        alive()                                                   # last check: a late refresh is dropped, not published
        as_of = self._clock()
        data = PipelineInput(as_of=as_of, snapshot=snapshot, candle_rows=tuple(rows), orderbooks=tuple(books),
                             instruments=tuple(facts), clock_uncertainty=self.clock_uncertainty,
                             collection_universe=None)
        with self._lock:                                          # publish everything together, only if the refresh finished in time
            if self._closed:
                return
            self._input = data
            self._universe, self._coverage = universe, {**self._coverage, **coverage}
            self._names.update(names)
            self._put_bars(bars)
            self._put_prices(prices, details)
            self._entry_excluded = blocked
            self._markets = {getattr(f, "symbol", None): getattr(f, "market", None) for f in facts}

    def refresh_daily(self):
        """<= 2 index + K stock one-page 1d GETs (K <= MAX_SYMBOLS) per attempt slot; stored-history reads (no API) when injected.
        A failed dataset only drops itself (reported in notes); a late or midnight-crossing build is discarded."""
        deadline = self._mono() + DAILY_DEADLINE
        with self._lock:
            symbols = tuple(self._universe.get("evaluated", ()))
            markets = dict(self._markets)
        if not symbols:
            return
        started = self._clock()
        today = started.astimezone(KST).date()
        with self._lock:
            self._daily_try = (today, symbols, self._mono() // DAILY_REFRESH_INTERVAL)
        need = sorted({markets.get(s) for s in symbols if markets.get(s) in daily.MARKETS})
        index_bars, stock_bars, history = {}, {}, {}
        for market in need:
            if self._mono() > deadline:
                raise TimeoutError("daily refresh deadline")
            try:
                index_bars[market] = daily.daily_bars(self._f.index_daily(market, daily.DAILY_COUNT), started)
            except Exception as exc:
                _log.warning("toss scout index daily failed (%s)", type(exc).__name__)
                index_bars[market] = (None, "FETCH_FAILED")
        for symbol in symbols:
            if self._mono() > deadline:
                raise TimeoutError("daily refresh deadline")
            if markets.get(symbol) in daily.MARKETS:           # no known KOSPI/KOSDAQ market = no benchmark: no call
                try:
                    stock_bars[symbol] = daily.daily_bars(self._f.daily(symbol, daily.DAILY_COUNT), started)
                except Exception as exc:
                    _log.warning("toss scout daily failed (%s)", type(exc).__name__)
                    stock_bars[symbol] = (None, "FETCH_FAILED")
            else:
                stock_bars[symbol] = (None, "MARKET_UNKNOWN")
            if self._f.history_rows is not None:
                try:
                    history[symbol] = daily.volume_history(self._f.history_rows(symbol, started), symbol, started)
                except Exception as exc:
                    _log.warning("toss scout history failed (%s)", type(exc).__name__)
                    history[symbol] = None
        ctx, notes = daily.build_context(stock_bars, index_bars, markets, history)
        fetched = self._clock()
        if self._mono() > deadline or fetched < started or fetched.astimezone(KST).date() != today:
            return
        with self._lock:
            if not self._closed:
                self._daily = (today, fetched, ctx, notes, symbols, markets)

    def _watched(self):
        now = self._mono()
        with self._lock:
            self._watch = {k: v for k, v in self._watch.items() if now - v[0] <= WATCH_TTL}
            return dict(self._watch)

    def refresh_watch(self):
        """Prices for held lots and current candidates: ONE request, on a worker that never waits for candles."""
        deadline = self._mono() + WATCH_DEADLINE
        wanted = self._watched()
        if not wanted:
            return
        prices, details = self._read_prices(tuple(wanted))
        if self._mono() > deadline:
            raise TimeoutError("watch refresh deadline")
        with self._lock:
            if not self._closed:
                self._put_prices(prices, details)

    def refresh_bars(self):
        """A short completed-bar window per watched symbol (the engine's exit signals need it)."""
        deadline = self._mono() + WATCH_DEADLINE
        for symbol, (_, count) in self._watched().items():
            if not count:
                continue
            if self._mono() > deadline:
                raise TimeoutError("bars refresh deadline")
            started = self._clock()
            try:
                got = self._f.recent_bars(symbol, min(max(count + 2, 5), MAX_BARS))
                stamp = self._clock()
                hit = {symbol: (stamp, completed(got, started, self.clock_uncertainty))}
            except Exception as exc:
                _log.warning("toss scout bars failed (%s)", type(exc).__name__)
                continue
            if self._mono() <= deadline:
                with self._lock:
                    if not self._closed:
                        self._put_bars(hit)

    def _put_prices(self, new, details=None):                      # caller holds the lock; never replace newer data with older
        for symbol, hit in new.items():
            if symbol not in self._prices or hit[0] >= self._prices[symbol][0]:
                self._prices[symbol] = hit
                detail = (details or {}).get(symbol)
                self._quote[symbol] = detail["provenance"] if detail else PRICE_PROVENANCE
                if detail:
                    self._quote_detail[symbol] = detail
                else:
                    self._quote_detail.pop(symbol, None)

    def _put_bars(self, new):
        for symbol, hit in new.items():
            if not hit[1]:                                         # an empty answer never replaces older usable bars (they age out)
                continue
            if symbol not in self._bars or hit[0] >= self._bars[symbol][0]:
                self._bars[symbol] = hit

    # ------------------------------------------------------------------ helpers
    def _read_prices(self, symbols) -> tuple:
        """(prices {symbol: (request-start stamp, Decimal)}, details {symbol: provider-vs-local timing}). The stamp that drives
        `price()` freshness stays the local request START; the provider's own timestamp is judged separately (details), never mixed in."""
        stamp = self._clock()                                      # request START: latency counts against the price's age
        mono_start = self._mono()                                  # provenance only: shows a wall-clock jump next to the receipt
        if self._f.quotes is None:
            try:
                got = self._f.prices(tuple(symbols))
            except Exception as exc:
                _log.warning("toss scout prices failed (%s)", type(exc).__name__)
                return {}, {}
            return {s: (stamp, p) for s, p in got.items()
                    if s in symbols and isinstance(p, Decimal) and p.is_finite() and p > 0}, {}
        try:
            got = self._f.quotes(tuple(symbols))
            received = self._clock()                               # RESPONSE COMPLETE: the only instant a provider time is compared to
            mono_elapsed = self._mono() - mono_start
        except Exception as exc:
            _log.warning("toss scout quotes failed (%s)", type(exc).__name__)
            return {}, {}
        prices, details = {}, {}
        for symbol, quote in got.items():
            if symbol not in symbols or not isinstance(quote, Quote) or not isinstance(quote.price, Decimal) \
                    or not quote.price.is_finite() or quote.price <= 0:
                continue
            if not isinstance(received, datetime) or received.utcoffset() is None or received < stamp:
                status, age = "LOCAL_CLOCK_INVALID", None
            else:
                status, age = judge_quote(quote, received, self.clock_uncertainty)
            prices[symbol] = (stamp, quote.price)
            details[symbol] = dict(provenance=status, provider_timestamp=quote.provider_ts, request_started=stamp,
                                   received_at=received, provider_age_seconds=age, provider_ts_meaning="UNCONFIRMED",
                                   monotonic_elapsed_seconds=mono_elapsed)
        return prices, details

    @staticmethod
    def _session_bars(now: datetime) -> int:
        local = now.astimezone(KST)
        elapsed = int((local - local.replace(hour=9, minute=0, second=0, microsecond=0)) // MINUTE)
        return max(5, min(SESSION_MINUTES + 1, elapsed + 2))


# ---------------------------------------------------------------------------------------------- explicit opt-in (default OFF)
OPT_IN_ENV = "FOLIO_MVP_TOSS_SCOUT"                              # must be "ENABLED" in ADDITION to FOLIO_MVP_SCOUT_SOURCE=ENABLED
CLOCK_UNCERTAINTY_ENV = "FOLIO_MVP_CLOCK_UNCERTAINTY_MS"         # operator-declared; no default
RENEWALS_ENV, WINDOW_REQUESTS_ENV = "FOLIO_MVP_SCOUT_RENEWALS_PER_MIN", "FOLIO_MVP_SCOUT_REQUESTS_PER_WINDOW"   # operator-declared; no default
_registered = False


def utc_clock() -> datetime:
    from datetime import timezone
    return datetime.now(timezone.utc)


def build_fenced_clients(client_factory: Callable[[], object], *, max_requests_per_window: int):
    """Two SEPARATE clients, each behind its hard fence: reads (token + stocks/candles/prices GET, official origin pinned, no
    redirects, sanitized errors) and order books (token + order book GET only). Returns (read, orderbook, [counter dicts]).
    The request ceiling is operator-declared (`max_requests_per_window`): the real provider quota is NOT known, so none is assumed.
    Constructing a client reads FOLIO's own settings but sends nothing."""
    from .day01_scout_source import OFFICIAL_TOSS_ORIGIN, TOKEN_PATH, guard_toss_client, guard_toss_orderbook_client
    if type(max_requests_per_window) is not int or max_requests_per_window < 3:
        raise ValueError("max_requests_per_window must be an int >= 3")
    read, book = client_factory(), client_factory()
    if read is book:
        raise ValueError("client_factory must return a new client each time")
    allow = tuple((path, "GET") for path in ("/api/v1/stocks", "/api/v1/candles", "/api/v1/prices") + INDEX_PATHS)
    read_counts = guard_toss_client(read, max_requests=max_requests_per_window, also_allow=allow, origins=(OFFICIAL_TOSS_ORIGIN,),
                                    path_caps={TOKEN_PATH: 2}, preflight=True, sanitize_errors=True)
    book_counts = guard_toss_orderbook_client(book, max_requests=min(max_requests_per_window, 6))
    return read, book, [read_counts, book_counts]


def activate_toss_scout(*, clock_uncertainty: timedelta, max_requests_per_window: int, max_renewals_per_minute: int,
                        client_factory: Callable[[], object] | None = None, clock: Callable[[], datetime] = utc_clock, **kw) -> None:
    """Explicit opt-in: registers a LAZY provider with `paper_mvp_source.register_provider`. Nothing is built or sent here; the clients
    are made when the API first resolves the source, and a request leaves only when the PAPER engine polls and the operator has also
    set FOLIO_MVP_SCOUT_SOURCE=ENABLED. The three numbers are required and have no default (the real quota is unknown)."""
    from . import paper_mvp_source
    if not isinstance(clock_uncertainty, timedelta) or not timedelta(0) < clock_uncertainty <= paper_mvp_source.MAX_CLOCK_UNCERTAINTY:
        raise ValueError("clock_uncertainty must be declared, > 0 and within the guard's maximum")
    FenceWindow([{"total": 0, "paths": {}}], max_renewals_per_minute=max_renewals_per_minute)       # validates the number now
    if type(max_requests_per_window) is not int or max_requests_per_window < 3:
        raise ValueError("max_requests_per_window must be an int >= 3")
    if client_factory is None:
        def client_factory():
            from .brokers.toss.client import TossClient
            return TossClient(live_trading_enabled=False)          # order endpoints are also outside both fences

    def factory():
        read, book, counters = build_fenced_clients(client_factory, max_requests_per_window=max_requests_per_window)
        window = FenceWindow(counters, max_renewals_per_minute=max_renewals_per_minute)
        return toss_provider_factory(read, book, clock, clock_uncertainty=clock_uncertainty, fence_window=window, **kw)()
    paper_mvp_source.register_provider(factory)


def register_from_environment(environ=None, **kw) -> bool:
    """Default OFF. Registers only when FOLIO_MVP_TOSS_SCOUT=ENABLED and the operator declared clock uncertainty (ms), the request
    ceiling per window and the renewals per minute; anything missing or invalid registers nothing. Idempotent. Never raises."""
    global _registered
    import os
    env = os.environ if environ is None else environ
    if _registered or env.get(OPT_IN_ENV) != "ENABLED":
        return False
    try:
        activate_toss_scout(clock_uncertainty=timedelta(milliseconds=int(env[CLOCK_UNCERTAINTY_ENV])),
                            max_requests_per_window=int(env[WINDOW_REQUESTS_ENV]),
                            max_renewals_per_minute=int(env[RENEWALS_ENV]), **kw)
    except (KeyError, ValueError, TypeError, ArithmeticError) as exc:     # ArithmeticError: huge ms value -> OverflowError
        _log.warning("toss scout opt-in ignored (%s)", type(exc).__name__)
        return False
    _registered = True
    return True
