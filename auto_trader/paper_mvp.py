"""PAPER-MVP-01: connects the DAY-01 Scout pipeline to the existing PAPER engine.

Glue only. Scout decides WHICH symbols may receive a new entry; the existing `TradingEngine` still decides
entry/exit signals, sizing, costs and fills, and `PaperBroker` + `RiskManager` still enforce every limit.
Nothing here can place a real order: the controller only accepts a `PaperBroker`, this module imports no
broker/LIVE order code (checked by a test), and market data comes from an injected `MvpDataSource`.

PAPER-SIMPLIFY-01: the only user-set limit is the automatic operating amount (`budget`, KRW). It lives in memory on the
risk manager (`AutoLimits`) only while a run is active, is measured against automatic holdings, and never limits manual
orders; the persistent risk settings are never read or written. Engine parameters are restored when the run ends.
The former per-symbol / holdings / daily-buy / daily-loss settings are on branch archive/folio-legacy-risk-settings.

Fail-closed rules (each tested): no data source, stale data, undeclared clock uncertainty, a Scout HOLD or a
provider error all mean "no new entries". Held lots keep their own exit rules; they are never rewritten by a
settings change. Stopping the engine stops BOTH new entries and exit monitoring (existing engine behaviour,
see docs/technical/PAPER_SAFETY_01_STOP_BEHAVIOR.md); status says so explicitly.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_DOWN
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from . import day01_scout as sc
from . import paper_mvp_allocation as alloc
from . import paper_mvp_exits as exits
from . import paper_mvp_signals as strat
from .day01_scout_link import portfolio_limits_for
from .day01_scout_pipeline import PROCEED, run_scout_pipeline
from .ml.day01 import Config as Day01Config
from .models import Stock
from . import strategy_contract
from .paper import EmergencyLatchError, PaperBroker
from .risk import AutoLimits
from .trading import KST

STALE_AFTER = timedelta(seconds=90)
MAX_DECISIONS, MAX_EQUITY = 200, 1500

# PAPER-SIMPLIFY-02: exit rules are FOLIO's own strategy parameters, not user input and not investment limits. Every new
# automatic buy gets these values; lots already held keep the values stored with them (context), and exit decisions
# are unchanged. Defaults = the former "균형형" exit values. Previously saved user values for these are no longer read.
DEFAULT_EXIT = dict(stop_pct=5, take_pct=10, max_days=20)
# The same values as a shared strategy contract (LEARN-01B). `_activate` reads exit / order-limit from it, so PAPER, backtest
# and learning can be compared by contract id. Values unchanged; backtest's 4/2/3 stays a different, explicit profile.
# Scope: 10/5/20 are the engine defaults for NEW automatic entries and for lots without stored exit context. Baseline v1 is an
# explicit opt-in (FOLIO_MVP_SIGNALS=BASELINE_V1, read at start); lots it tagged keep the exit values stored with them, and those
# tagged lots take precedence over this contract. daily_order_limit=0 only means "the engine adds no order-count limit": the real
# ceiling is the operating amount (auto limits) and PAPER's own risk checks, never this field.
PAPER_CONTRACT = strategy_contract.from_paper_default_exit(DEFAULT_EXIT)
# Scout/DAY-01 require positive limits. These stand for "no separate limit": the operating amount is the only one.
NO_SEPARATE_LIMIT_POSITIONS, NO_SEPARATE_LIMIT_ORDERS = 1000, 1_000_000


class MvpError(ValueError):
    """A request the user can fix (HTTP 422 in the API)."""


class MvpConflict(MvpError):
    """The request is valid but not allowed in the current state (HTTP 409 in the API)."""


class MvpSettings(BaseModel):
    """The only user-set value: the automatic operating amount (KRW). Removed inputs (sectors, stop/take %, max days)
    are rejected by the API (extra=forbid) so they can no longer be changed from outside."""
    model_config = ConfigDict(extra="forbid")
    budget: int = Field(ge=0)


def default_settings(total: Decimal) -> MvpSettings:
    return MvpSettings(budget=int(total / 2))


@dataclass(frozen=True)
class PipelineInput:
    """Everything the Scout pipeline needs for one decision at `as_of` (data that exists at `as_of`)."""
    as_of: datetime
    snapshot: object                    # day01_scout.RankingSnapshot
    candle_rows: tuple
    orderbooks: tuple
    instruments: tuple
    clock_uncertainty: timedelta | None  # None = not declared -> Scout HOLD
    collection_universe: tuple | None = None


class MvpDataSource(Protocol):
    def pipeline_input(self, now: datetime) -> PipelineInput | None: ...
    def bars(self, symbol: str, now: datetime, count: int) -> list: ...   # completed 1m bars (.timestamp/.close_price/.volume)
    def price(self, symbol: str, now: datetime) -> Decimal | None: ...
    def name(self, symbol: str) -> str: ...


class SourceFeed:
    """Engine `price_feed` adapter over an `MvpDataSource` (same contract as `PaperPriceFeed`)."""

    def __init__(self, source: MvpDataSource, clock):
        self.source, self._clock = source, clock
        self.prices_requested_at = None
        self.unavailable = {}
        self.fresh = set()       # symbols whose price the SOURCE itself calls fresh (None-judging sources: all priced symbols)
        self.client = None

    def read(self, symbols, valuation_symbols, period, now):
        self.prices_requested_at = None
        prices, candles, self.unavailable, self.fresh = {}, {}, {}, set()
        judge = getattr(self.source, "price_fresh", None)
        for symbol in dict.fromkeys(list(symbols) + list(valuation_symbols)):
            price = self.source.price(symbol, now)
            if price is None or not price.is_finite() or price <= 0:
                if symbol in symbols:
                    self.unavailable[symbol] = f"{symbol}: 유효한 현재가가 없습니다."
                continue
            prices[symbol] = price
            if not callable(judge) or judge(symbol, now, price) is not False:
                self.fresh.add(symbol)
            if symbol not in symbols:
                continue
            bars = [b for b in self.source.bars(symbol, now, period) if b.timestamp + timedelta(minutes=1) <= now]
            bars.sort(key=lambda b: b.timestamp)
            if not bars or now - bars[-1].timestamp > timedelta(minutes=3):
                self.unavailable[symbol] = f"{symbol}: 최신 완료 봉이 없습니다."
            elif not any(b.volume > 0 for b in bars[-3:]):
                self.unavailable[symbol] = f"{symbol}: 최근 거래량이 없어 체결을 대기합니다."
            else:
                candles[symbol] = bars[-period:]
        self.prices_requested_at = self._clock()
        return prices, candles


def _honest_message(message: str, synthetic: bool) -> str:
    """The engine's status text is shared with the legacy live-price PAPER flow, where "실제 현재가" is true. With the fictional
    synthetic source (isolated verification only) the same text would wrongly claim real prices, so the MVP status relabels it."""
    if not synthetic:
        return message
    return (message.replace("실제 현재가", "합성(가상) 현재가").replace("실제 시세 기반", "합성(가상) 시세 기반")
            .replace("실제 시세", "합성(가상) 시세"))


class PaperMvp:
    allocation = None          # FOLIO-AUTONOMY-02 experiment (class default: off)
    last_allocation = None
    signal_params = None       # FOLIO-STRATEGY-BASELINE-V1 (class default: off)
    _entry_symbols = None      # FOLIO-BASELINE-04: per-strategy entry pool of the latest allocation (None = Scout-passed symbols)
    _entry_tags = None         # FOLIO-BASELINE-05: {tags, caps, as_of} of the latest allocation (None = no strategy decision this poll)
    swing_execution = False    # FOLIO-BASELINE-05: explicit opt-in (FOLIO_MVP_SWING_EXECUTION=ENABLED), read at start

    def __init__(self, broker: PaperBroker, engine, *, source: MvpDataSource | None = None, clock=None, bind=True,
                 vwap_mode: str = "exact"):
        if type(broker) is not PaperBroker:           # LIVE or any other broker is refused outright
            raise TypeError("PAPER-MVP accepts only a PaperBroker")
        self.broker, self.engine, self.source = broker, engine, source
        self._clock = clock or engine._clock
        self.last_pipeline = None
        self.vwap_mode = "exact"
        self.set_vwap_mode(vwap_mode)
        self.lock = asyncio.Lock()                    # serialises settings/start/stop requests
        self.start_guard = None                       # optional () -> str | None, a reason to refuse starting
        self._legacy = None                           # shared engine/risk settings saved while MVP settings are active
        if bind:
            self.bind()

    def set_vwap_mode(self, mode: str):
        """FOLIO-SCOUT-06: 'exact' (default; needs turnover, otherwise Scout holds) or an explicit 'typical_approximation'
        (typical price (H+L+C)/3 weighted by volume; an APPROXIMATION, never to be read or compared as exact VWAP)."""
        if mode not in ("exact", "typical_approximation"):
            raise ValueError("vwap_mode must be 'exact' or 'typical_approximation'")
        self.vwap_mode = mode

    def bind(self):
        """Route this engine's entries through Scout. The engine drops the binding itself when its loop ends, so the
        existing (non-MVP) PAPER strategy flow is unaffected once the MVP run stops."""
        self.engine.candidate_provider = self._candidates
        self.engine.entry_tagger, self.engine.entry_limiter, self.engine.exit_data = self._tag_for, self._entry_room, self._exit_data
        if self.source is not None:
            self.engine.price_feed = SourceFeed(self.source, self._clock)

    # ------------------------------------------------------------------ settings
    def settings(self) -> MvpSettings:
        saved = self.broker.mvp_state().get("settings")
        # Saved records from before PAPER-SIMPLIFY-02 may carry the removed keys; only the operating amount is read.
        if saved and isinstance(saved.get("budget"), int):
            return MvpSettings(budget=saved["budget"])
        return default_settings(self.broker.account().total_asset)

    def _check_budget(self, s: MvpSettings) -> Decimal:
        """Saving/starting needs a budget that fits the account. Reporting settings that were valid when saved never fails."""
        total = self.broker.account().total_asset
        if s.budget < 1:
            raise MvpError("자동매매 운용 금액은 1원 이상이어야 합니다.")
        if Decimal(s.budget) > total:
            raise MvpError(f"자동매매 운용 금액은 모의 총자산 {total:,.0f}원 이하여야 합니다.")
        return total

    def auto_limits(self, s: MvpSettings | None = None) -> AutoLimits:
        """The automatic run's operating amount. Held only in memory by the risk manager while a run is active; manual orders never see it."""
        return AutoLimits(max_total_investment=Decimal((s or self.settings()).budget))

    def day01_config(self, s: MvpSettings | None = None) -> Day01Config:
        s = s or self.settings()
        total = self._check_budget(s)
        budget = Decimal(s.budget)
        return Day01Config(
            execution="research_estimated_open", vwap_mode=self.vwap_mode, sizing="AFFORDABLE_UP_TO_CAP", order_quantity=1000,
            initial_cash=total, fee_rate=self.broker.fee_rate, sell_tax_rate=self.broker.sell_tax_rate,
            slippage_rate=self.broker.slippage_rate, max_order_amount=budget, max_symbol_amount=budget,
            max_total_investment=budget, max_positions=NO_SEPARATE_LIMIT_POSITIONS, min_cash_ratio=Decimal(0),
            daily_loss_limit=total, daily_order_limit=NO_SEPARATE_LIMIT_ORDERS)

    def apply(self, s: MvpSettings, *, activate: bool = True) -> MvpSettings:
        """Validate and save the settings. With `activate` (start-of-run) they also become the automatic run's limits and
        engine parameters; the settings page saves with activate=False. Saved settings never touch the persistent risk
        settings (which serve LIVE previews) and never limit manual orders. Existing lots keep the
        exit rules they were bought with (stored per lot); only future buys use the new values."""
        if self.engine.running:
            raise MvpConflict("자동매매를 일시정지한 뒤 설정을 변경하세요.")
        self._check_budget(s)                         # validation only
        self.broker.update_mvp(settings=s.model_dump(mode="json"))   # replaces the whole record: removed keys are not kept
        if activate:
            self._activate(s)
        return s

    # ---- run-scoped engine parameters (in memory only; restored when the run ends)
    def _capture_legacy(self) -> dict:
        e = self.engine
        return dict(engine=e.capture_parameters(), price_feed=e.price_feed, count_sells=e.count_sells_in_daily_limit)

    def _activate(self, s: MvpSettings):
        eng = self.engine
        limits = self.auto_limits(s)
        if self._legacy is None:
            self._legacy = self._capture_legacy()
        cooldowns = dict(eng._last_order_at)           # configure() clears them; a restart must not bypass the cooldown
        try:
            eng.configure(interval_seconds=eng.interval_seconds, short_period=eng.short_period, long_period=eng.long_period,
                          order_quantity=eng.order_quantity, target_symbols=[], sizing_mode="AMOUNT", order_amount=limits.max_total_investment,
                          **strategy_contract.engine_kwargs(PAPER_CONTRACT), strategy_name="PAPER-MVP Scout")
            eng._last_order_at.update(cooldowns)
            eng.count_sells_in_daily_limit = False
            self.broker.risk_manager.auto_limits = limits
            eng.run_release = self._release
        except Exception:
            self._release()
            raise
        self._log("CONTROL", "투자 설정 적용", f"자동매매 운용 금액 {s.budget:,}원 · 자동매매에만 적용(수동 주문 제외) · 신규 매수부터 적용(기존 보유분 청산 기준 유지)")

    def _release(self):
        """End of an automatic run: drop its limits and put the engine's pre-MVP parameters back (idempotent, in memory only).
        If that fails the engine is BLOCKED: no new automatic run (MVP or legacy) may start until a retry succeeds, and
        the snapshot is kept untouched for that retry. Manual PAPER orders are not affected."""
        legacy, eng, log = self._legacy, self.engine, logging.getLogger("auto_trader.paper_mvp")
        if eng.running:
            return
        self.broker.risk_manager.auto_limits = None    # limits exist only while a run is active
        if legacy is not None:
            try:
                eng.restore_parameters(legacy["engine"])
            except Exception:
                log.exception("Could not restore the engine parameters; new automatic runs stay blocked")
                eng.start_block = "엔진 설정 복구가 끝나지 않아 새 자동매매를 시작할 수 없습니다. 다시 시작하면 복구를 재시도합니다."
                try:
                    self._log("CONTROL", "설정 복구 실패", eng.start_block)
                except Exception:
                    log.exception("Could not record the restore failure")
                return
            self._legacy = None
            eng.price_feed, eng.count_sells_in_daily_limit = legacy["price_feed"], legacy["count_sells"]
            eng.candidate_provider, eng.candidate_message, eng.run_release = None, "", None
            eng.entry_tagger, eng.entry_limiter, eng.exit_data = None, None, None
        eng.start_block = None

    def _ensure_startable(self):
        """Retry a pending restore first; refuse while the engine is still blocked."""
        if self.engine.start_block or self._legacy is not None:
            self._release()
        if self.engine.start_block:
            raise MvpConflict(self.engine.start_block)

    def limit_legacy_run(self):
        """The existing /strategy/start flow is also automatic trading: it runs under the same in-memory limits (the saved or
        default MVP settings) instead of the persistent risk settings. Call under the paper lock, right before engine.start()."""
        if self.engine.running:
            raise MvpConflict("이미 자동매매가 실행 중입니다.")
        self._ensure_startable()
        self.broker.risk_manager.auto_limits = self.auto_limits()
        self.engine.run_release = self._release        # clears the limits when that run ends

    def _mine(self) -> bool:
        return bool(self.engine.running and self.engine.candidate_provider == self._candidates)

    # ------------------------------------------------------------------ control
    async def start(self):
        if self.broker.emergency_active():          # checked first, also for a duplicate click on a latched account
            raise MvpConflict("긴급정지 상태입니다. 긴급정지를 먼저 해제한 뒤, 별도로 시작하세요.")
        if self.engine.running:
            if self._mine():
                return False                   # duplicate click: already running
            raise MvpConflict("다른 PAPER 전략이 실행 중입니다. 해당 전략을 정지한 뒤 시작하세요.")
        if self.engine._task is not None and not self.engine._task.done():
            raise MvpConflict("이전 실행이 아직 정리 중입니다. 잠시 후 다시 시작하세요.")
        reason = self.start_guard() if self.start_guard else None
        if reason:
            raise MvpConflict(reason)
        self._ensure_startable()
        if self.broker.management_scope != "AUTO":
            raise MvpConflict("관리 범위에 수동 보유분이 포함되어 있어 시작할 수 없습니다. 관리 범위를 '자동매매 보유분'으로 바꾸세요.")
        try:
            self.allocation = alloc.from_environment()   # off unless the operator declared the whole experiment
            self.signal_params = strat.from_environment() # off unless FOLIO_MVP_SIGNALS=BASELINE_V1 (only meaningful with allocation)
            self.last_allocation, self._entry_tags = None, None   # never show a previous run's decision as the current one
            self.swing_execution = exits.swing_enabled()  # off unless FOLIO_MVP_SWING_EXECUTION=ENABLED (and the exit-data hook exists)
            self.apply(self.settings(), activate=True)   # always run with explicitly validated, applied settings
            self._record_equity(force=True)
            self._log("CONTROL", "자동매매 시작", "신규 후보 탐색과 보유분 청산 감시를 시작합니다. 실제 주문은 없습니다.")
            self.bind()
            return await self.engine.start()
        except BaseException:
            self._release()
            raise

    async def stop(self, *, emergency=False):
        if self.engine.running and not self._mine() and not emergency:
            raise MvpConflict("MVP가 시작한 실행이 아닙니다. 해당 PAPER 전략 화면에서 정지하세요.")
        failure = None
        try:
            stopped = await self.engine.stop(emergency=emergency)
        except EmergencyLatchError as exc:        # engine is already stopped and blocked in memory; never report success
            failure, stopped = exc, True
        latched = self.broker.emergency_active()
        try:
            self._release()
            self._record_equity(force=True)
            self._log("CONTROL", "긴급정지" if emergency else ("일시정지(긴급정지 유지)" if latched else "일시정지"),
                      "신규 판단·주문과 보유분 청산 감시가 모두 멈췄습니다. 보유 주식은 매도하지 않습니다."
                      + (" 긴급정지는 해제하기 전까지 유지됩니다." if latched else ""))
        except Exception:
            if failure is None:
                raise
            logging.getLogger("auto_trader.paper_mvp").exception("Could not record the emergency stop after a failed latch save")
        if failure is not None:
            raise failure
        return stopped

    def reset_emergency(self):
        """Explicit, confirmed reset of the emergency latch. Result: normal STOPPED; never starts anything. Call under the lock."""
        if self.engine.running:
            raise MvpConflict("자동매매가 실행 중입니다.")
        if not self.broker.emergency_active():
            raise MvpConflict("긴급정지 상태가 아닙니다.")
        if self.broker.emergency_unsaved:
            raise MvpConflict("긴급정지가 아직 저장되지 않았습니다. 긴급정지를 다시 실행해 저장한 뒤 해제하세요.")
        self.broker.release_emergency()           # raises EmergencyLatchError and stays latched if it cannot be saved
        self.engine.emergency_stopped = False
        try:
            self._record_equity(force=True)
            self._log("CONTROL", "긴급정지 해제", "일시정지 상태로 돌아왔습니다. 자동매매는 시작하지 않았으며, 다시 시작하려면 직접 시작하세요.")
        except Exception:
            logging.getLogger("auto_trader.paper_mvp").exception("Emergency was reset but the record could not be saved")

    def _scout_scope(self):
        """Honest scope of a real Scout source (a ranking sample, not the whole market); None for none/synthetic sources."""
        try:
            report = getattr(self.source, "coverage_report", None)
            universe = (report() or {}).get("universe") if callable(report) else None
            return None if not universe else {k: (v if isinstance(v, (str, int, bool, type(None))) else str(v))
                                              for k, v in universe.items() if k != "entry_excluded"}
        except Exception:
            return None

    def _data_source_label(self) -> str:
        return "NONE" if self.source is None else getattr(self.source, "data_source_label", "SYNTHETIC")

    # ------------------------------------------------------------------ Scout -> engine
    def _held(self):
        return {p.symbol for p in self.broker.account().positions}

    def _candidates(self, now: datetime) -> list[str]:
        """Called by the engine before each poll. Returns the symbols allowed a NEW entry (possibly none)."""
        self._record_equity()
        try:
            return self._select(now)
        except Exception as exc:                                  # any failure = no new entries
            self._hold("DATA_ERROR", f"후보 판단 오류로 신규 진입을 보류합니다 ({type(exc).__name__}).")
            return []

    def _hold(self, code: str, text: str, *, notes=()):
        self.engine.candidate_message = f"판단 보류 · {text}"
        self._log("HOLD_DATA", "신규 진입 판단 보류", text, code=code, reasons=list(notes))

    def _select(self, now: datetime) -> list[str]:
        self._entry_symbols, self.last_allocation, self._entry_tags = None, None, None    # a held/failed poll must not leave the previous poll's pool, tags or decision
        if self.source is None:
            self._hold("NO_DATA_SOURCE", "검증된 시장 데이터 소스가 연결되지 않아 신규 진입하지 않습니다.")
            return []
        data = self.source.pipeline_input(now)
        if data is None:
            self._hold("NO_DATA", "시장 데이터를 받지 못해 신규 진입하지 않습니다.")
            return []
        if data.as_of > now or now - data.as_of > STALE_AFTER:
            self._hold("DATA_STALE", "시장 데이터 시각이 현재와 맞지 않아(오래됨 또는 미래) 신규 진입하지 않습니다.")
            return []
        s = self.settings()
        cfg = self.day01_config(s)
        account = self.broker.account()
        positions = tuple(sc.Position(sym, self.broker.risk_holdings()[sym], self.broker.risk_symbol_value(sym), data.as_of,
                                      self.engine.market.quote(sym).price, data.as_of) for sym in self.broker.risk_symbols())
        portfolio = sc.Portfolio(data.as_of, cash=account.cash, total_asset=account.total_asset, positions=positions,
                                 **portfolio_limits_for(cfg))
        result = run_scout_pipeline(
            as_of=data.as_of, snapshot=data.snapshot, candle_rows=data.candle_rows, orderbook_results=data.orderbooks,
            instruments=data.instruments, portfolio=portfolio, day01_config=cfg, clock_uncertainty=data.clock_uncertainty,
            collection_universe=data.collection_universe,
            allow_approximate_vwap=self.vwap_mode == "typical_approximation")
        self.last_pipeline = result
        if tuple(result.hold_reasons) == ("NO_CANDIDATES",):      # data was fine; nothing met the criteria
            self.engine.candidate_message = "정상 관망 · 기준을 충족한 신규 후보가 없습니다."
            self._log("WATCH", "정상 관망", "Scout 기준을 충족한 신규 후보가 없어 현금을 유지합니다(한도·보유분 반영).")
            return []
        if result.decision != PROCEED:
            self._hold("SCOUT_HOLD", "Scout 판단 보류: " + ", ".join(result.hold_reasons), notes=result.hold_reasons)
            return []
        if self.allocation is not None and not self._allocate(result, s, data):
            return []
        held = self._held()                                       # symbols NOT to buy again: automatic and manual holdings
        pool = result.passed if self._entry_symbols is None else self._entry_symbols   # BASELINE-04: only strategy-eligible symbols
        chosen = [sym for sym in dict.fromkeys(pool) if sym not in held]
        for sym in chosen:
            price = self.source.price(sym, now)
            if price is None or price <= 0:
                chosen = [c for c in chosen if c != sym]
                continue
            self.engine.market.upsert_stock(Stock(symbol=sym, name=self.source.name(sym), market="KRX"), price)
        if not chosen:
            why = ("이미 보유 중이거나 전략·청산 기준이 확정된 종목이 없어 추가 진입하지 않습니다." if self._entry_tags is not None
                   else "이미 보유 중인 종목뿐이라 추가 진입하지 않습니다.")
            self.engine.candidate_message = "정상 관망 · " + why
            self._log("WATCH", "정상 관망", why, symbols=list(result.passed))
            return []
        approx = self.vwap_mode == "typical_approximation"
        tag = " · VWAP 근사(typical, 정확 VWAP 아님)" if approx else ""
        self.engine.candidate_message = "후보 " + ", ".join(chosen) + " · 매수 신호 대기" + tag
        self._log("CANDIDATE", "후보 선정", f"Scout 통과 {len(result.passed)}종목 중 신규 진입 후보 {len(chosen)}종목 · 이동평균 매수 신호를 기다립니다." + tag,
                  symbols=chosen, vwap_basis="TYPICAL_APPROXIMATION" if approx else "EXACT_TURNOVER")
        return chosen

    def _allocate(self, result, s: MvpSettings, data=None) -> bool:
        """Experiment only. Stay in cash (False) or tighten the automatic operating amount for NEW entries (True). It can only
        lower the limit RiskManager enforces; held lots' exits, the emergency latch and manual orders are untouched."""
        try:
            signals, report = alloc.signals_from_pipeline(result), None
            if self.signal_params is not None:
                if data is None:
                    raise ValueError("signal layer enabled but no pipeline input")
                held = self._held()
                try:
                    ctx = self._daily_for(data)                             # optional source contract, bound to THIS decision's input
                    report = strat.evaluate(tuple(result.passed), data, data.as_of, ctx, self.signal_params)
                    signals = strat.to_allocation(signals, report, held)
                except Exception:                                           # signal layer failed: strategy pools stay empty -> cash
                    logging.getLogger("auto_trader.paper_mvp").exception("Signal layer failed; staying in cash")
                    signals = alloc.AllocationSignals(candidates=signals.candidates, checked=signals.checked, market=None,
                                                      scalp_symbols=(), swing_symbols=())
            swing_ok, swing_why = self._swing_gate()
            decision = alloc.decide(self.allocation, signals, swing_executable=swing_ok, swing_blocked_reason=swing_why)
            limit = alloc.capped_limit(Decimal(s.budget), decision)
        except Exception:                      # any failure of the experiment means cash, never an entry
            logging.getLogger("auto_trader.paper_mvp").exception("Allocation experiment failed; staying in cash")
            decision = alloc.AllocationDecision(False, Decimal(0), None, None, ("ALLOCATION_ERROR",), {})
            limit, swing_ok, report = Decimal(0), False, None
        limit = min(limit, Decimal(s.budget))      # never above the user's operating amount (RiskManager still checks cash/holdings)
        if self.broker.risk_manager.auto_limits is not None:
            self.broker.risk_manager.auto_limits = AutoLimits(max_total_investment=limit)
        self._entry_symbols = None if decision.scalp_symbols is None else tuple(decision.scalp_symbols) + tuple(decision.swing_symbols or ())
        tags = self._make_tags(decision, report, data, s, swing_ok)
        if tags is not None:                                  # strategy mode: ONLY symbols with a confirmed tag may be entered
            self._entry_tags = tags
            self._entry_symbols = tuple(sym for sym in self._entry_symbols if sym in tags["tags"])
        self.last_allocation = dict(entry=decision.entry, invest_pct=str(decision.invest_fraction * 100), cap=str(limit),
                                    scalp_share=None if decision.scalp is None else str(decision.scalp),
                                    swing_share=None if decision.swing is None else str(decision.swing),
                                    reasons=list(decision.reasons), connected=decision.connected, experiment=True,
                                    plan_pct=None if decision.plan_fraction is None else str(decision.plan_fraction * 100),
                                    entry_symbols=None if decision.scalp_symbols is None else dict(scalp=list(decision.scalp_symbols), swing=list(decision.swing_symbols or ())),
                                    swing_blocked=decision.swing_blocked, swing_execution=swing_ok,
                                    entry_tags=None if self._entry_tags is None else {k: v["strategy_kind"] for k, v in self._entry_tags["tags"].items()},
                                    kind_caps=None if self._entry_tags is None else {k: str(v) for k, v in self._entry_tags["caps"].items()},
                                    signals=strat.summary(report) if report is not None else None,
                                    data_source=self._data_source_label(), real_data_verified=False)
        split = ("단타/스윙 신호 미연결(배분은 현금 대비 투자 비율만 적용)" if decision.scalp is None
                 else f"단타 후보만 신규 진입 · 스윙 몫은 현금({decision.swing_blocked})" if decision.swing_blocked
                 else "단타·스윙 각자의 태그·청산·배정 한도로 신규 진입(실험)")
        if decision.entry and limit > self.broker.risk_value():
            self._log("ALLOCATION", "배분 실험", f"투자 허용 {decision.invest_fraction * 100:.1f}% · 나머지 현금 · {split}", code="ALLOC_OK")
            return True
        why = ", ".join(decision.reasons) if not decision.entry else "배분 한도까지 이미 투자"
        self.engine.candidate_message = "정상 관망 · 배분 실험: 현금 유지 (" + why + ")"
        self._log("WATCH", "배분 실험: 현금 유지", f"신규 진입 차단 ({why}) · 보유분 청산 감시는 유지", code="ALLOC_CASH")
        return False

    def _daily_for(self, data):
        """FOLIO-BASELINE-06: the daily/benchmark context of THIS decision's pipeline input. A source that can (`daily_context(now, data)`)
        checks the context against `data` itself, and the controller verifies it again here against the instrument facts the Scout
        pipeline judged, so a refresh that published a newer input between the two reads cannot mix two snapshots: a symbol whose
        benchmark mapping differs from `data`'s own facts loses its daily data (UNAVAILABLE -> no entry for it)."""
        hook = getattr(self.source, "daily_context", None)
        if not callable(hook):
            return None
        try:
            takes_data = "data" in inspect.signature(hook).parameters
        except (TypeError, ValueError):
            takes_data = False
        ctx = hook(data.as_of, data) if takes_data else hook(data.as_of)
        facts = {getattr(f, "symbol", None): getattr(f, "market", None) for f in getattr(data, "instruments", ()) or ()}
        if ctx is None or not facts or not hasattr(ctx, "market_of"):
            return ctx
        bad = {sym for sym, key in ctx.market_of.items() if sym in facts and facts[sym] != key}
        if not bad:
            return ctx
        return replace(ctx, market_of={k: v for k, v in ctx.market_of.items() if k not in bad},
                       stocks={k: v for k, v in ctx.stocks.items() if k not in bad})

    # ------------------------------------------------------------------ FOLIO-BASELINE-05: strategy tags, limits, exit data
    def _swing_gate(self) -> tuple:
        """(executable, reason when not). Swing may be entered only with the explicit opt-in AND the real exit-data hook; swing lots
        carry their own tag/exits (paper_mvp_exits), but a swing lot whose trend rule could never see data is not "safely completed"."""
        if not self.swing_execution:
            return False, alloc.SWING_EXECUTION_NOT_ENABLED
        if getattr(self.source, "supports_exit_daily", None) is not True or not callable(getattr(self.source, "exit_daily", None)):
            return False, alloc.SWING_EXIT_DATA_MISSING
        return True, alloc.SWING_EXIT_NOT_DISTINGUISHED

    def _make_tags(self, decision, report, data, s: MvpSettings, swing_ok: bool):
        """{tags, caps, as_of} for the symbols of both pools, or None when no per-strategy decision exists. A symbol whose signal facts do
        not support its exit rules (no breakout level / no volatility proxy) gets NO tag and therefore no entry; nothing is labelled by guess."""
        if decision.scalp_symbols is None or report is None:
            return None
        tags = {}
        for sym in decision.scalp_symbols:
            tag = exits.scalp_tag(report.scalp[sym].facts, data.as_of)
            if tag:
                tags[sym] = tag
        for sym in decision.swing_symbols or ():
            tag = exits.swing_tag(report.swing[sym].facts, data.as_of)
            if tag:
                tags[sym] = tag
        budget, plan = Decimal(s.budget), decision.plan_fraction or Decimal(0)
        caps = {exits.SCALP: budget * plan * (decision.scalp or Decimal(0)),
                exits.SWING: budget * plan * (decision.swing or Decimal(0)) if swing_ok else Decimal(0)}
        return dict(tags=tags, caps=caps, as_of=data.as_of)

    def _strategy_mode(self) -> bool:
        return self.allocation is not None and self.signal_params is not None

    def _tag_for(self, symbol: str):
        """Engine `entry_tagger`. dict = tag to stamp on the new lot ({} = a legacy MVP entry without strategy decision); None = do not buy."""
        state = self._entry_tags
        if state is None:
            return None if self._strategy_mode() else {}          # strategy mode without a decision this poll = no entry
        tag = state["tags"].get(symbol)
        now = self._clock()
        if tag is None or not timedelta(0) <= now - state["as_of"] <= STALE_AFTER:
            return None
        valid = (state["as_of"] + STALE_AFTER - now).total_seconds()
        if tag.get("strategy_kind") == exits.SCALP:         # a scalp decision also ends at the last-entry time, even if the lock is busy
            window = self._scalp_window(now)
            if window is None:
                return None
            valid = min(valid, (window[0] - now).total_seconds())
        return dict(tag, _valid_for=valid)                  # the broker re-checks this under its lock

    def _scalp_window(self, now: datetime):
        """(last_entry, flat) of today's SCALP window as aware datetimes, or None when no new scalp may be entered. A scalp lot must be
        flat the same day, so the window needs a flat time that the engine can still reach. Without a market-hours provider that is the
        engine's own `trading_end` against the fixed times (unchanged). WITH one (the real app) the actual session end decides: an
        unconfirmed calendar (unknown/stale/other date/holiday) means no entry, and an earlier-than-usual close pulls the flat time and
        the last entry earlier (FOLIO-BASELINE-06)."""
        p = exits.EXIT_V1
        end = getattr(self.engine, "trading_end", None)
        if end is None or end <= p.scalp_flat_time:
            return None
        close = None
        if getattr(self.engine, "market_hours_provider", None):
            trusted = getattr(self.engine, "trusted_session_close", None)
            close = trusted(now) if callable(trusted) else None
            if close is None:
                return None
        last, flat = exits.scalp_deadlines(now, close, p)
        return (last, flat) if now.astimezone(KST) < last else None

    def _scalp_entry_open(self, now: datetime) -> bool:
        return self._scalp_window(now) is not None

    def _entry_room(self, symbol: str):
        """Engine `entry_limiter`: room left in the symbol's own strategy limit (KRW), or None when it has no separate limit."""
        state = self._entry_tags
        kind = exits.kind_of(state["tags"].get(symbol)) if state else None
        if kind is None:
            return None
        invested = sum((Decimal(row["quantity"]) * self.engine.market.quote(row["symbol"]).price
                        for row in self.broker.holding_management()
                        if row.get("origin") == "AUTO" and exits.kind_of(row.get("context")) == kind), Decimal(0))
        return max(Decimal(0), state["caps"].get(kind, Decimal(0)) - invested)

    def _exit_data(self, symbol: str, now: datetime):
        """Engine `exit_data`: optional completed daily bars of a held swing symbol from the source (None = unavailable -> that rule is skipped)."""
        hook = getattr(self.source, "exit_daily", None) if getattr(self.source, "supports_exit_daily", None) is True else None
        if not callable(hook):
            return None
        try:
            return hook(symbol, now)
        except Exception:
            return None

    # ------------------------------------------------------------------ records
    def _log(self, kind: str, title: str, reason: str, **extra):
        state = self.broker.mvp_state()
        log = state.get("decisions", [])
        key = (kind, title, reason, tuple(extra.get("symbols", ())))
        if log and (log[-1]["kind"], log[-1]["title"], log[-1]["reason"], tuple(log[-1].get("symbols", ()))) == key:
            return
        log.append({"at": self._clock().isoformat(), "kind": kind, "title": title, "reason": reason, **extra})
        self.broker.update_mvp(decisions=log[-MAX_DECISIONS:])

    def _record_equity(self, force=False):
        now = self._clock()
        value = str(self.broker.account().total_asset)
        samples = self.broker.mvp_state().get("equity", [])
        if not force and samples:
            last_at = datetime.fromisoformat(samples[-1][0])
            if last_at.replace(second=0, microsecond=0) == now.replace(second=0, microsecond=0) and samples[-1][1] == value:
                return
        samples.append([now.isoformat(), value])
        self.broker.update_mvp(equity=samples[-MAX_EQUITY:])

    # ------------------------------------------------------------------ status
    def status(self, period: str = "day") -> dict:
        eng, broker = self.engine, self.broker
        now = self._clock()
        account = broker.account()
        strategy = eng.status()
        risk = broker.risk_manager.auto_status(self.auto_limits())
        if strategy.running and not self._mine():
            state, label = "other", "다른 PAPER 전략 실행 중"
        elif strategy.running:
            state, label = "running", "자동매매 감시 중"
        elif strategy.emergency_stopped or broker.emergency_active():
            state, label = "emergency", "긴급정지"
        elif eng.start_block:
            state, label = "blocked", "설정 복구 필요"
        elif broker.mvp_state().get("equity"):
            state, label = "stopped", "일시정지"
        else:
            state, label = "idle", "시작 대기"
        held_lots = broker.managed_lots()
        samples = [(datetime.fromisoformat(t), Decimal(v)) for t, v in broker.mvp_state().get("equity", [])]
        pnl = period_pnl(samples, account.total_asset, account.initial_cash, period, now)
        holdings = []
        for p in account.positions:
            lots = [dict(quantity=l["quantity"], average_price=l["average_price"], opened_at=l["opened_at"],
                         stop_pct=l["context"].get("stop_loss_rate"), take_pct=l["context"].get("take_profit_rate"),
                         max_days=l["context"].get("max_holding_days"), strategy=l["context"].get("strategy_kind")) for l in held_lots if l["symbol"] == p.symbol]
            holdings.append(dict(symbol=p.symbol, name=p.name, quantity=p.quantity, average_price=str(p.average_price),
                                 price=str(p.current_price), value=str(p.market_value), profit=str(p.unrealized_profit),
                                 profit_pct=str(p.unrealized_profit / (p.average_price * p.quantity) * 100) if p.average_price else None,
                                 lots=lots))
        trades = [dict(id=o.id, symbol=o.symbol, side=o.side.value, status=o.status.value, quantity=o.quantity,
                       price=str(o.price), fee=str(o.fee), tax=str(o.tax), realized=str(o.realized_profit) if o.realized_profit is not None else None,
                       reason=o.reason, message=o.message, at=o.created_at.isoformat(), source=o.source)
                  for o in broker.orders()]
        return dict(
            allocation=self.last_allocation if self.allocation is not None else None,
            mode="PAPER", live_blocked=True, ready_reason=(self.start_guard() if self.start_guard else None), real_data_verified=False,
            management_scope=broker.management_scope,      # read-only: lets the page offer an explicit recovery when start refuses a non-AUTO scope
            data_source=self._data_source_label(), vwap_mode=self.vwap_mode, scout_scope=self._scout_scope(),
            emergency=broker.emergency_info(),
            run=dict(state=state, label=label, running=strategy.running, message=_honest_message(eng.data_message, self._data_source_label() == "SYNTHETIC"),
                     operating_state=strategy.operating_state, tick_count=strategy.tick_count,
                     exit_monitoring=strategy.running, blocked_reason=eng.start_block, held_symbols=sorted(self._held()),
                     stop_note="정지하면 신규 매수·매도 판단과 보유분의 손절·익절 감시가 모두 멈춥니다. 보유 주식은 자동 매도되지 않고 그대로 남습니다."
                               + ("" if strategy.running else " 현재 청산 감시는 꺼져 있습니다.")),
            account=dict(total_asset=str(account.total_asset), cash=str(account.cash), initial_cash=str(account.initial_cash),
                         holdings_value=str(sum((p.market_value for p in account.positions), Decimal(0))),
                         total_profit=str(account.total_profit), return_percent=str(account.return_percent) if account.return_percent is not None else None,
                         realized_profit=str(account.realized_profit), unrealized_profit=str(account.unrealized_profit),
                         total_fees=str(account.total_fees)),
            pnl=pnl, settings=self.settings().model_dump(mode="json"),
            risk=dict(new_buys_allowed=risk["new_buys_allowed"], block_reason=risk["block_reason"],
                      invested_amount=str(risk["invested_amount"]), max_total_investment=str(risk["max_total_investment"]),
                      scope="자동매매 운용 금액 기준(수동 주문에는 적용되지 않음)"),
            holdings=holdings, trades=trades, decisions=list(reversed(broker.mvp_state().get("decisions", []))),
            series=[[t.isoformat(), str(v)] for t, v in samples], checked_at=now.isoformat())


def period_pnl(samples, total: Decimal, initial: Decimal, period: str, now: datetime) -> dict:
    """Period profit = current total asset minus the asset at the period start (the last sample at or before
    the start, else the first sample). 'all' uses the initial cash. Deposits/withdrawals do not exist in PAPER."""
    local = now.astimezone(KST)
    start = {"day": local.replace(hour=0, minute=0, second=0, microsecond=0), "week": local - timedelta(days=7),
             "month": local - timedelta(days=30), "year": local - timedelta(days=365)}.get(period)
    if period == "all" or start is None or not samples:
        base, basis = initial, "운용 시작 자금 대비"
    else:
        before = [v for t, v in samples if t <= start]
        base = before[-1] if before else samples[0][1]
        basis = "기간 시작 자산 대비" if before else "기록된 첫 자산 대비(기간 전 기록 없음)"
    gain = total - base
    return dict(period=period, base=str(base), gain=str(gain), percent=str(gain / base * 100) if base else None, basis=basis)


_CONTROLLERS: dict = {}


def controller_for(broker, engine, *, source=None, clock=None, bind=False) -> PaperMvp:
    """One controller per engine. Binding to the engine happens in `start()`, not here."""
    key = id(engine)
    if key not in _CONTROLLERS or _CONTROLLERS[key].engine is not engine or _CONTROLLERS[key].broker is not broker:
        _CONTROLLERS[key] = PaperMvp(broker, engine, source=source, clock=clock, bind=bind)
    return _CONTROLLERS[key]
