"""Stale balances, partial deployment and pacing of a single-order ladder."""
import asyncio
import logging
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, PropertyMock, patch

from test.hummingbot.strategy_v2.controllers.test_range_inventory_ladder_preflight_retry import (
    D,
    OWNED,
    _Harness,
    _make_mdp,
    _materialize,
    _resting,
    _terminate,
)

from hummingbot.connector.exchange_py_base import ExchangePyBase
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import TradeType
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy.strategy_v2_base import StrategyV2Base
from hummingbot.strategy_v2.executors.executor_orchestrator import ExecutorOrchestrator
from hummingbot.strategy_v2.executors.position_executor.data_types import PositionExecutorConfig
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction


# ================================ 1 + 7: the 12:58 replay (stale for several attempts)

class TestSpinReplay(_Harness):

    def _issue_then_stall(self):
        """Cancels close, the gate times out on a stale cache, the full plan issues, nothing
        materializes (the preflight drops it all). Returns (ctrl, mdp, balances, issued)."""
        ctrl, mdp, balances = self._sell_wave_setup()          # gate = 5 (pinned in the harness)
        self._full(ctrl, mdp, 2002.0)                          # refresh fires, gate holds
        actions = self._full(ctrl, mdp, 2008.0)                # gate timeout -> issue full plan
        issued = self._creates(actions)
        self.assertEqual(3, len(issued))
        return ctrl, mdp, balances, issued

    def test_a_stale_gate_never_spins_or_resizes_the_order(self):
        ctrl, mdp, balances, issued = self._issue_then_stall()
        for action in issued:
            ctrl.on_budget_preflight_result(action, "dropped")
        for t in range(2009, 2023):
            self.assertEqual([], self._full(ctrl, mdp, t))
        connector = mdp.get_connector.return_value
        self.assertEqual([], self._full(ctrl, mdp, 2023))  # recheck the cached balance
        self.assertEqual(2, connector._update_balances.call_count)
        balances["XMR"] = [D(OWNED), D(OWNED)]
        placed = self._full(ctrl, mdp, 2024)
        self.assertEqual([(D(p), D("0.353453")) for p in (350, 355, 360)],
                         [(a.executor_config.price, a.executor_config.amount) for a in placed])
        ctrl.executors_info = _materialize(placed)
        self.assertEqual([], self._full(ctrl, mdp, 2025))
        self.assertIsNone(ctrl._refresh_wave["sell"])

    def test_repair_recomputes_shares_after_the_purse_changes(self):
        ctrl, mdp, balances, issued = self._issue_then_stall()
        for action in issued:
            ctrl.on_budget_preflight_result(action, "dropped")
        ctrl._state["owned_base"] = "1.5"
        balances["XMR"] = [D("1.5"), D("1.5")]
        actions = self._full(ctrl, mdp, 2023)
        self.assertEqual([(D(p), D("0.5")) for p in (350, 355, 360)],
                         [(a.executor_config.price, a.executor_config.amount) for a in actions])

    def test_occupied_shares_are_neither_resized_nor_given_to_siblings(self):
        ctrl, mdp, balances, issued = self._issue_then_stall()
        balances["XMR"] = [D(OWNED), D(OWNED)]
        ctrl.executors_info = _materialize(issued)
        for executor, fraction in zip(ctrl.executors_info, ("0.38", "0.40", "0.81")):
            executor.config.amount *= D(fraction)
        self.assertEqual([], self._full(ctrl, mdp, 2009))
        self.assertEqual(3, len(ctrl._resting_side_book(TradeType.SELL)))
        self.assertIsNone(ctrl._refresh_wave["sell"])

    def test_no_resize_before_or_after_settlement(self):
        ctrl, mdp, balances, issued = self._issue_then_stall()
        balances["XMR"] = [D(OWNED), D(OWNED)]
        settled = self._full(ctrl, mdp, 2009)
        self.assertEqual(3, len(settled))
        for action in issued + settled:
            self.assertTrue(action.executor_config.single_order)
            self.assertIsNone(action.min_fill_ratio)
            self.assertEqual(D("0.353453"), action.executor_config.amount)


# ================================ 6: under-deployment watchdog backstop

class TestUnderdeployedWatchdog(_Harness):

    def _underdeployed_ctrl(self, **overrides):
        # One resting sell holds 0.1 XMR; ~0.9 XMR sits free in the wallet (>= one $5 level at
        # ~335) -- an under-deployed side with idle fundable budget and no pending wave.
        balances = {"XMR": [D("1.0"), D("0.9")], "USDT": [D(0), D(0)]}
        mdp = _make_mdp(balances=balances)
        ctrl = self._build(mdp, underdeployed_watchdog_seconds=300, **overrides)
        self._init_state(ctrl, owned_quote=0, owned_base="1.0", seed_value=400)
        ctrl.executors_info = [_resting("sell_350", TradeType.SELL, "350", "0.1", "live0")]
        self._prime(ctrl, mdp, 1000.0)
        ctrl._side_underdeployed_since = {"buy": None, "sell": None}
        return ctrl, mdp, balances

    @staticmethod
    def _tick(ctrl, mdp, t):
        import asyncio
        mdp.time.return_value = t
        asyncio.run(ctrl.update_processed_data())

    def test_fires_after_window_and_forces_recenter(self):
        ctrl, mdp, balances = self._underdeployed_ctrl()
        self._tick(ctrl, mdp, 1000.0)                          # first observation, arm timer
        self.assertEqual(1000.0, ctrl._side_underdeployed_since["sell"])
        self.assertEqual([], self._events(ctrl, "range_ladder_underdeployed_watchdog_fired"))

        self._tick(ctrl, mdp, 1200.0)                          # 200s < 300s -> not yet
        self.assertEqual([], self._events(ctrl, "range_ladder_underdeployed_watchdog_fired"))

        # Fire/skip loop fix rule 4 (2026-07-12): the FIRST fire of an episode forces a
        # fresh balance snapshot and defers the re-center by the grace window.
        self._tick(ctrl, mdp, 1301.0)                          # 301s >= 300s -> refresh gate
        self.assertEqual([], self._events(ctrl, "range_ladder_underdeployed_watchdog_fired"))
        self.assertEqual(1, len(self._events(
            ctrl, "range_ladder_underdeployed_balance_refresh_requested")))

        self._tick(ctrl, mdp, 1307.0)                          # persists on fresh data -> fire
        fired = self._events(ctrl, "range_ladder_underdeployed_watchdog_fired")
        self.assertEqual(1, len(fired))
        self.assertEqual("sell", fired[0].kwargs["side"])
        self.assertTrue(ctrl._sell_side_dirty)
        self.assertEqual("underdeployed_watchdog", ctrl._sell_dirty_reason)

    def test_yields_while_a_wave_is_pending(self):
        ctrl, mdp, balances = self._underdeployed_ctrl()
        # An unresolved refresh wave owns the side: the reconciliation/cap must stay meaningful.
        ctrl._refresh_wave["sell"] = ctrl._new_wave_record(1000.0, D("0.5"), {"x"})
        self._tick(ctrl, mdp, 1000.0)
        self._tick(ctrl, mdp, 1400.0)
        self.assertEqual([], self._events(ctrl, "range_ladder_underdeployed_watchdog_fired"))
        self.assertIsNone(ctrl._side_underdeployed_since["sell"])

    def test_does_not_fire_when_fully_deployed(self):
        # No free budget beyond one small level -> not under-deployed.
        balances = {"XMR": [D("1.0"), D("0.00001")], "USDT": [D(0), D(0)]}
        mdp = _make_mdp(balances=balances)
        ctrl = self._build(mdp, underdeployed_watchdog_seconds=300)
        self._init_state(ctrl, owned_quote=0, owned_base="1.0", seed_value=400)
        ctrl.executors_info = [_resting("sell_350", TradeType.SELL, "350", "0.99999", "live0")]
        self._prime(ctrl, mdp, 1000.0)
        ctrl._side_underdeployed_since = {"buy": None, "sell": None}
        self._tick(ctrl, mdp, 1000.0)
        self._tick(ctrl, mdp, 1400.0)
        self.assertEqual([], self._events(ctrl, "range_ladder_underdeployed_watchdog_fired"))
        self.assertIsNone(ctrl._side_underdeployed_since["sell"])


class TestBackstopChain(_Harness):
    def test_owed_levels_outlive_the_cancel_wave(self):
        ctrl, mdp, balances = self._sell_wave_setup(post_cancel_balance_timeout_seconds=0,
                                                    reconcile_max_attempts=1)
        actions = self._full(ctrl, mdp, 2002)
        self.assertEqual(3, len(actions))
        for action in actions:
            ctrl.on_budget_preflight_result(action, "dropped")
        balances["XMR"] = [D(OWNED), D(OWNED)]
        ctrl.config.enable_sells = False
        self.assertEqual([], self._full(ctrl, mdp, 2910))
        self.assertIsNone(ctrl._refresh_wave["sell"])
        ctrl.config.enable_sells = True
        rebuilt = self._full(ctrl, mdp, 2911)
        self.assertEqual([(D(p), D("0.353453")) for p in (350, 355, 360)],
                         [(a.executor_config.price, a.executor_config.amount) for a in rebuilt])
        ctrl.executors_info = _materialize(rebuilt)
        self.assertEqual([], self._full(ctrl, mdp, 2912))
        self.assertIsNone(ctrl._refresh_wave["sell"])

    def test_stranded_fragment_recovers_via_underdeployed_watchdog(self):
        # The post-TTL 2026-07-08 shape reconstructed directly: fragments hold the side
        # non-empty (defeating the empty-side watchdog) while most inventory sits free.
        balances = {"XMR": [D("1.06"), D("0.91")], "USDT": [D(0), D(0)]}
        mdp = _make_mdp(balances=balances)
        ctrl = self._build(mdp)
        self._init_state(ctrl, owned_quote=0, owned_base="1.06", seed_value=400)
        frag = _resting("sell_350", TradeType.SELL, "350", "0.15", "frag0")
        ctrl.executors_info = [frag]
        self._prime(ctrl, mdp, 1000.0)
        ctrl._side_underdeployed_since = {"buy": None, "sell": None}

        mdp.time.return_value = 1005.0
        asyncio.run(ctrl.update_processed_data())               # arms the under-deployed timer
        self.assertEqual(1005.0, ctrl._side_underdeployed_since["sell"])

        mdp.time.return_value = 1306.0
        asyncio.run(ctrl.update_processed_data())               # 301s >= 300s -> refresh gate
        # Fire/skip loop fix rule 4 (2026-07-12): the first fire of an episode forces a
        # fresh balance snapshot; the re-center only follows once the condition persists.
        self.assertEqual([], self._events(ctrl, "range_ladder_underdeployed_watchdog_fired"))

        mdp.time.return_value = 1312.0
        asyncio.run(ctrl.update_processed_data())               # persists on fresh data -> fires
        self.assertEqual(1, len(self._events(ctrl, "range_ladder_underdeployed_watchdog_fired")))
        self.assertTrue(ctrl._sell_side_dirty)

        actions = ctrl.determine_executor_actions()             # re-center: the fragment cancels
        self.assertEqual({"frag0"}, {a.executor_id for a in self._stops(actions)})
        _terminate([frag], 1313.0)
        balances["XMR"] = [D("1.06"), D("1.06")]                # cancel frees the held base

        rebuilt = self._creates(self._full(ctrl, mdp, 1314.0))  # full ladder from the freed budget
        self.assertEqual(3, len(rebuilt))
        total = sum((a.executor_config.amount for a in rebuilt), D(0))
        self.assertGreaterEqual(total, D("1.05"))               # ~all inventory redeployed
        self.assertLessEqual(total, D("1.06"))
        ctrl.executors_info = _materialize(rebuilt)
        self._full(ctrl, mdp, 1315.0)
        self.assertIsNone(ctrl._refresh_wave["sell"])           # full deployment, wave resolved


class TestCapWindow(_Harness):
    def test_warning_when_delay_doubles_and_placement_continues(self):
        ctrl, mdp, balances = self._sell_wave_setup(post_cancel_balance_timeout_seconds=0)
        balances["XMR"] = [D(OWNED), D(OWNED)]
        with patch.object(ctrl.logger(), "warning") as warning:
            for n in range(12):
                t = 2002 + 15 * n if n <= 10 else 2182
                issued = self._full(ctrl, mdp, t)
                self.assertEqual(3, len(issued))
                for action in issued:
                    ctrl.on_budget_preflight_result(action, "dropped")
                warnings = [call for call in warning.call_args_list if "doubling" in call.args[0]]
                self.assertEqual(0 if n < 10 else 3, len(warnings))
                self.assertEqual([], self._full(ctrl, mdp, t + (14 if n < 10 else 29)))
        self.assertEqual(2242, ctrl._pace["sell_350"].next_try)


# ================================ 8: fast path no-regression (NonKYC-style WS settle)

class TestFastPathNoRegression(_Harness):

    def test_settle_inside_gate_window_places_once_at_full_size(self):
        ctrl, mdp, balances = self._sell_wave_setup()           # gate = 5s
        balances["XMR"] = [D(OWNED), D(OWNED)]                  # WS push lands immediately

        actions = self._full(ctrl, mdp, 2002.0)                 # single placement pass
        placed = self._creates(actions)
        self.assertEqual(3, len(placed))
        for action in placed:
            self.assertTrue(action.executor_config.single_order)
            self.assertIsNone(action.min_fill_ratio)
            self.assertEqual(D("0.353453"), action.executor_config.amount)
        self.assertEqual([], self._events(ctrl, "range_ladder_post_cancel_balance_gate_timeout"))
        ctrl.executors_info = _materialize(placed)

        self._full(ctrl, mdp, 2003.0)
        self.assertIsNone(ctrl._refresh_wave["sell"])           # resolved, no retries needed
        self.assertEqual([], self._events(ctrl, "range_ladder_intended_vs_live_heal"))
        self.assertEqual([], self._events(ctrl, "range_ladder_preflight_feedback"))
        self.assertEqual([], self._events(ctrl, "range_ladder_reconcile_dust_stop"))


# ================================ 9: log volume (controller feedback + orchestrator summary)

class TestLogVolume(_Harness):

    def test_controller_feedback_is_debug_not_info(self):
        ctrl, mdp, balances = self._sell_wave_setup(post_cancel_balance_timeout_seconds=0)
        issued = self._creates(self._full(ctrl, mdp, 2002.0))
        with self.assertLogs(ctrl.logger(), level="DEBUG") as cm:
            ctrl.on_budget_preflight_result(
                action=issued[0], result="dropped",
                original_amount=issued[0].executor_config.amount,
                adjusted_amount=Decimal("0"), reason="insufficient_balance")
        infos = [r for r in cm.records if r.levelno >= logging.INFO and "budget preflight" in r.getMessage()]
        self.assertEqual([], infos)                            # per-level feedback demoted to DEBUG
        debugs = [r for r in cm.records if r.levelno == logging.DEBUG and "budget preflight" in r.getMessage()]
        self.assertEqual(1, len(debugs))


class TestOrchestratorLogSummary(unittest.TestCase):
    """The orchestrator collapses per-level preflight WARNINGs into ONE summary per pass."""

    @patch.object(MarketsRecorder, "get_instance")
    def setUp(self, markets_recorder: MagicMock):
        markets_recorder.return_value = MagicMock(spec=MarketsRecorder)
        strategy = MagicMock(spec=StrategyV2Base)
        connector = MagicMock(spec=ExchangePyBase)
        type(connector).trading_rules = PropertyMock(
            return_value={"ETH-USDT": TradingRule(trading_pair="ETH-USDT")})
        strategy.connectors = {"binance": connector}
        strategy.market_data_provider = MagicMock(spec=MarketDataProvider)
        strategy.market_data_provider.get_price_by_type = MagicMock(return_value=Decimal(230))
        strategy.controllers = {}
        strategy.markets = {"binance": {"ETH-USDT"}}
        self.mock_strategy = strategy
        self.orchestrator = ExecutorOrchestrator(strategy=strategy)

    def _wire(self, adjusted):
        bc = MagicMock()
        bc.adjust_candidate_and_lock_available_collateral = \
            lambda candidate, all_or_none=False: setattr(candidate, "amount", adjusted) or candidate
        bc.reset_locked_collateral = MagicMock()
        connector = MagicMock()
        connector.budget_checker = bc
        self.mock_strategy.connectors = {"binance": connector}

    def _action(self, amount, min_fill_ratio=None):
        cfg = PositionExecutorConfig(timestamp=1, connector_name="binance", trading_pair="ETH-USDT",
                                     side=TradeType.BUY, entry_price=Decimal(100), amount=Decimal(amount))
        return CreateExecutorAction(executor_config=cfg, controller_id="ladder",
                                    min_fill_ratio=min_fill_ratio)

    def test_one_summary_warning_per_pass_not_per_level(self):
        self._wire(Decimal("0"))                               # everything drops
        actions = [self._action("50"), self._action("40"), self._action("30")]
        with self.assertLogs(self.orchestrator.logger(), level="WARNING") as cm:
            surviving = self.orchestrator._preflight_budget_check(actions)
        self.assertEqual([], surviving)
        warnings = [r for r in cm.records if r.levelno == logging.WARNING]
        self.assertEqual(1, len(warnings))                     # single summary, not 3 + summary
        self.assertIn("dropped 3", warnings[0].getMessage())


if __name__ == "__main__":
    unittest.main()
