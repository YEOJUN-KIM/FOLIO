"""FOLIO-AUTONOMY-02: minimal, PAPER-only, opt-in dynamic allocation (scalp / swing / cash) for the existing PAPER-MVP run.

Pure functions, no I/O, no DB, no orders. It only ever LOWERS the automatic operating amount that `RiskManager` already
enforces (`AutoLimits`); it never raises it, never touches held lots' exits, the emergency latch, manual orders or LIVE.
Disabled unless the operator declares an experiment (`FOLIO_MVP_ALLOCATION=EXPERIMENT` + every number below). There are
no default numbers: none of them is a validated policy, so the experiment cannot be switched on without stating them.

Signals actually connected today: ONLY the Scout candidate breadth of the current ranking sample (passed / checked).
NOT connected (None, reported as such): market/sector state and scalp/swing strategy scores. The engine itself runs one
moving-average strategy with its fixed exit rules, so the scalp/swing split is a recorded plan, not two executing books.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal

ENV_KEYS = ("FOLIO_MVP_ALLOCATION", "FOLIO_MVP_ALLOC_MAX_INVEST_PCT", "FOLIO_MVP_ALLOC_FULL_CANDIDATES",
            "FOLIO_MVP_ALLOC_REQUIRE_MARKET")


@dataclass(frozen=True)
class AllocationExperiment:
    max_invest_pct: Decimal       # most of the operating amount that may be invested (rest stays cash), 0..100
    full_candidates: int          # Scout-passed count at which that maximum is reached (linear below it)
    require_market_signal: bool   # True: no market signal -> cash (fail-closed)


@dataclass(frozen=True)
class AllocationSignals:
    candidates: int | None = None     # Scout passed symbols (connected)
    checked: int | None = None        # Scout symbols examined (connected)
    market: str | None = None         # "UP" | "FLAT" | "DOWN"  (NOT connected -> None)
    scalp_score: float | None = None  # 0..1 (NOT connected -> None)
    swing_score: float | None = None  # 0..1 (NOT connected -> None)
    # FOLIO-BASELINE-04: per-strategy entry candidates (symbols whose OWN signal is LONG and that are not already held).
    # None = strategy candidates not supplied (the older score/breadth path above applies unchanged).
    scalp_symbols: tuple | None = None
    swing_symbols: tuple | None = None


@dataclass(frozen=True)
class AllocationDecision:
    entry: bool
    invest_fraction: Decimal          # share of the operating amount allowed to be invested (0 = stay in cash)
    scalp: Decimal | None             # shares of the investable part; None = split signals not connected
    swing: Decimal | None
    reasons: tuple
    connected: dict                   # which signals were really supplied
    scalp_symbols: tuple | None = None   # symbols that MAY receive a new automatic entry for each strategy (None = not strategy-based)
    swing_symbols: tuple | None = None
    swing_blocked: str | None = None     # why swing candidates cannot be executed (their share then stays cash)
    plan_fraction: Decimal | None = None # planned investable share BEFORE blocked strategies are removed (invest_fraction is after)


def from_environment(environ=None) -> AllocationExperiment | None:
    """None (disabled) unless explicitly enabled AND fully, validly declared. Anything off -> disabled (never a guess)."""
    env = os.environ if environ is None else environ
    if env.get("FOLIO_MVP_ALLOCATION") != "EXPERIMENT":
        return None
    try:
        pct, full = Decimal(env["FOLIO_MVP_ALLOC_MAX_INVEST_PCT"]), int(env["FOLIO_MVP_ALLOC_FULL_CANDIDATES"])
        req = {"TRUE": True, "FALSE": False}[env.get("FOLIO_MVP_ALLOC_REQUIRE_MARKET", "TRUE").upper()]
    except (KeyError, ValueError, ArithmeticError):
        return None
    if not pct.is_finite() or not 0 < pct <= 100 or full < 1:
        return None
    return AllocationExperiment(pct, full, req)


def signals_from_pipeline(result) -> AllocationSignals:
    """Only what the Scout result really contains. Market and strategy scores stay None."""
    return AllocationSignals(candidates=len(result.passed), checked=len(result.symbols))


def _score_ok(v) -> bool:
    return v is None or (isinstance(v, (int, float)) and v == v and 0 <= v <= 1)


# FOLIO-BASELINE-04: swing needs a holding period / exit that differs from the scalp lot and is recorded per lot. The existing
# engine gives EVERY automatic lot the same exit values (stop/take/max days) and lots carry no strategy tag, so a swing entry would
# be exited like a scalp entry and could not be counted against its own limit. Until a separate swing exit exists (next, not yet
# approved step) swing is never executed here. This is a fixed fact of the current engine, not a setting.
SWING_EXIT_NOT_DISTINGUISHED = "SWING_EXIT_NOT_DISTINGUISHED"


# FOLIO-BASELINE-05: swing has its own tag and exits now (paper_mvp_exits), so it may be executed - but only when the caller declares
# every precondition met (explicit opt-in, signal layer, real exit-data hook). Otherwise the caller says WHICH one is missing.
SWING_EXECUTION_NOT_ENABLED = "SWING_EXECUTION_NOT_ENABLED"
SWING_EXIT_DATA_MISSING = "SWING_EXIT_DATA_SOURCE_MISSING"


def decide(cfg: AllocationExperiment, sig: AllocationSignals, *, swing_executable: bool = False,
           swing_blocked_reason: str = SWING_EXIT_NOT_DISTINGUISHED) -> AllocationDecision:
    connected = dict(scout_breadth=sig.candidates is not None and sig.checked is not None, market=sig.market is not None,
                     scalp_swing=sig.scalp_score is not None and sig.swing_score is not None)
    zero = Decimal(0)

    def cash(*why):
        return AllocationDecision(False, zero, None, None, tuple(why), connected)

    if not connected["scout_breadth"] or sig.checked <= 0:
        return cash("BREADTH_UNAVAILABLE")
    if sig.market not in (None, "UP", "FLAT", "DOWN") or not (_score_ok(sig.scalp_score) and _score_ok(sig.swing_score)):
        return cash("SIGNAL_INVALID")
    if (sig.scalp_score is None) != (sig.swing_score is None):
        return cash("SIGNAL_CONFLICT_PARTIAL")      # one strategy score without the other is uncertain
    if sig.market is None and cfg.require_market_signal:
        return cash("MARKET_SIGNAL_NOT_CONNECTED")
    if sig.market == "DOWN":
        return cash("MARKET_DOWN")
    if sig.candidates < 1:
        return cash("NO_CANDIDATES")
    if sig.scalp_symbols is not None or sig.swing_symbols is not None:
        if sig.market is None:                      # strategy mode: an unavailable market state is uncertainty -> cash, whatever require flag says
            return cash("MARKET_SIGNAL_UNAVAILABLE")
        return _decide_strategies(cfg, sig, connected, swing_executable, swing_blocked_reason)
    frac = cfg.max_invest_pct / 100 * Decimal(min(sig.candidates, cfg.full_candidates)) / Decimal(cfg.full_candidates)
    scalp = swing = None
    if connected["scalp_swing"]:
        total = Decimal(str(sig.scalp_score)) + Decimal(str(sig.swing_score))
        if total <= 0:
            return cash("STRATEGY_SCORES_ZERO")
        scalp = Decimal(str(sig.scalp_score)) / total
        swing = Decimal(1) - scalp
    return AllocationDecision(True, frac, scalp, swing, ("OK",), connected)


def _decide_strategies(cfg, sig, connected, swing_executable, swing_blocked_reason=SWING_EXIT_NOT_DISTINGUISHED) -> AllocationDecision:
    """Opportunity-count formula (no invented weights; the numbers are the operator's declared experiment values):
      scalp_set = scalp-LONG symbols; swing_set = swing-LONG symbols not already in scalp_set (a symbol is allocated ONCE, to scalp)
      plan      = max_invest_pct/100 * min(|scalp_set|+|swing_set|, full_candidates) / full_candidates
      share_x   = |x_set| / (|scalp_set|+|swing_set|)                      (split of the investable part by valid opportunities)
      invest_fraction = plan * (share_scalp + share_swing if swing is executable else share_scalp)
    The swing share of a blocked swing stays CASH; it is never handed to scalp. A strategy with no LONG symbol (or whose signal was
    UNAVAILABLE for every symbol) contributes nothing."""
    connected = dict(connected, strategy_candidates=True)
    zero = Decimal(0)
    scalp = tuple(dict.fromkeys(sig.scalp_symbols or ()))
    swing = tuple(s for s in dict.fromkeys(sig.swing_symbols or ()) if s not in scalp)
    swing_block = None if swing_executable else swing_blocked_reason
    n = len(scalp) + len(swing)

    def cash(*why):
        return AllocationDecision(False, zero, None, None, tuple(why), connected, scalp_symbols=(), swing_symbols=(),
                                  swing_blocked=swing_block, plan_fraction=zero)
    if n == 0:
        return cash("NO_STRATEGY_OPPORTUNITY")
    plan = cfg.max_invest_pct / 100 * Decimal(min(n, cfg.full_candidates)) / Decimal(cfg.full_candidates)
    share_scalp = Decimal(len(scalp)) / Decimal(n)
    share_swing = Decimal(len(swing)) / Decimal(n)
    allowed_swing = swing if swing_executable else ()
    frac = plan * (share_scalp + (share_swing if swing_executable else zero))
    reasons = ["OK"] + (["SWING_EXECUTION_BLOCKED:" + swing_block] if swing and swing_block else [])
    if frac <= 0:
        return AllocationDecision(False, zero, share_scalp, share_swing, tuple(reasons[1:] + ["NO_EXECUTABLE_OPPORTUNITY"]), connected,
                                  scalp_symbols=(), swing_symbols=(), swing_blocked=swing_block, plan_fraction=plan)
    return AllocationDecision(True, frac, share_scalp, share_swing, tuple(reasons), connected, scalp_symbols=scalp,
                              swing_symbols=allowed_swing, swing_blocked=swing_block, plan_fraction=plan)


def capped_limit(budget: Decimal, decision: AllocationDecision) -> Decimal:
    """New-entry cap. Never above the operating amount; invest_fraction 0 gives 0 (no new automatic buy)."""
    return min(budget, budget * decision.invest_fraction)
