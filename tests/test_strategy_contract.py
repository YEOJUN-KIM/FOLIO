"""LEARN-01 L2 tests: DB-free, synthetic. Contract is pure; existing defaults are only described, never changed."""
import unittest
from dataclasses import FrozenInstanceError
from datetime import timedelta
from decimal import Decimal as D

from auto_trader import strategy_contract as sc
from auto_trader.ml import backtest, baseline_learning
from auto_trader.ml.backtest import Config, config_from_contract
from auto_trader.ml.baseline_learning import LearningConfig
from auto_trader.paper_mvp import DEFAULT_EXIT, PAPER_CONTRACT


class ContractTests(unittest.TestCase):
    def test_backtest_profile_matches_existing_defaults(self):
        c = sc.from_backtest_config(Config())
        self.assertEqual((c.ma_short, c.ma_long), (10, 40))
        self.assertEqual((c.exit.take_profit_pct, c.exit.stop_loss_pct, c.exit.max_holding_days), (D(4), D(2), 3))
        self.assertEqual((c.cooldown_minutes, c.daily_order_limit, c.trading_start, c.trading_end), (10, 0, '08:00', '20:00'))
        self.assertEqual(c.execution, 'next_open')
        self.assertEqual(c.cost.round_trip_bps, D('0.00015') * 2 * 10000 + D('0.002') * 10000 + D('0.0005') * 2 * 10000)

    def test_paper_and_learning_profiles_differ_explicitly(self):
        p = sc.from_paper_default_exit(DEFAULT_EXIT)
        self.assertEqual((p.exit.take_profit_pct, p.exit.stop_loss_pct, p.exit.max_holding_days), (D(10), D(5), 20))
        self.assertEqual((p.execution, p.daily_order_limit, p.ma_short), ('quote', 0, None))
        d = sc.diff(sc.from_backtest_config(Config()), p)
        self.assertIn('exit', d)
        self.assertIn('execution', d)
        l = sc.from_learning_config(LearningConfig())
        self.assertEqual((l.label_horizon_seconds, l.max_entry_delay_seconds, l.cost.round_trip_bps), (1200, 300, D(30)))
        self.assertFalse(l.cost.verified)

    def test_strategy17_row_is_explicitly_different_and_not_guessed(self):
        row = dict(short_period=10, long_period=40, take_profit_rate=4, stop_loss_rate=2, max_holding_days=3,
                   cooldown_minutes=60, daily_order_limit=30, trading_start='09:00', trading_end='15:30')
        c = sc.from_strategy17_row(row)
        d = sc.diff(sc.from_backtest_config(Config()), c)
        self.assertEqual(set(d) - {'cost', 'execution'}, {'cooldown_minutes', 'daily_order_limit', 'trading_start', 'trading_end'})
        self.assertIsNone(sc.from_strategy17_row({}).exit)          # missing stays undefined

    def test_immutable_and_id_reproducible(self):
        a, b = sc.from_backtest_config(Config()), sc.from_backtest_config(Config())
        self.assertEqual(a.contract_id, b.contract_id)
        with self.assertRaises(FrozenInstanceError):
            a.cooldown_minutes = 1
        self.assertNotEqual(a.contract_id, a.with_changes(cooldown_minutes=11).contract_id)
        self.assertNotEqual(a.contract_id, a.with_changes(source='other').contract_id)
        self.assertEqual(sc.ExitRule(4, 2, 3), sc.ExitRule(D('4.0'), D('2.00'), 3))

    def test_validation_rejects_bad_values(self):
        bad = [lambda: sc.ExitRule(0, 2, 3), lambda: sc.ExitRule(4, 2, 0), lambda: sc.ExitRule('x', 2, 3),
               lambda: sc.ExitRule(float('nan'), 2, 3),
               lambda: sc.StrategyContract('s', ma_short=40, ma_long=10), lambda: sc.StrategyContract('s', ma_short=10),
               lambda: sc.StrategyContract('s', cooldown_minutes=-1), lambda: sc.StrategyContract('s', trading_start='25:00'),
               lambda: sc.StrategyContract('s', trading_start='15:00', trading_end='09:00'),
               lambda: sc.StrategyContract('s', execution='market'), lambda: sc.StrategyContract(''),
               lambda: sc.CostModel(D('0.1')), lambda: sc.CostModel(D(1), D(1), D(1), D(30)),
               lambda: sc.CostModel(flat_round_trip_bps=-1)]
        for f in bad:
            with self.assertRaises(sc.ContractError):
                f()

    def test_research_result_is_never_promotable(self):
        c = sc.from_backtest_config(Config())
        full = sc.DataEvidence(True, True, True, True)
        r = sc.ResearchResult(c, full, {}, research_only=False)      # cannot opt out, even with full evidence
        self.assertTrue(r.research_only)
        self.assertFalse(r.promotion_allowed)
        self.assertEqual(r.grade, sc.RESEARCH_ONLY)
        with self.assertRaises(sc.ResearchOnlyError):
            sc.assert_promotable(r)

    def test_formal_gate_not_relaxed(self):
        c = sc.from_backtest_config(Config())

        class Run:
            def __init__(self, ev):
                self.contract, self.evidence, self.research_only, self.data_grade = c, ev, False, sc.FORMAL
                self.promotion_basis, self.artifact_contract_id = 'user-approved formal run', c.contract_id
        self.assertEqual(sc.DataEvidence().missing(), ('universe_point_in_time', 'prices_adjusted', 'calendar_verified', 'cost_verified'))
        self.assertEqual(sc.data_grade(sc.DataEvidence()), sc.RESEARCH_ONLY)
        for ev in (sc.DataEvidence(), sc.DataEvidence(True, True, True, False), sc.DataEvidence(False, True, True, True)):
            with self.assertRaises(sc.ResearchOnlyError):
                sc.assert_promotable(Run(ev))
        ok = sc.DataEvidence(True, True, True, True)
        self.assertEqual(sc.data_grade(ok), sc.FORMAL)
        with self.assertRaises(sc.ResearchOnlyError) as cm:               # fully 'proven' by plain attributes: still closed (fail closed)
            sc.assert_promotable(Run(ok))
        self.assertIn('closed', str(cm.exception))
        with self.assertRaises(sc.ContractError):
            sc.assert_promotable(object())

    def test_existing_defaults_unchanged(self):
        self.assertEqual(DEFAULT_EXIT, dict(stop_pct=5, take_pct=10, max_days=20))
        self.assertEqual(LearningConfig().horizon, timedelta(minutes=20))
        self.assertEqual(Config().cooldown_minutes, 10)



class IntegrationTests(unittest.TestCase):
    """The same explicit contract drives backtest / learning / PAPER setup; existing profiles stay different on purpose."""

    def full(self):
        return sc.strategy17_research_profile().with_changes(
            execution='next_open', cost=sc.CostModel(D('0.00015'), D('0.002'), D('0.0005')),
            label_horizon_seconds=1200, max_entry_delay_seconds=300)

    def test_same_contract_same_values_in_backtest_engine_and_learning(self):
        c = self.full()
        cfg = config_from_contract(c)
        self.assertEqual((cfg.short_period, cfg.long_period, cfg.take_profit_rate, cfg.stop_loss_rate, cfg.max_holding_days),
                         (10, 40, D(4), D(2), 3))
        self.assertEqual((cfg.cooldown_minutes, cfg.daily_order_limit, cfg.trading_start, cfg.trading_end), (60, 30, '09:00', '15:30'))
        self.assertEqual(sc.from_backtest_config(cfg).with_changes(source=c.source, label_horizon_seconds=1200,
                                                                   max_entry_delay_seconds=300), c)
        self.assertEqual(sc.engine_kwargs(c), dict(short_period=10, long_period=40, take_profit_rate=D(4), stop_loss_rate=D(2),
                                                    max_holding_days=3, cooldown_minutes=60, daily_order_limit=30,
                                                    trading_start='09:00', trading_end='15:30'))
        lc = baseline_learning.config_from_contract(c.with_changes(execution='next_observation'))
        self.assertEqual((lc.horizon, lc.max_entry_delay, lc.cost_bps), (timedelta(minutes=20), timedelta(minutes=5), D(33)))
        self.assertEqual(c.cost.round_trip_bps, D(33))      # backtest itemised cost == learning bps from the same contract

    def test_engine_kwargs_really_configure_the_engine(self):
        from auto_trader.paper import PaperBroker
        from auto_trader.simulator import MarketSimulator
        from auto_trader.strategy import MovingAverageEngine
        m = MarketSimulator()
        e = MovingAverageEngine(m, PaperBroker(m))
        e.configure(interval_seconds=60, order_quantity=1, target_symbols=[], **sc.engine_kwargs(self.full()))
        self.assertEqual((e.short_period, e.long_period, e.take_profit_rate, e.stop_loss_rate, e.max_holding_days),
                         (10, 40, D(4), D(2), 3))
        self.assertEqual((e.cooldown_minutes, e.daily_order_limit, e.trading_start.strftime('%H:%M'), e.trading_end.strftime('%H:%M')), (60, 30, '09:00', '15:30'))

    def test_paper_activation_uses_the_contract_with_unchanged_values(self):
        """Real `PaperMvp._activate` on a DB-free stand-in (real engine + in-memory broker; no DB, no network, no run)."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from auto_trader import paper_mvp
        from auto_trader.paper import PaperBroker
        from auto_trader.risk import AutoLimits
        from auto_trader.simulator import MarketSimulator
        from auto_trader.strategy import MovingAverageEngine
        self.assertEqual(PAPER_CONTRACT, sc.from_paper_default_exit(DEFAULT_EXIT))
        self.assertEqual(sc.engine_kwargs(PAPER_CONTRACT), dict(take_profit_rate=D(10), stop_loss_rate=D(5), max_holding_days=20,
                                                                 daily_order_limit=0))
        m = MarketSimulator()
        eng = MovingAverageEngine(m, PaperBroker(m))
        before = (eng.short_period, eng.long_period, eng.cooldown_minutes, eng.trading_start, eng.trading_end)
        eng._last_order_at['005930'] = 'kept'
        limits = AutoLimits(max_total_investment=D(5000000))
        released = []
        fake = SimpleNamespace(engine=eng, auto_limits=lambda s: limits, _legacy=None, _capture_legacy=lambda: {'x': 1},
                               broker=SimpleNamespace(risk_manager=SimpleNamespace(auto_limits=None)),
                               _release=lambda: released.append(1), _log=lambda *a, **k: None)
        with patch('auto_trader.paper.connect', side_effect=AssertionError('DB')):
            paper_mvp.PaperMvp._activate(fake, SimpleNamespace(budget=5000000))
        self.assertEqual((eng.take_profit_rate, eng.stop_loss_rate, eng.max_holding_days, eng.daily_order_limit), (D(10), D(5), 20, 0))
        self.assertEqual((eng.sizing_mode, eng.order_amount, eng.strategy_name), ('AMOUNT', D(5000000), 'PAPER-MVP Scout'))
        self.assertEqual((eng.short_period, eng.long_period, eng.cooldown_minutes, eng.trading_start, eng.trading_end), before)
        self.assertEqual(eng._last_order_at.get('005930'), 'kept')            # cooldown survives a restart
        self.assertFalse(eng.count_sells_in_daily_limit)
        self.assertIs(fake.broker.risk_manager.auto_limits, limits)
        self.assertEqual((fake._legacy, released), ({'x': 1}, []))
        with patch.object(MovingAverageEngine, 'configure', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                paper_mvp.PaperMvp._activate(fake, SimpleNamespace(budget=5000000))
        self.assertEqual(released, [1])                                       # failed activation releases the run

    def test_existing_differences_stay_explicit_and_ids_reproduce(self):
        bt, paper, learn = sc.from_backtest_config(Config()), PAPER_CONTRACT, sc.from_learning_config(LearningConfig())
        self.assertEqual(sc.diff(bt, paper)['exit'][0]['take_profit_pct'], '4')
        self.assertEqual((bt.cost.round_trip_bps, learn.cost.round_trip_bps), (D(33), D(30)))
        self.assertEqual(backtest.replay.__module__, backtest.__name__)
        self.assertEqual(self.full().contract_id, self.full().contract_id)
        self.assertNotEqual(self.full().contract_id, bt.contract_id)
        self.assertNotEqual(sc.strategy17_research_profile().contract_id, sc.from_strategy17_row(sc.STRATEGY17_RESEARCH_ROW).contract_id)

    def test_contract_id_recorded_by_backtest_and_learning_results(self):
        res = baseline_learning.run([], LearningConfig())
        self.assertEqual(res['contract_id'], sc.from_learning_config(LearningConfig()).contract_id)
        self.assertEqual(res['promotion'], 'NONE')

    def test_refusals_do_not_guess(self):
        with self.assertRaises(sc.ContractError):
            config_from_contract(sc.from_learning_config(LearningConfig()))          # flat bps cannot be itemised
        with self.assertRaises(sc.ContractError):
            config_from_contract(PAPER_CONTRACT)                                      # PAPER 'quote' is not a replay model
        self.assertIn('quote', sc.EXECUTION_NOTES)
        self.assertEqual(set(sc.EXECUTION_NOTES), set(sc.EXECUTIONS))
        self.assertEqual(sc.from_backtest_config(Config(execution='close')).execution, 'close')


class SavedStrategyLinkTests(unittest.TestCase):
    """LEARN-01C: saved strategy row -> contract -> replay Config -> replay/report id. Synthetic rows only, no DB."""

    def row(self, **kw):
        from datetime import time
        base = dict(id=17, name='s17', short_period=10, long_period=40, take_profit_rate=D('4.00'), stop_loss_rate=D('2.00'),
                    max_holding_days=3, cooldown_minutes=60, daily_order_limit=30, trading_start=time(9, 0), trading_end=time(15, 30),
                    order_amount=D('500000'), sizing_mode='AMOUNT', order_quantity=2, symbol='005930')
        return {**base, **kw}

    def old_overlay(self, row, base):        # the pre-LEARN-01C main() logic, kept here as the reference behaviour
        from dataclasses import asdict
        fields = {k: row[k] for k in asdict(base) if k in row}
        for k in ('trading_start', 'trading_end'):
            fields[k] = fields[k].strftime('%H:%M')
        return Config(**{**asdict(base), **fields})

    def test_row_to_config_equals_previous_overlay_and_keeps_non_contract_fields(self):
        base = Config(fee_rate=D('0.0001'), sell_tax_rate=D('0.0018'), slippage_rate=D('0.0003'), execution='close', risk_enabled=False)
        cfg = backtest.config_from_strategy_row(self.row(), base)
        self.assertEqual(cfg, self.old_overlay(self.row(), base))
        self.assertEqual((cfg.execution, cfg.fee_rate, cfg.risk_enabled, cfg.order_amount, cfg.order_quantity),
                         ('close', D('0.0001'), False, D('500000'), 2))
        self.assertEqual(sc.diff(sc.from_backtest_config(cfg), sc.strategy17_research_profile()).keys() - {'cost', 'execution'}, set())

    def test_row_missing_fields_keep_base_and_bad_rows_are_rejected(self):
        cfg = backtest.config_from_strategy_row({'short_period': 5, 'long_period': 20}, Config())
        self.assertEqual((cfg.short_period, cfg.long_period, cfg.cooldown_minutes, cfg.trading_start), (5, 20, 10, '08:00'))
        for bad in (self.row(short_period=40, long_period=10), self.row(take_profit_rate=0), self.row(max_holding_days=0)):
            with self.assertRaises(sc.ContractError):
                backtest.config_from_strategy_row(bad, Config())

    def test_replay_report_id_equals_row_contract_and_engine_gets_same_values(self):
        from dataclasses import replace
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from zoneinfo import ZoneInfo
        from auto_trader.ml.data_pipeline import RawCandle
        from auto_trader.strategy import MovingAverageEngine
        start = datetime(2026, 10, 2, 10, tzinfo=ZoneInfo('Asia/Seoul'))
        rows = [RawCandle('TOSS', '005930', '1m', start + timedelta(minutes=i), start + timedelta(minutes=i + 1, seconds=2),
                          start + timedelta(minutes=i + 1, seconds=2), D(p), D(p), D(p), D(p), D(1))
                for i, p in enumerate([10, 9, 8, 10, 12, 14, 13, 12, 10])]
        cfg = replace(backtest.config_from_strategy_row(self.row(), Config()), short_period=2, long_period=3)   # short data only
        seen, orig = {}, MovingAverageEngine.configure

        def spy(self_, **kw):
            seen.update(kw)
            return orig(self_, **kw)
        with patch.object(MovingAverageEngine, 'configure', spy), patch('auto_trader.paper.connect', side_effect=AssertionError('DB')):
            res = backtest.replay(rows, cfg)
            res2 = backtest.replay(rows, cfg, 'cash')
        self.assertEqual(res['contract_id'], sc.from_backtest_config(cfg).contract_id)
        self.assertEqual(res['contract_id'], res2['contract_id'])
        self.assertEqual((seen['cooldown_minutes'], seen['daily_order_limit'], seen['trading_start'], seen['trading_end'],
                          seen['take_profit_rate'], seen['stop_loss_rate'], seen['max_holding_days']),
                         (60, 30, '09:00', '15:30', D(4), D(2), 3))
        zero = replace(cfg, fee_rate=D(0), sell_tax_rate=D(0), slippage_rate=D(0))
        with patch('auto_trader.paper.connect', side_effect=AssertionError('DB')):
            self.assertNotEqual(backtest.replay(rows, zero)['contract_id'], res['contract_id'])      # cost change -> new id
        self.assertNotEqual(res['contract_id'], sc.from_backtest_config(Config()).contract_id)

    def test_paper_does_not_take_ma_cooldown_hours_or_strategy17_values(self):
        import inspect
        from auto_trader import paper_mvp
        kw = sc.engine_kwargs(PAPER_CONTRACT)
        self.assertTrue(set(kw).isdisjoint({'short_period', 'long_period', 'cooldown_minutes', 'trading_start', 'trading_end'}))
        self.assertEqual(kw, dict(take_profit_rate=D(10), stop_loss_rate=D(5), max_holding_days=20, daily_order_limit=0))
        src = inspect.getsource(paper_mvp)
        self.assertNotIn('strategy17', src)
        self.assertNotEqual(sc.engine_kwargs(sc.strategy17_research_profile()), kw)

    def test_learning_semantics_and_refusals(self):
        c = sc.strategy17_research_profile().with_changes(cost=sc.CostModel(D('0.00015'), D('0.002'), D('0.0005')),
                                                          label_horizon_seconds=1200, max_entry_delay_seconds=300)
        lc = baseline_learning.config_from_contract(c.with_changes(execution='next_observation'))
        self.assertEqual(lc.cost_bps, D(33))
        for ex in ('close', 'quote', 'next_open'):
            with self.assertRaises(sc.ContractError):
                baseline_learning.config_from_contract(c.with_changes(execution=ex))
        res = baseline_learning.run([], lc)
        self.assertEqual((res['promotion'], res['promotion_allowed'], res['data_grade']), ('NONE', False, sc.RESEARCH_ONLY))
        self.assertIn('fixed horizon', res['label_semantics']['exit'])
        self.assertFalse(res['config']['cost_bps_verified'])


class PromotionGateTests(unittest.TestCase):
    """LEARN-01-FIX (1): the formal gate fails closed; strings / missing fields / ambiguous values never promote."""

    def run_obj(self, **kw):
        from types import SimpleNamespace
        c = sc.from_backtest_config(Config())
        base = dict(contract=c, evidence=sc.DataEvidence(True, True, True, True), research_only=False, data_grade=sc.FORMAL,
                    promotion_basis='user-approved formal run', artifact_contract_id=c.contract_id)
        return SimpleNamespace(**{**base, **kw}), c

    def test_complete_explicit_formal_run_is_still_refused_until_a_trusted_manifest_check_exists(self):
        """Free text, a copied contract id, research_only=False, 'FORMAL' and True flags are self-declared: no formal path is open."""
        r, c = self.run_obj()
        with self.assertRaises(sc.ResearchOnlyError) as cm:
            sc.assert_promotable(r)
        self.assertIn('trusted manifest verification is not implemented', str(cm.exception))
        for basis in ('user-approved formal run', 'APPROVED BY OWNER 2026-12-15', 'x'):
            for copied in (c.contract_id,):
                r2, _ = self.run_obj(promotion_basis=basis, artifact_contract_id=copied)
                with self.assertRaises(sc.ResearchOnlyError):
                    sc.assert_promotable(r2)
        # nothing in the module accepts: no return path and no helper that could be used to build an approval
        import inspect
        self.assertNotIn('return contract', inspect.getsource(sc.assert_promotable))

    def test_research_only_true_is_never_ignored(self):
        r, _ = self.run_obj(research_only=True)
        with self.assertRaises(sc.ResearchOnlyError):
            sc.assert_promotable(r)

    def test_ambiguous_or_missing_promotion_inputs_are_refused(self):
        for kw in (dict(research_only='false'), dict(research_only=0), dict(research_only=None), dict(data_grade=sc.RESEARCH_ONLY),
                   dict(data_grade='formal'), dict(data_grade=None), dict(promotion_basis=''), dict(promotion_basis=None),
                   dict(artifact_contract_id='sc-other'), dict(artifact_contract_id=None)):
            r, _ = self.run_obj(**kw)
            with self.assertRaises(sc.ContractError, msg=str(kw)):
                sc.assert_promotable(r)
        from types import SimpleNamespace
        r, c = self.run_obj()
        for missing in ('research_only', 'data_grade', 'promotion_basis', 'artifact_contract_id'):
            d = {k: v for k, v in vars(r).items() if k != missing}
            with self.assertRaises(sc.ContractError, msg=missing):
                sc.assert_promotable(SimpleNamespace(**d))

    def test_string_false_evidence_cannot_pass(self):
        for bad in ('false', 'False', 'no', '', 'true', 1, 0, None):
            with self.assertRaises(sc.ContractError, msg=repr(bad)):
                sc.DataEvidence(bad, bad, bad, bad)
        r, c = self.run_obj()
        ev = sc.DataEvidence(True, True, True, True)
        object.__setattr__(ev, 'prices_adjusted', 'false')            # smuggled in after construction: still not `is True`
        self.assertEqual(ev.missing(), ('prices_adjusted',))
        r.evidence = ev
        with self.assertRaises(sc.ResearchOnlyError):
            sc.assert_promotable(r)
        object.__setattr__(ev, 'prices_adjusted', 1)
        self.assertEqual(ev.missing(), ('prices_adjusted',))

    def test_research_result_still_cannot_be_promoted_and_has_no_path_to_formal(self):
        c = sc.from_backtest_config(Config())
        rr = sc.ResearchResult(c, sc.DataEvidence(True, True, True, True), {}, research_only=False)
        with self.assertRaises(sc.ResearchOnlyError):
            sc.assert_promotable(rr)
        self.assertEqual((rr.research_only, rr.grade, rr.promotion_allowed), (True, sc.RESEARCH_ONLY, False))


class LearningModelTests(unittest.TestCase):
    """LEARN-01-FIX (2): precision kept, entry/exit models explicit and different, cost deducted once."""

    def test_20m_and_20m59s_are_different_contracts_and_round_trip(self):
        a = sc.from_learning_config(LearningConfig(horizon=timedelta(minutes=20)))
        b = sc.from_learning_config(LearningConfig(horizon=timedelta(minutes=20, seconds=59)))
        self.assertNotEqual(a.contract_id, b.contract_id)
        self.assertEqual(b.label_horizon_seconds, 1259)
        self.assertEqual(baseline_learning.config_from_contract(b).horizon, timedelta(minutes=20, seconds=59))
        d = sc.from_learning_config(LearningConfig(max_entry_delay=timedelta(minutes=5, seconds=30)))
        self.assertEqual(baseline_learning.config_from_contract(d).max_entry_delay, timedelta(minutes=5, seconds=30))
        with self.assertRaises(sc.ContractError):
            sc.from_learning_config(LearningConfig(horizon=timedelta(seconds=1.5)))

    def test_learning_entry_model_is_not_the_backtest_next_open(self):
        learn = sc.from_learning_config(LearningConfig())
        self.assertEqual(learn.execution, 'next_observation')
        self.assertIn('execution', sc.diff(sc.from_backtest_config(Config()), learn))
        self.assertIn('NOT a bar open', sc.EXECUTION_NOTES['next_observation'])
        with self.assertRaises(sc.ContractError):
            baseline_learning.config_from_contract(learn.with_changes(execution='next_open'))     # backtest model, not modelled
        with self.assertRaises(sc.ContractError):
            config_from_contract(sc.strategy17_research_profile().with_changes(
                execution='next_observation', cost=sc.CostModel(D('0.00015'), D('0.002'), D('0.0005'))))   # learning model, not replayable

    def record(self, path, **kw):
        from datetime import datetime, timezone
        at = datetime(2026, 10, 2, 1, 0, tzinfo=timezone.utc)
        return dict(candidate_id='c1', symbol='005930', strategy_kind='SCALP', baseline_action='BUY', decision_at=at, available_at=at,
                    provenance=baseline_learning.RECORDED, universe_pit=True, price_basis='ADJUSTED', calendar_verified=True,
                    features={}, path=path, realized_net_return=None, **kw)

    def path(self, exit_price=11):
        from datetime import datetime, timezone
        at = datetime(2026, 10, 2, 1, 0, tzinfo=timezone.utc)
        return [(at + timedelta(minutes=4, seconds=30), 10), (at + timedelta(minutes=24, seconds=30), exit_price)]

    def test_entry_is_any_observation_within_delay_and_cost_is_deducted_once(self):
        rows, why = baseline_learning.prepare([self.record(self.path())], LearningConfig())     # entry 4m30s after: allowed here
        self.assertEqual((len(rows), why), (1, {}))
        self.assertAlmostEqual(rows[0]['net_return'], 11 / 10 - 1 - 0.003)                       # 30bp once, not per leg
        rows, _ = baseline_learning.prepare([self.record(self.path())], LearningConfig(cost_bps=D(0)))
        self.assertAlmostEqual(rows[0]['net_return'], 0.1)
        rows, _ = baseline_learning.prepare([self.record(self.path())], LearningConfig(cost_bps=D(33)))
        self.assertAlmostEqual(rows[0]['net_return'], 0.1 - 0.0033)
        rows, why = baseline_learning.prepare([self.record(self.path())], LearningConfig(max_entry_delay=timedelta(minutes=4)))
        self.assertEqual((rows, why), ([], {'NO_ENTRY_PRICE': 1}))

    def test_result_fingerprints_cover_code_price_path_and_cost(self):
        a = baseline_learning.run([self.record(self.path(11))], LearningConfig())
        b = baseline_learning.run([self.record(self.path(12))], LearningConfig())      # only the price path differs
        self.assertNotEqual(a['input_hash'], b['input_hash'])
        self.assertEqual(a['input_hash'], baseline_learning.run([self.record(self.path(11))], LearningConfig())['input_hash'])
        self.assertEqual(a['code_sha256'], baseline_learning.code_sha256())
        self.assertEqual((a['data_grade'], a['promotion_allowed'], a['research_only'], a['promotion']), (sc.RESEARCH_ONLY, False, True, 'NONE'))
        zero = baseline_learning.run([self.record(self.path(11))], LearningConfig(cost_bps=D(0)))
        self.assertNotEqual(a['contract_id'], zero['contract_id'])

    def test_code_fingerprint_fails_closed(self):
        with self.assertRaises(sc.ContractError):
            sc.code_fingerprint([])
        with self.assertRaises(sc.ContractError):
            sc.code_fingerprint(['Z:/definitely/missing/file.py'])
        import auto_trader.strategy_contract as mod
        self.assertEqual(sc.code_fingerprint([mod.__file__]), sc.code_fingerprint([mod.__file__]))


class StrategyRowOverlayTests(unittest.TestCase):
    """LEARN-01-FIX (3): partial rows overlay the base first, then validate; nothing falls back silently."""

    def test_partial_exit_row_is_honoured_not_dropped(self):
        cfg = backtest.config_from_strategy_row({'take_profit_rate': D(8)}, Config())
        self.assertEqual((cfg.take_profit_rate, cfg.stop_loss_rate, cfg.max_holding_days), (D(8), D(2), 3))
        cfg = backtest.config_from_strategy_row({'stop_loss_rate': D(1), 'max_holding_days': 5}, Config())
        self.assertEqual((cfg.take_profit_rate, cfg.stop_loss_rate, cfg.max_holding_days), (D(4), D(1), 5))
        with self.assertRaises(sc.ContractError):
            sc.from_strategy17_row({'take_profit_rate': 8})                        # direct partial exit: refused, not dropped
        self.assertEqual(backtest.config_from_strategy_row({'take_profit_rate': None}, Config()).take_profit_rate, D(4))   # NULL column = absent

    def test_row_execution_and_cost_are_honoured_or_refused(self):
        base = Config(fee_rate=D('0.0001'))
        cfg = backtest.config_from_strategy_row({'execution': 'close', 'slippage_rate': D('0.001'), 'sell_tax_rate': D('0.0018')}, base)
        self.assertEqual((cfg.execution, cfg.fee_rate, cfg.sell_tax_rate, cfg.slippage_rate), ('close', D('0.0001'), D('0.0018'), D('0.001')))
        self.assertEqual(sc.from_backtest_config(cfg).cost.round_trip_bps, (D('0.0001') * 2 + D('0.0018') + D('0.001') * 2) * 10000)
        for bad in ({'execution': 'quote'}, {'execution': 'market'}, {'execution': 'next_observation'}, {'fee_rate': 'x'},
                    {'slippage_rate': -1}, {'take_profit_rate': 'abc'}, {'short_period': 50}, {'trading_start': '25:00'},
                    {'trading_start': '16:00', 'trading_end': '09:00'}, {'take_profit_rate': 0}):
            with self.assertRaises(sc.ContractError, msg=str(bad)):
                backtest.config_from_strategy_row(bad, Config())

    def test_full_db_row_equals_overlay_and_keeps_non_contract_fields(self):
        from datetime import time
        row = dict(id=17, name='s17', short_period=10, long_period=40, take_profit_rate=D('4.00'), stop_loss_rate=D('2.00'),
                   max_holding_days=3, cooldown_minutes=60, daily_order_limit=30, trading_start=time(9, 0), trading_end=time(15, 30),
                   order_amount=D('500000'), sizing_mode='AMOUNT', order_quantity=2, symbol='005930', execution=None)
        cfg = backtest.config_from_strategy_row(row, Config(execution='close'))
        self.assertEqual((cfg.cooldown_minutes, cfg.daily_order_limit, cfg.trading_start, cfg.trading_end, cfg.execution, cfg.order_amount),
                         (60, 30, '09:00', '15:30', 'close', D('500000')))
        self.assertEqual(sc.from_backtest_config(cfg).contract_id,
                         sc.from_backtest_config(backtest.config_from_strategy_row(row, Config(execution='close'))).contract_id)


class ReplayTimingTests(unittest.TestCase):
    """LEARN-01-FIX (4)/(5): availability/expiry/monotonic-clock policy with point-in-time fixtures (synthetic, DB-free)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    START = datetime(2026, 10, 2, 10, tzinfo=ZoneInfo('Asia/Seoul'))
    PRICES = [10, 9, 8, 10, 12, 14, 13, 12, 10]           # MA(2/3) cross after the 10:05 bar -> signal observed at 10:06:02

    def rows(self, drop=(), avail=None):
        from datetime import timedelta
        from auto_trader.ml.data_pipeline import RawCandle
        avail = avail or {}
        out = []
        for i, p in enumerate(self.PRICES):
            if i in drop:
                continue
            at = avail.get(i) or self.START + timedelta(minutes=i + 1, seconds=2)
            out.append(RawCandle('TOSS', '005930', '1m', self.START + timedelta(minutes=i), at, at, D(p), D(p), D(p), D(p), D(1)))
        return out

    def at(self, minute, second):
        return self.START.replace(minute=minute, second=second)

    def go(self, rows, cfg=None):
        from dataclasses import replace
        from unittest.mock import patch
        cfg = cfg or replace(Config(), short_period=2, long_period=3, risk_enabled=False)
        with patch('auto_trader.paper.connect', side_effect=AssertionError('DB')):
            res = backtest.replay(rows, cfg)
        buys = [t for t in res['trades'] if t['side'] == 'BUY' and t['status'] == 'FILLED']
        stamps = [t['created_at'] for t in res['trades']]
        self.assertEqual(stamps, sorted(stamps), 'order times must never move backwards')
        for t in res['trades']:
            self.assertLessEqual(t['created_at'], t['observed_at'])        # never stamped later than it was processed
        return res, buys

    def test_normal_fill_is_stamped_at_processing_time_with_the_bar_open(self):
        res, buys = self.go(self.rows())
        self.assertEqual(len(buys), 1)
        self.assertTrue(buys[0]['created_at'].startswith('2026-10-02T10:08:02'))
        self.assertEqual(buys[0]['created_at'], buys[0]['observed_at'])
        self.assertEqual(D(buys[0]['price']).quantize(D('1')), D(12))        # open of the 10:07 bar (+ simulated slippage)

    def test_late_bar_collected_after_expiry_never_fills_and_clock_never_goes_back(self):
        late = self.rows(drop=(7,), avail={8: self.at(20, 2)})                 # signal 10:06:02, 10:08 bar only collected at 10:20
        res, buys = self.go(late)
        self.assertEqual(buys, [])
        self.assertEqual([t for t in res['trades'] if t['side'] == 'BUY'], [])
        self.assertEqual(res['summary']['unfilled_pending_signals'], 0)       # expired, not left pending

    def test_expiry_boundary_is_exact(self):
        res, buys = self.go(self.rows(avail={7: self.at(9, 2)}))               # arrives exactly 3:00 after acceptance -> still valid
        self.assertEqual(len(buys), 1)
        self.assertTrue(buys[0]['created_at'].startswith('2026-10-02T10:09:02'))
        res, buys = self.go(self.rows(drop=(8,), avail={7: self.at(9, 3)}))    # 3:01 -> expired, no fill
        self.assertEqual(buys, [])

    def test_out_of_order_availability_stays_monotonic(self):
        res, buys = self.go(self.rows(avail={7: self.at(9, 30)}))              # 10:08 bar is observed before the 10:07 bar
        self.assertEqual(len(buys), 1)
        self.assertTrue(buys[0]['created_at'].startswith('2026-10-02T10:09:02'))

    def test_past_kst_day_backfill_does_not_cancel_todays_pending_order(self):
        """R2 (c): a bar of an earlier KST day arriving while an order is pending is ignored; the order still fills on the next real bar."""
        from datetime import timedelta
        from auto_trader.ml.data_pipeline import RawCandle
        old_event = self.START - timedelta(days=1)
        got = self.at(7, 30)                                                   # collected between the signal (10:06:02) and the fill bar
        backfill = RawCandle('TOSS', '005930', '1m', old_event, got, got, D(9), D(9), D(9), D(9), D(1))
        res, buys = self.go(self.rows() + [backfill])
        base, base_buys = self.go(self.rows())
        self.assertEqual(len(base_buys), 1)
        self.assertEqual([(b['created_at'], b['price']) for b in buys], [(b['created_at'], b['price']) for b in base_buys])
        self.assertEqual(res['summary']['unfilled_pending_signals'], base['summary']['unfilled_pending_signals'])
        # a pending order is still never carried to a LATER KST day
        next_day = self.rows(drop=(7, 8))
        later = RawCandle('TOSS', '005930', '1m', self.START + timedelta(days=1), self.at(8, 2) + timedelta(days=1), self.at(8, 2) + timedelta(days=1),
                          D(12), D(12), D(12), D(12), D(1))
        self.assertEqual(self.go(next_day + [later])[1], [])

    def test_replay_result_carries_research_grade_hashes_and_cost_ids(self):
        from dataclasses import replace
        res, _ = self.go(self.rows())
        self.assertEqual((res['data_grade'], res['research_only'], res['promotion_allowed']), (sc.RESEARCH_ONLY, True, False))
        self.assertEqual(res['code_sha256'], backtest.code_sha256())
        self.assertEqual(res['input_sha256'], backtest.input_sha256(self.rows()))
        changed = self.rows()
        changed[3] = replace(changed[3], close_price=D(11))                    # one changed price in the path
        self.assertNotEqual(backtest.input_sha256(changed), res['input_sha256'])
        cfg = replace(Config(), short_period=2, long_period=3, risk_enabled=False)
        zero, _ = self.go(self.rows(), replace(cfg, fee_rate=D(0), sell_tax_rate=D(0), slippage_rate=D(0)))
        self.assertEqual((res['cost_model'], zero['cost_model']), ('itemised', 'zero_cost'))
        self.assertNotEqual(zero['contract_id'], res['contract_id'])

    def test_code_fingerprint_covers_the_real_engine(self):
        from pathlib import Path
        import auto_trader
        seen = []
        orig = sc.code_fingerprint
        from unittest.mock import patch
        with patch.object(sc, 'code_fingerprint', side_effect=lambda files: seen.extend(Path(f).name for f in files) or orig(files)):
            backtest.code_sha256()
        for name in ('backtest.py', 'engine.py', 'moving_average.py', 'exits.py', 'paper.py', 'strategy_contract.py', 'risk_policy.py'):
            self.assertIn(name, seen)


class MainWithMockDbTests(unittest.TestCase):
    """LEARN-01-FIX (6): `backtest.main` end to end on a mock DB and in-memory output (no DB, no files, no git, no network)."""

    def run_main(self, argv, strategy=None):
        import contextlib
        import io
        import json
        import sys
        from dataclasses import asdict
        from pathlib import Path
        from unittest.mock import patch
        helper = ReplayTimingTests()
        rows = helper.rows()
        written = {}

        class Cursor:
            def __init__(self, data): self.data = data
            def fetchone(self): return self.data[0] if self.data else None
            def fetchall(self): return self.data
            def __iter__(self): return iter(self.data)

        class Conn:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def execute(self, sql, params=()):
                if 'FROM live_strategies' in sql:
                    return Cursor([strategy] if strategy else [])
                if 'live_strategy_symbols' in sql:
                    return Cursor([{'symbol': '005930'}])
                if 'ml_data_quality_reports' in sql:
                    return Cursor([{'report_date': '2026-10-02', 'status': 'OK'}])
                return Cursor([])

        class Sink(io.StringIO):
            def __init__(self, name): super().__init__(); self.name = name
            def __enter__(self): return self
            def __exit__(self, *a): written[self.name] = self.getvalue(); return False

        out = io.StringIO()
        with patch.object(backtest, 'connect', lambda: Conn()), \
                patch.object(backtest, 'select_candles', lambda conn, **kw: [asdict(r) for r in rows]), \
                patch('auto_trader.paper.connect', side_effect=AssertionError('DB')), \
                patch.object(backtest.subprocess, 'run', lambda *a, **k: type('R', (), {'stdout': 'deadbeef\n'})()), \
                patch.object(Path, 'mkdir', lambda *a, **k: None), \
                patch.object(Path, 'write_text', lambda self, text, **k: written.__setitem__(self.name, text)), \
                patch.object(Path, 'open', lambda self, *a, **k: Sink(self.name)), \
                patch.object(sys, 'argv', ['backtest'] + argv), contextlib.redirect_stdout(out):
            backtest.main()
        return json.loads(written['report.json']), written, json.loads(out.getvalue())

    def test_report_markdown_and_stdout_are_research_only_with_hashes(self):
        report, written, printed = self.run_main(['--output', 'memory-only', '--no-risk'])
        self.assertEqual((report['data_grade'], report['promotion_allowed']), (sc.RESEARCH_ONLY, False))
        self.assertIn('universe_point_in_time', report['data_evidence_missing'])
        self.assertEqual(report['code_sha256'], backtest.code_sha256())
        self.assertEqual(report['data_sha256'], backtest.input_sha256(ReplayTimingTests().rows()))
        modes = {r['mode']: r for r in report['results']}
        self.assertEqual(modes['moving_average']['contract_id'], report['contract_id'])
        self.assertNotEqual(modes['moving_average_zero_cost']['contract_id'], report['contract_id'])
        self.assertEqual(modes['moving_average_zero_cost']['cost_model'], 'zero_cost')
        for r in report['results']:
            self.assertEqual((r['data_grade'], r['promotion_allowed']), (sc.RESEARCH_ONLY, False))
            self.assertEqual(r['code_sha256'], report['code_sha256'])
        md = written['summary.md']
        self.assertIn('Research only', md)
        self.assertIn('promotion NOT allowed', md)
        self.assertIn(report['contract_id'], md)
        self.assertEqual((printed['data_grade'], printed['promotion_allowed'], printed['contract_id']),
                         (sc.RESEARCH_ONLY, False, report['contract_id']))
        self.assertTrue(all('contract_id' in r and 'cost_model' in r for r in printed['results']))
        self.assertEqual({'report.json', 'input.json', 'summary.md'} <= set(written), True)

    def test_zero_configured_costs_do_not_abort_the_cli_and_keep_the_same_id(self):
        """R2 (d): costs already zero -> the zero-cost comparison IS the same contract (same id); non-zero costs still need a different id."""
        from types import SimpleNamespace
        from unittest.mock import patch
        zero = SimpleNamespace(paper_fee_rate=D(0), paper_sell_tax_rate=D(0), paper_slippage_rate=D(0))
        with patch.object(backtest, 'settings', zero):
            report, written, printed = self.run_main(['--output', 'memory-only', '--no-risk'])
        modes = {r['mode']: r for r in report['results']}
        self.assertEqual(modes['moving_average_zero_cost']['contract_id'], modes['moving_average']['contract_id'])
        self.assertEqual((modes['moving_average']['cost_model'], modes['moving_average_zero_cost']['cost_model']), ('zero_cost', 'zero_cost'))
        self.assertEqual(modes['moving_average_zero_cost']['contract_id'], report['contract_id'])
        self.assertEqual(printed['contract_id'], report['contract_id'])

    def test_stdout_markdown_and_csv_rows_carry_ids_costs_and_full_hashes(self):
        """R2 (e): stdout results, the markdown table rows and the csv rows each carry contract id, cost model, grade and FULL hashes."""
        report, written, printed = self.run_main(['--output', 'memory-only', '--no-risk'])
        for key in ('run_id', 'code_sha256', 'data_sha256'):
            self.assertEqual(printed[key], report[key])
        self.assertEqual(len(printed['code_sha256']), 64)
        for r in printed['results']:
            self.assertEqual((r['data_grade'], r['promotion_allowed']), (sc.RESEARCH_ONLY, False))
            self.assertEqual((len(r['code_sha256']), len(r['input_sha256'])), (64, 64))
            self.assertIn('cost_model', r)
        md = written['summary.md']
        self.assertIn(report['code_sha256'], md)                                 # full hash, not a prefix
        self.assertIn(report['data_sha256'], md)
        for r in report['results']:
            row = next(line for line in md.splitlines() if line.startswith(f'| {r["mode"]} |'))
            for needle in (r['contract_id'], r['cost_model'], r['code_sha256'], r['input_sha256'], sc.RESEARCH_ONLY, 'False'):
                self.assertIn(needle, row)
            lines = written[r['mode'] + '-equity.csv'].splitlines()
            self.assertGreater(len(lines), 2)                                  # header plus at least two data rows: every row is checked
            for col in ('contract_id', 'cost_model', 'input_sha256'):
                self.assertIn(col, lines[0])                                   # the header names the columns the rows must fill
            for line in lines[1:]:
                for needle in (r['contract_id'], r['cost_model'], r['input_sha256']):
                    self.assertIn(needle, line)

    def test_strategy_row_with_partial_exit_flows_into_the_report(self):
        report, _, _ = self.run_main(['--output', 'memory-only', '--strategy-id', '17'],
                                     strategy=dict(id=17, name='partial', take_profit_rate=D(8), symbol='005930'))
        self.assertEqual((report['strategy_id'], report['strategy_name']), (17, 'partial'))
        self.assertEqual(D(report['config']['take_profit_rate']), D(8))
        self.assertEqual(D(report['contract']['exit']['take_profit_pct']), D(8))
        self.assertEqual(report['promotion_allowed'], False)


if __name__ == '__main__':
    unittest.main()
