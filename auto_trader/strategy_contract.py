"""LEARN-01B L2: one immutable, pure strategy contract + explicit adapters for the EXISTING profiles, now consumed by them.

Pure: no DB, no network, no clock, no engine, no orders. The adapters *describe* what each existing path uses (so differences are
explicit), and `engine_kwargs` / `backtest.config_from_contract` / `baseline_learning.config_from_contract` / `paper_mvp.PAPER_CONTRACT`
feed the SAME contract values into backtest, learning and PAPER. Existing default numbers are not changed and no optimum is
chosen: the profiles below stay different on purpose (backtest 4/2/3 vs PAPER 10/5/20; 30bp learning vs itemised 33bp).

Research-only data (today's data, existing RAW, no point-in-time universe / adjusted prices / verified calendar) is a separate type
(`ResearchResult`) whose promotion is impossible by construction. `assert_promotable` is CLOSED: it raises for every input until a trusted
manifest verification exists (self-declared text, copied ids and bool flags are not approvals).
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, fields, replace
from decimal import Decimal
from typing import Any, Mapping

D = Decimal
VERSION = 'strategy-contract-v1'
FORMAL, RESEARCH_ONLY = 'FORMAL', 'RESEARCH_ONLY'
EXECUTIONS = ('next_open', 'close', 'quote', 'next_observation')
# Fill models are all SIMULATED; none of them is a real (LIVE) broker fill, so none proves real slippage / fees.
EXECUTION_NOTES = {
    'next_open': 'backtest: signal at candle availability, filled at the next observed bar open (<=2 min, same day), simulated cost',
    'close': 'backtest: filled at the signal bar close (optimistic), simulated cost',
    'next_observation': 'learning label: entry at the first observed price strictly after the decision, up to max_entry_delay later '
                        '(arbitrary observation time, any day-part; NOT a bar open and NOT the backtest 2-minute same-day rule)',
    'quote': 'PAPER: filled at the live quote by the PAPER broker (simulated broker cost); LIVE real fills are a different model',
}


class ContractError(ValueError):
    pass


class ResearchOnlyError(ContractError):
    """Raised whenever research-only output is used where a promotable (formal) result is required."""


def _d(v, name):
    try:
        x = D(str(v))
    except Exception as e:
        raise ContractError(f'{name} is not a number: {v!r}') from e
    if not x.is_finite():
        raise ContractError(f'{name} is not finite')
    return x


def _hhmm(v, name):
    try:
        h, m = str(v).split(':')
        ok = 0 <= int(h) <= 23 and 0 <= int(m) <= 59
    except Exception:
        ok = False
    if not ok:
        raise ContractError(f'{name} must be HH:MM: {v!r}')
    return f'{int(h):02d}:{int(m):02d}'


@dataclass(frozen=True)
class ExitRule:
    take_profit_pct: D
    stop_loss_pct: D
    max_holding_days: int

    def __post_init__(self):
        object.__setattr__(self, 'take_profit_pct', _d(self.take_profit_pct, 'take_profit_pct'))
        object.__setattr__(self, 'stop_loss_pct', _d(self.stop_loss_pct, 'stop_loss_pct'))
        if self.take_profit_pct <= 0 or self.stop_loss_pct <= 0:
            raise ContractError('take_profit_pct / stop_loss_pct must be > 0')
        if isinstance(self.max_holding_days, bool) or not isinstance(self.max_holding_days, int) or self.max_holding_days < 1:
            raise ContractError('max_holding_days must be an int >= 1')


@dataclass(frozen=True)
class CostModel:
    """Either itemised rates (fee + sell tax + slippage, a fraction each) or one flat round-trip bps (learning style)."""
    fee_rate: D | None = None
    sell_tax_rate: D | None = None
    slippage_rate: D | None = None
    flat_round_trip_bps: D | None = None
    verified: bool = False      # the cost assumption is not proven against real fills unless a caller says so

    def __post_init__(self):
        for n in ('fee_rate', 'sell_tax_rate', 'slippage_rate', 'flat_round_trip_bps'):
            v = getattr(self, n)
            if v is not None:
                v = _d(v, n)
                if v < 0:
                    raise ContractError(f'{n} must be >= 0')
                object.__setattr__(self, n, v)
        itemised = [getattr(self, n) is not None for n in ('fee_rate', 'sell_tax_rate', 'slippage_rate')]
        if self.flat_round_trip_bps is not None and any(itemised):
            raise ContractError('use itemised rates OR flat_round_trip_bps, not both')
        if self.flat_round_trip_bps is None and not all(itemised):
            raise ContractError('itemised cost needs fee_rate, sell_tax_rate and slippage_rate')

    @property
    def round_trip_bps(self) -> D:
        """Comparable round-trip cost: flat bps, or fee*2 + sell tax + slippage*2 (a fraction -> bps)."""
        if self.flat_round_trip_bps is not None:
            return self.flat_round_trip_bps
        return (self.fee_rate * 2 + self.sell_tax_rate + self.slippage_rate * 2) * 10000


@dataclass(frozen=True)
class StrategyContract:
    """One set of strategy / execution / cost / label assumptions. `None` = "this profile does not define it"."""
    source: str                                  # which existing profile this describes (informational, part of the id)
    ma_short: int | None = None
    ma_long: int | None = None
    exit: ExitRule | None = None
    cooldown_minutes: int | None = None
    daily_order_limit: int | None = None         # 0 = no limit in the existing backtest / PAPER convention
    trading_start: str | None = None
    trading_end: str | None = None
    execution: str | None = None                 # 'next_open'/'close' (backtest) | 'next_observation' (learning label) | 'quote' (PAPER)
    cost: CostModel | None = None
    label_horizon_seconds: int | None = None      # seconds (not minutes): 20:00 and 20:59 must stay different contracts
    max_entry_delay_seconds: int | None = None

    def __post_init__(self):
        if not self.source:
            raise ContractError('source is required')
        if (self.ma_short is None) != (self.ma_long is None):
            raise ContractError('ma_short and ma_long go together')
        for n in ('ma_short', 'ma_long'):
            v = getattr(self, n)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
                raise ContractError(f'{n} must be an int, got {v!r}')       # '10' / 10.5 / True are refused, never coerced
        if self.ma_short is not None and not 1 <= self.ma_short < self.ma_long:
            raise ContractError('need 1 <= ma_short < ma_long')
        for n in ('cooldown_minutes', 'daily_order_limit'):
            v = getattr(self, n)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 0):
                raise ContractError(f'{n} must be an int >= 0')
        for n in ('label_horizon_seconds', 'max_entry_delay_seconds'):
            v = getattr(self, n)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 1):
                raise ContractError(f'{n} must be an int >= 1')
        for n in ('trading_start', 'trading_end'):
            if getattr(self, n) is not None:
                object.__setattr__(self, n, _hhmm(getattr(self, n), n))
        if self.trading_start and self.trading_end and self.trading_start >= self.trading_end:
            raise ContractError('trading_start must be before trading_end')
        if self.execution is not None and self.execution not in EXECUTIONS:
            raise ContractError(f'execution must be one of {EXECUTIONS}')

    def canonical(self) -> dict:
        def conv(v):
            if isinstance(v, Decimal):
                return format(v.normalize(), 'f')
            if hasattr(v, '__dataclass_fields__'):
                return {f.name: conv(getattr(v, f.name)) for f in fields(v)}
            return v
        return dict(version=VERSION, **conv(self))

    @property
    def contract_id(self) -> str:
        """Reproducibility id: same values (incl. source) -> same id; any value change -> new id."""
        raw = json.dumps(self.canonical(), sort_keys=True, separators=(',', ':'))
        return 'sc-' + hashlib.sha256(raw.encode()).hexdigest()[:16]

    def with_changes(self, **kw) -> 'StrategyContract':
        return replace(self, **kw)


def diff(a: StrategyContract, b: StrategyContract) -> dict:
    """Field-by-field differences (excluding `source`), e.g. to show how backtest and the DB strategy 17 profile differ."""
    ca, cb = a.canonical(), b.canonical()
    return {k: (ca[k], cb[k]) for k in ca if k not in ('source', 'version') and ca[k] != cb[k]}


# ---- adapters for the EXISTING profiles (read-only descriptions; they change nothing) -----------------------------------------

def from_backtest_config(cfg: Any) -> StrategyContract:
    """`auto_trader.ml.backtest.Config` (duck-typed so this module never imports the DB layer)."""
    return StrategyContract(
        source='backtest.Config', ma_short=cfg.short_period, ma_long=cfg.long_period,
        exit=ExitRule(cfg.take_profit_rate, cfg.stop_loss_rate, cfg.max_holding_days),
        cooldown_minutes=cfg.cooldown_minutes, daily_order_limit=cfg.daily_order_limit,
        trading_start=cfg.trading_start, trading_end=cfg.trading_end, execution=cfg.execution,
        cost=CostModel(cfg.fee_rate, cfg.sell_tax_rate, cfg.slippage_rate))


def from_strategy17_row(row: Mapping[str, Any]) -> StrategyContract:
    """A strategy-17 style settings mapping (keys as in `backtest.Config`/the strategy row). Caller supplies the values read
    elsewhere; this function never touches a DB. Missing keys stay undefined (None) instead of being guessed."""
    g = row.get
    exit_ = None
    given = [k for k in ('take_profit_rate', 'stop_loss_rate', 'max_holding_days') if g(k) is not None]
    if len(given) == 3:
        exit_ = ExitRule(g('take_profit_rate'), g('stop_loss_rate'), g('max_holding_days'))
    elif given:     # a partial exit is never silently dropped: the caller must complete it (e.g. overlay on a base) first
        raise ContractError('partial exit rule (' + ', '.join(given) + '): take_profit_rate, stop_loss_rate and max_holding_days go together')
    return StrategyContract(
        source='strategy17.db', ma_short=g('short_period'), ma_long=g('long_period'), exit=exit_,
        cooldown_minutes=g('cooldown_minutes'), daily_order_limit=g('daily_order_limit'),
        trading_start=g('trading_start'), trading_end=g('trading_end'), execution=g('execution'))


def from_paper_default_exit(default_exit: Mapping[str, Any], *, daily_order_limit: int = 0) -> StrategyContract:
    """PAPER MVP `DEFAULT_EXIT` (stop_pct / take_pct / max_days = 5 / 10 / 20 -> take 10, stop 5, 20 days).

    Scope of these numbers: they are the engine defaults `PaperMvp._activate` applies for NEW automatic entries and for lots that
    carry no stored exit context. Lots the MVP tagged (Baseline v1, opt-in via FOLIO_MVP_SIGNALS=BASELINE_V1) keep the exit values
    stored with them and those lots take precedence over this contract. `daily_order_limit=0` is the engine convention "no limit
    from the engine"; the real PAPER ceiling is the operating amount (auto limits) and PAPER's own risk checks, not this field.
    PAPER fills at the quote; its entry signal is Baseline v1, not a moving average, so the MA fields stay undefined. Costs are the
    broker's, not defined here."""
    return StrategyContract(
        source='paper_mvp.DEFAULT_EXIT',
        exit=ExitRule(default_exit['take_pct'], default_exit['stop_pct'], default_exit['max_days']),
        daily_order_limit=daily_order_limit, execution='quote')


def from_learning_config(cfg: Any) -> StrategyContract:
    """`baseline_learning.LearningConfig` (duck-typed): label horizon / entry delay (full second precision) / flat cost. Its entry
    model is 'next_observation' (first observed price after the decision), explicitly not the backtest 'next_open'. The cost is
    one round-trip amount subtracted once from the gross return."""
    return StrategyContract(
        source='baseline_learning.LearningConfig', execution='next_observation',
        label_horizon_seconds=_whole_seconds(cfg.horizon, 'horizon'),
        max_entry_delay_seconds=_whole_seconds(cfg.max_entry_delay, 'max_entry_delay'),
        cost=CostModel(flat_round_trip_bps=cfg.cost_bps))


def _whole_seconds(delta, name) -> int:
    secs = delta.total_seconds()
    if secs != int(secs):
        raise ContractError(f'{name} must be whole seconds: {delta!r}')
    return int(secs)


STRATEGY17_RESEARCH_ROW = dict(     # saved strategy 17 as described by the user: a COMPARISON profile only, never enforced anywhere
    short_period=10, long_period=40, take_profit_rate=4, stop_loss_rate=2, max_holding_days=3,
    cooldown_minutes=60, daily_order_limit=30, trading_start='09:00', trading_end='15:30')


def strategy17_research_profile() -> StrategyContract:
    """Reproducible comparison profile (source 'strategy17.research'). Not an operating value: performance is unverified and
    nothing applies it to a running engine; pass it explicitly to `backtest.config_from_contract` to replay it."""
    return from_strategy17_row(STRATEGY17_RESEARCH_ROW).with_changes(source='strategy17.research')


def engine_kwargs(contract: StrategyContract) -> dict:
    """`MovingAverageEngine.configure` keyword arguments for every strategy field the contract DEFINES (undefined ones are left
    out so the engine keeps its own value). Sizing, symbols and interval are not strategy-contract fields."""
    kw: dict = {}
    if contract.ma_short is not None:
        kw.update(short_period=contract.ma_short, long_period=contract.ma_long)
    if contract.exit is not None:
        kw.update(take_profit_rate=contract.exit.take_profit_pct, stop_loss_rate=contract.exit.stop_loss_pct,
                  max_holding_days=contract.exit.max_holding_days)
    for k in ('cooldown_minutes', 'daily_order_limit', 'trading_start', 'trading_end'):
        if getattr(contract, k) is not None:
            kw[k] = getattr(contract, k)
    return kw


# ---- research-only vs formal -------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class DataEvidence:
    """What has actually been proven about the data. Everything defaults to NOT proven; only a real `True` counts."""
    universe_point_in_time: bool = False
    prices_adjusted: bool = False
    calendar_verified: bool = False
    cost_verified: bool = False

    def __post_init__(self):
        for f in fields(self):
            if not isinstance(getattr(self, f.name), bool):      # 'false' / 'no' / 1 are not evidence: refuse, never coerce
                raise ContractError(f'evidence {f.name} must be a bool, got {getattr(self, f.name)!r}')

    def missing(self) -> tuple[str, ...]:
        return tuple(f.name for f in fields(self) if getattr(self, f.name) is not True)


def data_grade(evidence: DataEvidence) -> str:
    return FORMAL if not evidence.missing() else RESEARCH_ONLY


@dataclass(frozen=True)
class ResearchResult:
    """Output of a research-only run (e.g. same-day research on existing RAW). It can never be promoted: there is no
    constructor argument or method that turns it into a promotable result."""
    contract: StrategyContract
    evidence: DataEvidence
    summary: Mapping[str, Any]
    research_only: bool = True

    def __post_init__(self):
        object.__setattr__(self, 'research_only', True)     # a caller cannot opt out

    @property
    def grade(self) -> str:
        return RESEARCH_ONLY

    @property
    def promotion_allowed(self) -> bool:
        return False

    @property
    def reproducibility_id(self) -> str:
        return self.contract.contract_id


def assert_promotable(result: Any) -> StrategyContract:
    """FORMAL PROMOTION IS CLOSED (fail closed). This never returns a contract: it raises for every input.

    The structural checks below only decide WHICH error is raised (research-only, malformed, or "structurally complete but
    unverifiable"). A free-text `promotion_basis`, a copied `artifact_contract_id`, `research_only=False`, a 'FORMAL' string or a
    set of True evidence flags are all plain attributes anyone can write, so none of them is an approval. Promotion needs a trusted
    manifest verification (signed / externally anchored artifact, data evidence checked against real sources, an approval record) that
    does not exist yet; until it is implemented and approved there is deliberately no accepting path and none is created here."""
    if isinstance(result, ResearchResult):
        raise ResearchOnlyError('research-only result cannot be promoted')
    get = lambda n: getattr(result, n, None)
    contract, evidence = get('contract'), get('evidence')
    if not isinstance(contract, StrategyContract) or not isinstance(evidence, DataEvidence):
        raise ContractError('promotion needs a StrategyContract and DataEvidence')
    if get('research_only') is not False:
        raise ResearchOnlyError('research_only must be explicitly False (missing, True or ambiguous is research-only)')
    if evidence.missing():
        raise ResearchOnlyError('data not proven: ' + ', '.join(evidence.missing()))
    if get('data_grade') != FORMAL or data_grade(evidence) != FORMAL:
        raise ResearchOnlyError('formal data grade is not stated or not supported by the evidence')
    basis = get('promotion_basis')
    if not isinstance(basis, str) or not basis.strip():
        raise ContractError('promotion needs a written promotion_basis')
    if get('artifact_contract_id') != contract.contract_id:
        raise ContractError('artifact is not bound to this contract (artifact_contract_id != contract_id)')
    raise ResearchOnlyError('formal promotion is closed: trusted manifest verification is not implemented, so self-declared '
                            'approval text, copied ids and bool flags cannot promote anything')


def code_fingerprint(paths) -> str:
    """Deterministic sha256 over file names + bytes of the given source files. Unreadable / missing / empty -> fail closed."""
    h = hashlib.sha256()
    paths = sorted(str(p) for p in paths)
    if not paths:
        raise ContractError('no code files to fingerprint')
    for p in paths:
        try:
            with open(p, 'rb') as handle:
                data = handle.read()
        except OSError as e:
            raise ContractError(f'code file unreadable: {p}') from e
        if not data:
            raise ContractError(f'code file empty: {p}')
        h.update(os.path.basename(p).encode() + b'\0' + data + b'\0')
    return h.hexdigest()
