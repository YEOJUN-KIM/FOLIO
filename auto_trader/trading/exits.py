"""Existing exits calculations, shared by execution strategies."""

from datetime import datetime, timedelta
from decimal import Decimal
from . import KST
from ..models import StrategySnapshot
from .strategies.base import ExitSignalContext


def exit_reason(self, symbol: str, price: Decimal) -> str | None:
    quantity = self.broker.strategy_quantity(symbol)
    if not quantity:
        return None
    average = self.broker.strategy_average(symbol)
    if average is None or average <= 0:
        return None
    return_rate = (self.broker.exit_proceeds(symbol, quantity, price) / (average * quantity) - 1) * 100
    if return_rate >= self.take_profit_rate:
        return f"익절률 {self.take_profit_rate}% 도달"
    if return_rate <= -self.stop_loss_rate:
        return f"손절률 {self.stop_loss_rate}% 도달"
    opened_at = self._position_opened_at.get(symbol)
    if opened_at and self._clock() - opened_at >= timedelta(days=self.max_holding_days):
        return f"최대 보유일 {self.max_holding_days}일 도달"
    return None


PEAK_SAVE_INTERVAL = 15.0      # seconds between attempts to persist a raised high-water mark of one lot (each save writes the account state)


def _track_peak(self, lot, price):
    """High-water mark of a tagged lot at a verified-fresh `price`: max(persisted mark in the lot context, in-memory mark, price). A raise is
    handed to the broker (atomic, monotonic, existing lot context) at most every PEAK_SAVE_INTERVAL seconds; a failed save keeps the
    in-memory mark and is retried later. The mark only ever feeds the trailing exit, never an order by itself."""
    import time as time_module
    stored = None
    try:
        raw = lot['context'].get('peak_price')
        stored = Decimal(str(raw)) if raw is not None else None
        if stored is not None and (not stored.is_finite() or stored <= 0):
            stored = None
    except Exception:
        stored = None
    known = [v for v in (stored, self._lot_peaks.get(lot['id']), price) if v is not None]
    peak = max(known)
    self._lot_peaks[lot['id']] = peak
    if stored is None or peak > stored:
        last = self._peak_saved_at.get(lot['id'])
        if last is None or time_module.monotonic() - last >= PEAK_SAVE_INTERVAL:
            self._peak_saved_at[lot['id']] = time_module.monotonic()
            try:
                self.broker.raise_lot_peak(lot['id'], peak)
            except Exception:
                import logging
                logging.getLogger('auto_trader.strategy').warning('Could not persist the trailing high-water mark; kept in memory', exc_info=True)
    return peak


def manage_exits(self, candles):
    exited = set()
    now = self._clock()
    lots = self.broker.managed_lots()
    live = {lot['id'] for lot in lots}
    for gone in [key for key in self._lot_peaks if key not in live]:
        del self._lot_peaks[gone]
        self._peak_saved_at.pop(gone, None)
    for lot in lots:
        symbol, context = lot['symbol'], lot['context']
        tagged = bool(context.get('strategy_kind'))        # BASELINE-05: only lots the MVP tagged at entry; every other lot is untouched
        if tagged and symbol not in self._fresh_prices:
            continue      # BASELINE-06: a tagged lot is judged ONLY on this poll's verified-fresh price (also its forced stop/take): no price, no exit, no fill
        if candles is not None and symbol not in candles and not tagged:
            continue
        local = now.astimezone(KST)
        if local.weekday() >= 5 or not self._parse_time(context.get('trading_start', '09:00')) <= local.time().replace(tzinfo=None) <= self._parse_time(context.get('trading_end', '18:00')):
            continue
        price = self.market.quote(symbol).price
        basis = Decimal(lot['average_price']) * lot['quantity']
        if basis <= 0:
            continue
        rate = (self.broker.exit_proceeds(symbol, lot['quantity'], price) / basis - 1) * 100
        reason = None
        if rate >= Decimal(context.get('take_profit_rate', str(self.take_profit_rate))):
            reason = '익절률 도달'
        elif rate <= -Decimal(context.get('stop_loss_rate', str(self.stop_loss_rate))):
            reason = '손절률 도달'
        elif now - datetime.fromisoformat(lot['opened_at']) >= timedelta(days=int(context.get('max_holding_days', self.max_holding_days))):
            reason = '최대 보유일 도달'
        elif tagged:
            # The forced protections above stay first. A tagged lot then follows ITS strategy's exit rules instead of the 1m
            # moving-average cross (a 1-minute cross is not a reason to leave a swing lot). Missing data skips only that rule.
            from ..paper_mvp_exits import strategy_exit
            peak = _track_peak(self, lot, price)
            daily = None
            if context.get('strategy_kind') == 'SWING' and self.exit_data is not None:
                try:
                    daily = self.exit_data(symbol, now)
                except Exception:
                    daily = None
            if symbol in self._fresh_prices:
                try:
                    reason = strategy_exit(lot, price, now, bars=(candles or {}).get(symbol), daily_bars=daily, peak=peak,
                                           session_close=self.trusted_session_close(now))
                except Exception:                      # one bad input must not stop the other lots' monitoring; forced protections remain
                    reason = None
        elif candles is not None:
            closes = [bar.close_price for bar in candles[symbol]]
            short, long = int(context.get('short_period', self.short_period)), int(context.get('long_period', self.long_period))
            reason = self.strategy.generate_exit_signal(ExitSignalContext(closes, short, long))
        if reason:
            sold = self._sell(symbol, f"{context.get('strategy_name') or '현재 전략'} · {reason}", lot_id=lot['id'])
            closes = [bar.close_price for bar in candles[symbol]] if candles is not None and symbol in candles else []
            short = int(context.get('short_period', self.short_period))
            long = int(context.get('long_period', self.long_period))
            short_average = sum(closes[-short:], Decimal(0)) / short if len(closes) >= short else None
            long_average = sum(closes[-long:], Decimal(0)) / long if len(closes) >= long else None
            snapshot = StrategySnapshot(
                symbol=symbol,
                name=self.market.quote(symbol).name,
                price=price,
                collected_prices=len(closes),
                data_at=candles[symbol][-1].timestamp if closes else None,
                short_average=short_average,
                long_average=long_average,
                trend=(
                    "ABOVE" if short_average is not None and long_average is not None
                    and short_average > long_average else "BELOW"
                ),
                decision=f"{context.get('strategy_name') or '현재 전략'} · {reason}",
            )
            self._record_ml_decision(
                snapshot,
                "SELL_FILLED" if sold else "SELL_BLOCKED",
                metadata={"lot_id": lot["id"], "return_rate": str(rate)},
            )
            exited.add(symbol)
        if symbol not in self.target_symbols:
            self._snapshots[symbol] = StrategySnapshot(symbol=symbol, name=self.market.quote(symbol).name,
                price=price, collected_prices=0, data_at=candles[symbol][-1].timestamp if candles and symbol in candles else None,
                decision=f"청산 감시 · {context.get('strategy_name') or '현재 전략'}")
    return exited
