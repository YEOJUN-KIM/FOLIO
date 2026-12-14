"""시세 수집, 전략 신호, 주문 실행과 기록을 조립하는 자동매매 워커."""

import asyncio
import logging
import time as time_module
from collections import deque
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Callable
from uuid import uuid4
from ..ml.candidate_pipeline import capture_before, capture_after
from . import KST
from .. import single_instance
from .strategies.base import SignalContext, TradingStrategy
from .strategies.moving_average import MovingAverageStrategy
from .sizing import buy_quantity
from .exits import exit_reason, manage_exits

from ..models import (
    OrderRequest,
    OrderSide,
    SignalEvent,
    StrategySnapshot,
    StrategyStatus,
)
from ..paper import EmergencyLatchError, PaperBroker
from ..simulator import MarketSimulator
from ..paper_feed import PaperPriceFeed
from ..toss import TossApiError


class TradingEngine:
    def __init__(
        self,
        market: MarketSimulator,
        broker: PaperBroker,
        *,
        interval_seconds: int = 2,
        short_period: int = 5,
        long_period: int = 20,
        order_quantity: int = 1,
        take_profit_rate: Decimal = Decimal("5"),
        stop_loss_rate: Decimal = Decimal("3"),
        max_holding_days: int = 20,
        trading_start: str = "09:00",
        trading_end: str = "15:20",
        cooldown_minutes: int = 30,
        clock: Callable[[], datetime] | None = None,
        price_feed: PaperPriceFeed | None = None,
        decision_recorder: Callable[[dict], None] | None = None,
        candidate_recorder: Callable[[dict], None] | None = None,
        market_hours_provider: Callable[[datetime], dict] | None = None,
        strategy: TradingStrategy | None = None,
        candidate_provider: Callable[[datetime], list[str]] | None = None,
    ) -> None:
        # PAPER-MVP-01: when set, entries are limited to the symbols it returns for each poll. An empty
        # list means "no new entries" (never "all market symbols"); holdings keep their exit monitoring.
        self.candidate_provider = candidate_provider
        # FOLIO-BASELINE-05 (all None for every non-MVP run, which then behaves exactly as before). Set by the PAPER-MVP controller per run:
        #   entry_tagger(symbol) -> dict (tag, maybe empty) | None (= strategy not confirmed: do NOT buy)
        #   entry_limiter(symbol) -> Decimal room left in that strategy's own limit | None (no separate limit)
        #   exit_data(symbol, now) -> optional daily bars for a tagged swing lot's trend rule
        self.entry_tagger = None
        self.entry_limiter = None
        self.exit_data = None
        self._lot_peaks: dict = {}      # lot id -> highest fresh price seen while monitored (mirrors the lot context's persisted `peak_price`)
        self._peak_saved_at: dict = {}  # lot id -> time.monotonic() of the last attempt to persist its mark (rate limit)
        self._fresh_prices: set = set() # symbols that got a valid current price in the latest poll
        self.candidate_message = ''
        # PAPER-SAFETY-01: legacy strategies count buys AND sells against the daily order limit; the MVP counts buys only
        # (a sell is a required exit and must never use up, or be blocked by, the buy allowance).
        self.count_sells_in_daily_limit = True
        self.start_block = None  # a reason why no new run may start (e.g. shared parameters could not be restored)
        self.run_release = None  # optional callable run once when the run loop ends (restores shared settings)
        self.strategy = strategy if strategy is not None else MovingAverageStrategy()
        self.market = market
        self.broker = broker
        self.interval_seconds = interval_seconds
        self.short_period = short_period
        self.long_period = long_period
        self.order_quantity = order_quantity
        self.sizing_mode = "QUANTITY"
        self.order_amount = Decimal("100000")
        self.take_profit_rate = Decimal(take_profit_rate)
        self.stop_loss_rate = Decimal(stop_loss_rate)
        self.max_holding_days = max_holding_days
        self.trading_start = self._parse_time(trading_start)
        self.trading_end = self._parse_time(trading_end)
        self.cooldown_minutes = cooldown_minutes
        self._clock = clock or (lambda: datetime.now().astimezone())
        self.price_feed = price_feed
        self.market_hours_provider = market_hours_provider
        self._market_status = {}
        self._market_checked_at = None
        self.decision_recorder = decision_recorder
        self.candidate_recorder = candidate_recorder
        self._candidate_engine_id = str(uuid4())
        self._candidate_invocation_sequence = 0  # Unlike tick_count, never reset by configure/start.
        self.last_data_at = None
        self.last_decision_at = None
        self.data_message = "시세 수신 대기"
        self._last_bar_at = {}
        self._entry_armed = set()
        self._above_count = {}
        self._realized_profit = Decimal(0)
        self._trading_costs = Decimal(0)
        self._completed_trades = 0
        self._winning_trades = 0
        self._peak_profit = Decimal(0)
        self._max_drawdown = Decimal(0)
        self.daily_order_limit = 0
        self._daily_orders = {}
        self.running = False
        self.emergency_stopped = False
        self.tick_count = 0
        self._task: asyncio.Task[None] | None = None
        self._history = {
            stock.symbol: deque(maxlen=long_period) for stock in market.stocks()
        }
        self._previous_trend: dict[str, str] = {}
        self._snapshots: dict[str, StrategySnapshot] = {}
        self._signals: list[SignalEvent] = []
        self.target_symbols: list[str] = []
        self.strategy_id = None
        self.strategy_name = None
        self._position_opened_at: dict[str, datetime] = {}
        self._last_order_at: dict[str, datetime] = {}
        self._last_buy_block_reason: dict[str, str] = {}
        self._strategy_baseline_value = Decimal("0")
        self._strategy_cash_flow = Decimal("0")
        self._strategy_buy_amount = Decimal("0")

    @staticmethod
    def _parse_time(value: str) -> time:
        return datetime.strptime(value, "%H:%M").time()

    def _record_ml_decision(
        self,
        snapshot: StrategySnapshot,
        action: str,
        *,
        previous_trend: str | None = None,
        metadata: dict | None = None,
    ) -> None:
        if self.decision_recorder is None:
            return
        try:
            decision_at = self._clock()
            account = self.broker.account()
            self.decision_recorder(
                {
                    "run_id": self.broker.run_id,
                    "account_id": self.broker.account_id,
                    "account_name": self.broker.account_name,
                    "strategy_id": self.strategy_id,
                    "strategy_name": self.strategy_name,
                    "data_source": "TOSS" if self.price_feed else "SIMULATED",
                    "symbol": snapshot.symbol,
                    "candle_event_at": snapshot.data_at,
                    "decision_at": decision_at,
                    "available_at": decision_at,
                    "action": action,
                    "reason": snapshot.decision,
                    "price": snapshot.price,
                    "short_average": snapshot.short_average,
                    "long_average": snapshot.long_average,
                    "trend": snapshot.trend,
                    "previous_trend": previous_trend,
                    "history_count": snapshot.collected_prices,
                    "entry_armed": snapshot.symbol in self._entry_armed,
                    "confirmation_count": self._above_count.get(snapshot.symbol, 0),
                    "strategy_quantity": self.broker.strategy_quantity(snapshot.symbol),
                    "cash": account.cash,
                    "total_asset": account.total_asset,
                    "metadata": {
                        "tick_count": self.tick_count,
                        "short_period": self.short_period,
                        "long_period": self.long_period,
                        "sizing_mode": self.sizing_mode,
                        **(metadata or {}),
                    },
                }
            )
        except Exception:
            logging.getLogger("auto_trader.strategy").exception(
                "Could not enqueue ML strategy decision for %s", snapshot.symbol
            )

    PARAMETER_FIELDS = ("interval_seconds", "short_period", "long_period", "order_quantity", "target_symbols",
                        "take_profit_rate", "stop_loss_rate", "max_holding_days", "trading_start", "trading_end",
                        "cooldown_minutes", "daily_order_limit", "sizing_mode", "order_amount", "strategy_id", "strategy_name")

    def capture_parameters(self) -> dict:
        """Everything configure() sets that a later run depends on, plus the context new lots are stamped with."""
        snapshot = {name: (list(value) if isinstance(value, list) else value)
                    for name in self.PARAMETER_FIELDS for value in [getattr(self, name)]}
        snapshot["_context"] = self.broker.strategy_context()
        return snapshot

    def restore_parameters(self, snapshot: dict) -> None:
        """Put captured parameters back WITHOUT touching storage (no baseline reset, cooldowns and counters stay): it cannot
        fail half-way on a database error, and it validates before assigning anything."""
        if self.running:
            raise ValueError("자동매매가 실행 중에는 설정을 복원할 수 없습니다.")
        missing = [name for name in (*self.PARAMETER_FIELDS, "_context") if name not in snapshot]
        if missing:
            raise ValueError(f"복원할 설정이 불완전합니다: {missing}")
        for name in self.PARAMETER_FIELDS:
            setattr(self, name, list(snapshot[name]) if isinstance(snapshot[name], list) else snapshot[name])
        self.broker.set_strategy_context(snapshot["_context"])
        self._history = {stock.symbol: deque(maxlen=self.long_period) for stock in self.market.stocks()}
        self._previous_trend.clear()
        self._snapshots.clear()

    async def start(self) -> bool:
        if self.running or self.start_block:
            return False
        if not single_instance.allowed():          # ownership of the database was lost: never start (fail closed)
            return False
        if self.broker.emergency_active():       # PAPER-SAFETY-EMERGENCY-01: only an explicit reset clears the latch, never a start
            self.emergency_stopped = True
            return False
        self.emergency_stopped = False
        self.running = True
        self.tick_count = 0
        for history in self._history.values():
            history.clear()
        self._previous_trend.clear()
        self._snapshots.clear()
        self._last_bar_at.clear()
        self._entry_armed.clear()
        self._above_count.clear()
        self.broker._journal({"event": "STRATEGY_START", "run_id": self.broker.run_id,
                              "created_at": self._clock().isoformat(), "symbols": self.target_symbols})
        self._task = asyncio.create_task(self._run())
        return True

    async def stop(self, *, emergency: bool = False) -> bool:
        was_running = self.running
        self.running = False
        latch_error = None
        if emergency:
            # Latch BEFORE cancelling: from here on the broker refuses every automatic order (same lock as submit).
            self.emergency_stopped = True
            try:
                self.broker.latch_emergency(self._clock())
            except EmergencyLatchError as exc:
                latch_error = exc                # still stop below, then report the failure
        # An ordinary stop never downgrades an emergency stop; only an explicit reset does.
        self.emergency_stopped = self.emergency_stopped or self.broker.emergency_active()
        task = self._task
        if task and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._task is task:
            self._task = None
        if not self.running:
            self._release_run()       # a task cancelled before its first iteration never reaches its own `finally`
        if was_running:
            try:
                self.broker._journal({"event": "STRATEGY_STOP", "run_id": self.broker.run_id,
                                      "created_at": self._clock().isoformat(),
                                      "emergency": emergency, "ticks": self.tick_count})
            except OSError:
                logging.getLogger("auto_trader.strategy").exception("Could not write paper strategy stop event")
        if latch_error is not None:
            raise latch_error
        return was_running

    def _release_run(self) -> None:
        release, self.run_release = self.run_release, None
        if release is not None:
            try:
                release()
            except Exception:
                logging.getLogger("auto_trader.strategy").exception("Could not restore shared settings after the run")
                self.start_block = "실행 종료 후 공유 설정을 복원하지 못해 새 자동매매를 시작할 수 없습니다."


    async def _run(self) -> None:
        try:
            while self.running:
                if not single_instance.allowed():  # fenced: no further automatic orders
                    self.running = False
                    self.data_message = "DB 단일 실행 권한을 잃어 자동매매를 중지했습니다. 서버를 재시작하세요."
                    break
                if self.price_feed:
                    await self.poll_market()
                else:
                    self.step()
                await asyncio.sleep(self.interval_seconds)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.data_message = "실행 오류로 중지됨: 서버 로그와 주문 기록을 확인하세요."
            logging.getLogger("auto_trader.strategy").exception("Paper strategy stopped")
        finally:
            # A newer start() may already own the engine while this (cancelled) task unwinds: leave its state alone.
            superseded = self._task is not None and self._task is not asyncio.current_task()
            if not superseded:
                self.running = False
                self.candidate_provider = None  # PAPER-MVP binding lasts one run; legacy strategy runs are unaffected
            if not superseded:
                self._release_run()

    async def poll_market(self) -> None:
        self._fresh_prices = set()         # only symbols priced in THIS poll count as fresh (BASELINE-05 price-only exits)
        if self.market_hours_provider:
            try:
                self._market_status = await asyncio.to_thread(self.market_hours_provider, self._clock())
            except Exception:
                self._market_status = {'state': 'unknown'}
            self._market_checked_at = self._clock()
        if not self._within_hours():
            self.data_message = {
                'MARKET_UNKNOWN': '거래 시간 확인 대기 · 확인 전에는 판단과 주문을 대기합니다.',
                'HOLIDAY': '휴장일 대기 · 다음 거래일에 자동 확인합니다.',
                'MARKET_CLOSED': '거래 시간 대기 · 단일가 구간에는 모의 체결하지 않습니다.',
                'WEEKEND': '주말 대기 · 다음 거래일에 자동 확인합니다.',
            }.get(self._operating_state(), '운영 시간 외 대기 · 실제 시세 기반 모의매매')
            return
        now = self._clock()
        if self.candidate_provider is not None:
            try:
                self.target_symbols = list(dict.fromkeys(self.candidate_provider(now)))
            except Exception:
                logging.getLogger("auto_trader.strategy").exception("Candidate provider failed; no new entries")
                self.target_symbols = []
        fallback = [] if self.candidate_provider is not None else [stock.symbol for stock in self.market.stocks()]
        symbols = list(dict.fromkeys((self.target_symbols or fallback) + [lot["symbol"] for lot in self.broker.managed_lots()]))
        if not symbols:
            self.data_message = self.candidate_message or "신규 후보 없음 · 현금 유지"
            self.last_decision_at = self._clock()
            await self._refresh_valuation_only(now)
            return
        valuation_symbols = [p.symbol for p in self.broker.account().positions]
        try:
            prices, candles = await asyncio.to_thread(
                self.price_feed.read, symbols, valuation_symbols, max([self.long_period] + [int(lot["context"].get("long_period", self.long_period)) + 1 for lot in self.broker.managed_lots()]), now)
        except TossApiError as exc:
            self.data_message = ("API 요청 한도 대기: 다음 시세 조회에서 자동으로 다시 시도합니다."
                                 if exc.status_code == 429 else "시세 오류·지연 또는 휴장: 신규 판단과 체결을 대기합니다.")
            logging.getLogger("auto_trader.strategy").warning("Paper market data unavailable: %s", exc)
            return
        except Exception:
            self.data_message = "시세 오류·지연 또는 휴장: 신규 판단과 체결을 대기합니다."
            logging.getLogger("auto_trader.strategy").warning("Paper market data unavailable", exc_info=True)
            return
        # Slow chart loading must not age execution prices: the live feed reads
        # current prices last. Other feeds retain the whole-request deadline.
        prices_requested_at = getattr(self.price_feed, "prices_requested_at", None)
        if not isinstance(prices_requested_at, datetime):
            prices_requested_at = now
        if not self._within_hours() or self._clock() - prices_requested_at > timedelta(seconds=30):
            self.data_message = "시세 조회 지연 또는 운영 종료: 다음 시세를 기다립니다."
            return
        self._fresh_prices = {symbol for symbol, price in prices.items() if price.is_finite() and price > 0}
        provider_fresh = getattr(self.price_feed, "fresh", None)      # a feed that judges its own prices: only those count as fresh for exits
        if isinstance(provider_fresh, (set, frozenset)):
            self._fresh_prices &= provider_fresh
        for symbol, price in prices.items():
            if self.market.has_symbol(symbol) and price.is_finite() and price > 0:
                stock = next(s for s in self.market.stocks() if s.symbol == symbol)
                self.market.upsert_stock(stock, price)
        if prices or candles:
            self.last_data_at = self._clock()
        self.data_message = "실제 현재가 · 완료된 1분봉 · 모의 체결"
        unavailable = getattr(self.price_feed, "unavailable", {})
        if not isinstance(unavailable, dict):
            unavailable = {}
        if unavailable:
            stocks = {stock.symbol: stock.name for stock in self.market.stocks()}
            reasons = " / ".join(f"{stocks.get(symbol, symbol)}: {reason}" for symbol, reason in unavailable.items())
            self.data_message = f"{len(candles)}/{len(symbols)}종목 판단 가능 · 대기 {reasons}"
            for symbol, reason in unavailable.items():
                self._snapshots[symbol] = StrategySnapshot(
                    symbol=symbol, name=stocks.get(symbol, symbol),
                    price=self.market.quote(symbol).price, collected_prices=0, decision=f"시세 대기 · {reason}")
        if not candles:
            if not unavailable:
                self.data_message = "완료된 1분봉 대기 · 신규 판단과 체결을 기다립니다."
            # BASELINE-05: strategy-tagged lots have price-only exits (same-day flat, volatility stop) that must not wait for 1m bars.
            if any(lot["context"].get("strategy_kind") and lot["symbol"] in self._fresh_prices for lot in self.broker.managed_lots()):
                self.step(candles={})
            return
        self.step(candles=candles)

    async def _refresh_valuation_only(self, now) -> None:
        """No candidate and no managed lot: nothing may be judged or ordered, but held (unmanaged) positions must still be
        valued from a fresh, valid quote. Reads only the held symbols (never all stocks); on any failure the old price stays."""
        held = [p.symbol for p in self.broker.account().positions]
        if not held or self.price_feed is None:
            return
        try:
            prices, _ = await asyncio.to_thread(self.price_feed.read, [], held, self.long_period, now)
        except Exception:
            logging.getLogger("auto_trader.strategy").warning("Paper valuation prices unavailable", exc_info=True)
            return
        requested_at = getattr(self.price_feed, "prices_requested_at", None)
        if not isinstance(requested_at, datetime):
            requested_at = now
        if not self._within_hours() or self._clock() - requested_at > timedelta(seconds=30):
            return
        for symbol, price in prices.items():
            if symbol in held and self.market.has_symbol(symbol) and price.is_finite() and price > 0:
                stock = next(s for s in self.market.stocks() if s.symbol == symbol)
                self.market.upsert_stock(stock, price)
        if prices:
            self.last_data_at = self._clock()

    def step(self, *, candles=None) -> None:
        if self.price_feed is not None and candles is None:
            raise ValueError("실제 시세 모드에는 최신 봉 데이터가 필요합니다.")
        if self.market_hours_provider and not self._within_hours():
            return
        self.tick_count += 1
        self._candidate_invocation_sequence += 1
        exited = self._manage_exits(candles)
        quotes = ([self.market.quote(symbol, move=candles is None) for symbol in self.target_symbols]
                  if self.target_symbols or self.candidate_provider is not None
                  else self.market.quotes(move=candles is None))
        for quote in quotes:
            if candles is not None and quote.symbol not in candles:
                continue
            history = self._history.setdefault(quote.symbol, deque(maxlen=self.long_period))
            new_bar = True
            previous_bar = self._last_bar_at.get(quote.symbol)
            state_reset = False
            if candles is None:
                history.append(quote.price)
            else:
                bars = candles[quote.symbol]
                previous_bar = self._last_bar_at.get(quote.symbol)
                new_bar = bool(bars) and (previous_bar is None or bars[-1].timestamp > previous_bar)
                if new_bar:
                    if previous_bar and bars[-1].timestamp - previous_bar > timedelta(minutes=2):
                        state_reset = True
                        self._previous_trend.pop(quote.symbol, None)
                        self._above_count.pop(quote.symbol, None)
                        self._entry_armed.discard(quote.symbol)
                    history.clear()
                    history.extend(bar.close_price for bar in bars[-self.long_period:])
                    self._last_bar_at[quote.symbol] = bars[-1].timestamp
            stock = next(item for item in self.market.stocks() if item.symbol == quote.symbol)

            if quote.symbol in exited:
                capture_after(self, capture_before(self, quote, history, new_bar=new_bar,
                              previous_bar=previous_bar, state_reset=state_reset, skip_reason="EXIT_SUPPRESSION"))
                continue

            if len(history) < self.long_period:
                capture_after(self, capture_before(self, quote, history, new_bar=new_bar,
                              previous_bar=previous_bar, state_reset=state_reset, skip_reason="INSUFFICIENT_HISTORY"))
                self._snapshots[quote.symbol] = StrategySnapshot(
                    symbol=quote.symbol,
                    name=stock.name,
                    price=quote.price,
                    collected_prices=len(history),
                    data_at=self._last_bar_at.get(quote.symbol),
                    decision=f"가격 수집 중 {len(history)}/{self.long_period}",
                )
                if new_bar:
                    self._record_ml_decision(
                        self._snapshots[quote.symbol], "DATA_WAIT"
                    )
                continue

            previous_trend = self._previous_trend.get(quote.symbol)
            candidate_before = capture_before(self, quote, history, new_bar=new_bar,
                                              previous_bar=previous_bar, state_reset=state_reset)
            signal = self.strategy.generate_signal(SignalContext(
                history=history, price=quote.price,
                short_period=self.short_period, long_period=self.long_period,
                previous_trend=previous_trend,
                entry_armed=quote.symbol in self._entry_armed,
                confirmation_count=self._above_count.get(quote.symbol, 0),
                new_bar=new_bar,
                position_quantity=lambda: self.broker.strategy_quantity(quote.symbol),
            ))
            candidate_key = capture_after(self, candidate_before, signal)
            self._snapshots[quote.symbol] = StrategySnapshot(
                symbol=quote.symbol,
                name=stock.name,
                price=quote.price,
                collected_prices=len(history),
                data_at=self._last_bar_at.get(quote.symbol),
                short_average=signal.short_average,
                long_average=signal.long_average,
                trend=signal.trend,
                decision=signal.decision,
            )
            if not new_bar:
                continue
            if signal.entry_armed:
                self._entry_armed.add(quote.symbol)
            else:
                self._entry_armed.discard(quote.symbol)
            self._above_count[quote.symbol] = signal.confirmation_count
            action = "WAIT"
            if signal.action == "BUY":
                if self._buy(quote.symbol, quote.price, reason=signal.reason):
                    self._entry_armed.discard(quote.symbol)
                    self._snapshots[quote.symbol].decision = "매수 체결 · 청산 조건 감시"
                    action = "BUY_FILLED"
                else:
                    self._snapshots[quote.symbol].decision = "매수 조건 충족 · " + self._last_buy_block_reason.get(quote.symbol, "주문 제한/잔액 확인")
                    action = "BUY_BLOCKED"
            elif signal.action == "SELL":
                self._sell(quote.symbol, signal.reason)

            self._record_ml_decision(
                self._snapshots[quote.symbol],
                action,
                previous_trend=previous_trend,
                metadata={"rising": signal.rising, **({"candidate_key": candidate_key} if candidate_key else {})},
            )
            self._previous_trend[quote.symbol] = signal.trend
        self._update_drawdown()
        self.last_decision_at = self._clock()

    def _buy_quantity(self, symbol: str) -> int:
        return buy_quantity(self, symbol)

    def _entry_block_reason(self, symbol: str) -> str | None:
        """Explain the smallest eligible buy using the broker's actual cost rules."""
        from decimal import ROUND_DOWN, ROUND_UP
        if not self._within_hours():
            return "전략 운영 시간 밖입니다."
        now = self._clock()
        last = self._last_order_at.get(symbol)
        if last:
            remaining = last + timedelta(minutes=self.cooldown_minutes) - now
            if remaining.total_seconds() > 0:
                minutes = max(1, int((remaining.total_seconds() + 59) // 60))
                return f"재매수 대기 · 약 {minutes}분 남음"
        today = now.astimezone(KST).date()
        if (not self.broker.ignore_daily_order_limit and self.daily_order_limit > 0
                and self._daily_orders.get(today, 0) >= self.daily_order_limit):
            return f"전략 하루 주문 한도 {self.daily_order_limit}회에 도달했습니다."
        quantity = self.order_quantity if self.sizing_mode == "QUANTITY" else 1
        price = self.market.quote(symbol).price * (1 + self.broker.slippage_rate)
        amount = price * quantity
        fee = (amount * self.broker.fee_rate).quantize(Decimal('1'), rounding=ROUND_DOWN)
        required = amount + fee
        cost_text = f"{required.quantize(Decimal('1'), rounding=ROUND_UP):,}원"
        if self.sizing_mode == "AMOUNT" and required > self.order_amount:
            return f"1주 예상 매수 비용 {cost_text}이 매수 예산 {self.order_amount:,.0f}원을 초과합니다."
        if required > self.broker.cash_balance():
            return f"{quantity}주 예상 매수 비용 {cost_text}에 비해 주문 가능 현금이 부족합니다."
        if self.broker.risk_manager:
            return self.broker.risk_manager.check_buy(symbol=symbol, amount=amount, fee=fee,
                ignore_min_cash_ratio=self.broker.ignore_min_cash_ratio,
                ignore_daily_order_limit=self.broker.ignore_daily_order_limit)
        return None

    def _buy(self, symbol: str, price: Decimal, *,
             reason: str = "상향 교차 후 2봉 확인 · 가격 추세 확인") -> bool:
        self._last_buy_block_reason.pop(symbol, None)
        if self.broker.emergency_active():
            self._last_buy_block_reason[symbol] = "긴급정지 상태입니다."
            return False
        if not self._can_order(symbol):
            self._last_buy_block_reason[symbol] = self._entry_block_reason(symbol) or "주문 가능 시간을 확인하세요."
            return False
        today = self._clock().astimezone(KST).date()
        if (not self.broker.ignore_daily_order_limit and self.daily_order_limit > 0
                and self._daily_orders.get(today, 0) >= self.daily_order_limit):
            self._last_buy_block_reason[symbol] = f"전략 하루 주문 한도 {self.daily_order_limit}회에 도달했습니다."
            return False
        tag, extra = None, {}
        if self.entry_tagger is not None:                # PAPER-MVP run: a new entry needs a confirmed strategy tag and no existing holding
            tag = self.entry_tagger(symbol)
            if tag is None:
                self._last_buy_block_reason[symbol] = "전략 판단이 확정되지 않아(또는 오래되어) 신규 매수하지 않습니다."
                return False
            tag = dict(tag)
            valid_for = tag.pop("_valid_for", None)        # seconds the decision stays valid (see PaperMvp._tag_for)
            extra = dict(lot_tag=tag or None, exclusive_entry=True)
            if valid_for is not None:
                extra["entry_deadline"] = time_module.monotonic() + max(0.0, float(valid_for))
        quantity = self._buy_quantity(symbol)
        if quantity >= 1 and self.entry_limiter is not None:
            room = self.entry_limiter(symbol)
            if room is not None:                          # the strategy's own share of the operating amount
                unit = self.market.quote(symbol).price * (1 + self.broker.slippage_rate) * (1 + self.broker.fee_rate)
                quantity = min(quantity, int(room / unit)) if room > 0 and unit > 0 else 0
                if quantity < 1:
                    self._last_buy_block_reason[symbol] = "해당 전략의 배정 한도를 모두 사용했습니다."
                    return False
        if quantity < 1:
            self._last_buy_block_reason[symbol] = self._entry_block_reason(symbol) or "매수 가능한 수량이 없습니다."
            return False
        self._record_signal(symbol, OrderSide.BUY, reason)
        before = self.broker.strategy_quantity(symbol)
        order = self.broker.submit(OrderRequest(symbol=symbol, side=OrderSide.BUY, quantity=quantity),
                                   source="STRATEGY", reason=reason, acquired_at=self._clock(), **extra)
        if order.status.value == "FILLED":
            now = self._clock()
            cash_change = -(order.price * order.quantity + order.fee)
            self._strategy_cash_flow += cash_change
            self._strategy_buy_amount = max(self._strategy_buy_amount,
                                            -self._strategy_cash_flow)
            self._trading_costs += order.fee + order.tax + order.slippage
            self._daily_orders[today] = self._daily_orders.get(today, 0) + 1
            self._last_order_at[symbol] = now
            if before == 0:
                self._position_opened_at[symbol] = now
            return True
        self._last_buy_block_reason[symbol] = order.message
        return False

    def _sell(self, symbol: str, reason: str, *, lot_id=None) -> bool:
        if self.broker.emergency_active() or not self._within_hours():
            return False
        if lot_id is None:
            tagged = [lot for lot in self.broker.managed_lots() if lot["symbol"] == symbol and lot["context"].get("strategy_kind")]
            if tagged:                                   # BASELINE-05: a generic sell signal never closes lots that follow their own strategy exits
                plain = [lot for lot in self.broker.managed_lots() if lot["symbol"] == symbol and not lot["context"].get("strategy_kind")]
                return any([self._sell(symbol, reason, lot_id=lot["id"]) for lot in plain])
        quantity = next((lot["quantity"] for lot in self.broker.managed_lots() if lot["id"] == lot_id), 0) if lot_id else self.broker.strategy_quantity(symbol)
        if not quantity:
            return False
        self._record_signal(symbol, OrderSide.SELL, reason)
        trade_profit = Decimal(0)
        filled_any = False
        # 요청 모델의 1회 1,000주 범위 안에서 관리 보유분 전체를 청산한다.
        while quantity:
            order = self.broker.submit(OrderRequest(symbol=symbol, side=OrderSide.SELL, quantity=min(quantity, 1000)),
                                       source="STRATEGY", reason=reason, lot_id=lot_id)
            if order.status.value != "FILLED":
                break
            filled_any = True
            self._strategy_cash_flow += order.price * order.quantity - order.fee - order.tax
            self._trading_costs += order.fee + order.tax + order.slippage
            self._realized_profit += order.realized_profit or Decimal(0)
            trade_profit += order.realized_profit or Decimal(0)
            today = self._clock().astimezone(KST).date()
            if self.count_sells_in_daily_limit:
                self._daily_orders[today] = self._daily_orders.get(today, 0) + 1
            self._last_order_at[symbol] = self._clock()
            quantity = next((lot["quantity"] for lot in self.broker.managed_lots() if lot["id"] == lot_id), 0) if lot_id else self.broker.strategy_quantity(symbol)
            if not quantity:
                self._position_opened_at.pop(symbol, None)
                self._completed_trades += 1
                self._winning_trades += int(trade_profit > 0)
        return filled_any

    def _can_order(self, symbol: str) -> bool:
        now = self._clock()
        if not self._within_hours():
            return False
        last_order = self._last_order_at.get(symbol)
        return not last_order or now - last_order >= timedelta(minutes=self.cooldown_minutes)

    def _within_hours(self) -> bool:
        return self._operating_state() == 'OPEN'

    def trusted_session_close(self, now: datetime | None = None) -> datetime | None:
        """FOLIO-BASELINE-06: today's actual session end from the EXISTING market-hours contract, or None when it cannot be trusted. It
        applies exactly the checks `_operating_state` applies (status young, same KST calendar date, not a holiday, state open, parseable
        aware open/close with open < close) and is further capped by this engine's own `trading_end`. None also when there is no
        market-hours provider at all (then the engine's own fixed hours are the only contract)."""
        if not self.market_hours_provider:
            return None
        now = (now or self._clock()).astimezone(KST)
        saved, checked = self._market_status, self._market_checked_at
        if (not isinstance(saved, dict) or not checked or not timedelta(0) <= now - checked < timedelta(seconds=90)
                or saved.get('calendar_date') != now.date().isoformat() or saved.get('holiday') or saved.get('state') != 'open'):
            return None
        try:
            start, end = datetime.fromisoformat(saved['opens_at']), datetime.fromisoformat(saved['closes_at'])
        except (KeyError, TypeError, ValueError):
            return None
        if start.utcoffset() is None or end.utcoffset() is None or not start < end or end.astimezone(KST).date() != now.date():
            return None
        own_end = now.replace(hour=self.trading_end.hour, minute=self.trading_end.minute, second=0, microsecond=0)
        return min(end.astimezone(KST), own_end)

    def _operating_state(self) -> str:
        now = self._clock().astimezone(KST)
        if self.market_hours_provider:
            saved = self._market_status
            if (not self._market_checked_at or not timedelta(0) <= now - self._market_checked_at < timedelta(seconds=90)
                    or saved.get('calendar_date') != now.date().isoformat() or saved.get('state') == 'unknown'):
                return 'MARKET_UNKNOWN'
            if saved.get('holiday'):
                return 'WEEKEND' if now.weekday() >= 5 else 'HOLIDAY'
            if saved.get('state') != 'open':
                return 'MARKET_CLOSED'
            try:
                start = datetime.fromisoformat(saved['opens_at'])
                end = datetime.fromisoformat(saved['closes_at'])
                if not start <= now < end:
                    return 'MARKET_CLOSED'
            except (KeyError, TypeError, ValueError):
                return 'MARKET_UNKNOWN'
        elif now.weekday() >= 5:
            return 'WEEKEND'
        return 'OPEN' if self.trading_start <= now.time().replace(tzinfo=None) <= self.trading_end else 'OUTSIDE_HOURS'

    def _exit_reason(self, symbol: str, price: Decimal) -> str | None:
        return exit_reason(self, symbol, price)

    def _management_context(self):
        return dict(strategy_id=self.strategy_id, strategy_name=self.strategy_name, adopted_at=self._clock().isoformat(),
                    short_period=self.short_period, long_period=self.long_period,
                    take_profit_rate=str(self.take_profit_rate), stop_loss_rate=str(self.stop_loss_rate),
                    max_holding_days=self.max_holding_days,
                    trading_start=self.trading_start.strftime('%H:%M'), trading_end=self.trading_end.strftime('%H:%M'))

    def _manage_exits(self, candles):
        return manage_exits(self, candles)

    def set_management_scope(self, scope):
        if self.running:
            raise ValueError('자동매매를 일시정지한 뒤 관리 범위를 변경하세요.')
        self.reset_performance_baseline(scope=scope)
        self._snapshots.clear()
        self.last_data_at = None
        self.last_decision_at = None
        self.data_message = '관리 범위 적용 완료 · 시작하면 시세를 조회합니다.'

    def _record_signal(self, symbol: str, side: OrderSide, reason: str) -> None:
        self._signals.append(
            SignalEvent(
                symbol=symbol,
                side=side,
                reason=reason,
                created_at=datetime.now().astimezone(),
            )
        )
        self._signals = self._signals[-20:]

    def reset_performance_baseline(self, *, scope=None) -> None:
        self._strategy_baseline_value = self.broker.begin_strategy(self.target_symbols, context=self._management_context(), scope=scope)
        self._strategy_cash_flow = Decimal("0")
        self._strategy_buy_amount = Decimal("0")
        self._realized_profit = Decimal(0)
        self._trading_costs = Decimal(0)
        self._completed_trades = self._winning_trades = 0
        self._peak_profit = self._max_drawdown = Decimal(0)
        self._position_opened_at = {s: self._clock() for s in self.target_symbols if self.broker.strategy_quantity(s)}
        self._last_order_at.clear()
        self._last_buy_block_reason.clear()
        self._signals.clear()
        self._last_bar_at.clear()
        self._entry_armed.clear()
        self._above_count.clear()

    def configure(self, *, interval_seconds: int, short_period: int, long_period: int,
                  order_quantity: int, target_symbol: str | None = None,
                  target_symbols: list[str] | None = None,
                  take_profit_rate: Decimal | None = None,
                  stop_loss_rate: Decimal | None = None,
                  max_holding_days: int | None = None,
                  trading_start: str | None = None,
                  trading_end: str | None = None,
                  cooldown_minutes: int | None = None,
                  daily_order_limit: int = 0, sizing_mode: str = "QUANTITY",
                  order_amount: Decimal = Decimal("100000"), strategy_id=None, strategy_name=None) -> None:
        if self.running:
            raise ValueError("자동매매를 중지한 뒤 전략을 변경하세요.")
        if short_period >= long_period:
            raise ValueError("단기 이동평균은 장기 이동평균보다 작아야 합니다.")
        if not 1 <= order_quantity <= 1000:
            raise ValueError("1회 주문 수량은 1~1,000주입니다. 하루 주문 횟수 한도와는 별개입니다.")
        self.interval_seconds = interval_seconds
        self.short_period = short_period
        self.long_period = long_period
        self.order_quantity = order_quantity
        if sizing_mode not in {"QUANTITY", "AMOUNT"} or not Decimal(order_amount).is_finite() or Decimal(order_amount) <= 0:
            raise ValueError("매수 방식과 1회 매수 금액을 확인하세요.")
        self.sizing_mode = sizing_mode
        self.order_amount = Decimal(order_amount)
        self.daily_order_limit = daily_order_limit
        if take_profit_rate is not None:
            self.take_profit_rate = Decimal(take_profit_rate)
        if stop_loss_rate is not None:
            self.stop_loss_rate = Decimal(stop_loss_rate)
        if max_holding_days is not None:
            self.max_holding_days = max_holding_days
        if trading_start is not None:
            self.trading_start = self._parse_time(trading_start)
        if trading_end is not None:
            self.trading_end = self._parse_time(trading_end)
        if self.trading_start >= self.trading_end:
            raise ValueError("운영 종료 시간은 시작 시간보다 늦어야 합니다.")
        if cooldown_minutes is not None:
            self.cooldown_minutes = cooldown_minutes
        self.strategy_id, self.strategy_name = strategy_id, strategy_name
        self.target_symbols = list(dict.fromkeys(target_symbols or ([target_symbol] if target_symbol else [])))
        self._history = {stock.symbol: deque(maxlen=long_period) for stock in self.market.stocks()}
        self._previous_trend.clear()
        self._snapshots.clear()
        self.last_data_at = None
        self.last_decision_at = None
        self.data_message = "전략 적용 완료 · 시작하면 새 종목의 시세를 조회합니다."
        now = self._clock()
        self._position_opened_at = {
            symbol: now for symbol in self.target_symbols if self.broker.holding_quantity(symbol) > 0
        }
        self._last_order_at.clear()
        self.reset_performance_baseline()
        self.broker._journal({"event": "STRATEGY_SETTINGS", "run_id": self.broker.run_id,
                              "symbols": self.target_symbols, "short_period": short_period,
                              "long_period": long_period, "bar_interval": "1m", "order_quantity": order_quantity,
                              "sizing_mode": self.sizing_mode, "order_amount": str(self.order_amount),
                              "cooldown_minutes": self.cooldown_minutes, "daily_order_limit": self.daily_order_limit,
                              "take_profit_rate": str(self.take_profit_rate), "stop_loss_rate": str(self.stop_loss_rate),
                              "fee_rate": str(self.broker.fee_rate), "sell_tax_rate": str(self.broker.sell_tax_rate),
                              "slippage_rate": str(self.broker.slippage_rate)})
        self.tick_count = 0

    def status(self) -> StrategyStatus:
        snapshots = []
        now = self._clock()
        for snapshot in self._snapshots.values():
            reason = None
            if (self.running and self._within_hours() and snapshot.data_at
                    and timedelta(0) <= now - snapshot.data_at <= timedelta(minutes=3)
                    and not snapshot.decision.startswith('시세 대기')
                    and not self.broker.strategy_quantity(snapshot.symbol)
                    and not any(lot['symbol'] == snapshot.symbol for lot in self.broker.managed_lots())):
                reason = self._entry_block_reason(snapshot.symbol)
            snapshots.append(snapshot.model_copy(update={'entry_block_reason': reason}))
        current_strategy_value = self.broker.strategy_value()
        strategy_profit = current_strategy_value + self._strategy_cash_flow - self._strategy_baseline_value - self.broker._management_external_flow
        strategy_basis = self._strategy_baseline_value + self._strategy_buy_amount + self.broker._management_external_flow
        return StrategyStatus(
            running=self.running,
            emergency_stopped=self.emergency_stopped or self.broker.emergency_active(),
            tick_count=self.tick_count,
            interval_seconds=self.interval_seconds,
            short_period=self.short_period,
            long_period=self.long_period,
            order_quantity=self.order_quantity, sizing_mode=self.sizing_mode, order_amount=self.order_amount,
            strategy_basis_amount=strategy_basis,
            strategy_profit=strategy_profit,
            strategy_return_percent=(strategy_profit / strategy_basis * 100 if strategy_basis else None),
            data_source="TOSS" if self.price_feed else "SIMULATED",
            last_data_at=self.last_data_at, data_message=self.data_message,
            last_decision_at=self.last_decision_at, checked_at=now,
            operating_state=self._operating_state(),
            market_next_open_at=self._market_status.get('next_open_at'),
            realized_profit=self._realized_profit, trading_costs=self._trading_costs,
            completed_trades=self._completed_trades, winning_trades=self._winning_trades,
            max_drawdown_percent=self._max_drawdown, run_id=self.broker.run_id,
            snapshots=snapshots,
            recent_signals=list(reversed(self._signals[-20:])),
        )

    def _update_drawdown(self) -> None:
        profit = self.broker.strategy_value() + self._strategy_cash_flow - self._strategy_baseline_value - self.broker._management_external_flow
        self._peak_profit = max(self._peak_profit, profit)
        basis = self._strategy_baseline_value + self._strategy_buy_amount + self.broker._management_external_flow
        if basis + self._peak_profit > 0:
            self._max_drawdown = max(self._max_drawdown, (self._peak_profit - profit) / (basis + self._peak_profit) * 100)
