"""Tests for range_inventory_ladder quantization-aware compression."""
import unittest
from decimal import ROUND_DOWN, Decimal
from unittest.mock import MagicMock

from test.hummingbot.strategy_v2.controllers.test_range_inventory_ladder_preflight_retry import _Harness, _make_mdp


class _CompressionHarness(_Harness):
    def planner(self, side, prices, weights, budget, minimum="1", blocked=(), step="0.001"):
        mdp = _make_mdp(balances={})
        mdp.quantize_order_price.side_effect = lambda c, p, price: price.quantize(Decimal("0.01"))
        mdp.quantize_order_amount.side_effect = lambda c, p, amount: amount.quantize(
            Decimal(step), rounding=ROUND_DOWN)
        ctrl = self._build(mdp, min_order_quote=Decimal(minimum), passive_order_placement=True,
                           **{f"{side}_prices": prices, f"{side}_amounts_pct": weights})
        asset = "quote" if side == "buy" else "base"
        ctrl.processed_data = {"best_bid": Decimal(340), "best_ask": Decimal(341),
                               "blocked_level_ids": set(blocked), f"deployable_{asset}_total": budget}
        return ctrl

    def plan(self, side, *args, **kwargs):
        return list(self.planner(side, *args, **kwargs)._plan_side(side).values())


class TestBuyCompressionQuantizationAware(_CompressionHarness):
    prices = [333, 327, 324, 321, 318, 315, 312, 305]

    def check_equal_weights(self, budget):
        plan = self.plan("buy", self.prices, [1] * 8, budget)
        self.assertEqual(list(range(8)), [r.index for r in plan])
        for rung, price in zip(plan, self.prices, strict=True):
            self.assertEqual(price, rung.price)
            self.assertEqual((budget / 8 / price).quantize(Decimal("0.001"), rounding=ROUND_DOWN), rung.amount)
            self.assertGreaterEqual(rung.amount * rung.price, Decimal("1"))

    def test_equal_weight_budget_15_5(self):
        self.check_equal_weights(Decimal("15.5"))

    def test_equal_weight_budget_18(self):
        self.check_equal_weights(Decimal("18.05308728"))

    def test_kept_levels_are_nearest_first(self):
        for budget, count in (("15.5", 8), ("4", 3)):
            plan = self.plan("buy", self.prices, [1] * 8, Decimal(budget))
            self.assertEqual(list(range(count)), [r.index for r in plan])

    def test_zero_budget_returns_empty(self):
        self.assertEqual([], self.plan("buy", [333, 327], [1, 1], Decimal("0")))

    def test_budget_below_min_returns_empty(self):
        self.assertEqual([], self.plan("buy", [333, 327], [1, 1], Decimal("0.5")))

    def test_large_budget_keeps_all(self):
        self.check_equal_weights(Decimal("100"))


class TestSellCompressionQuantizationAware(_CompressionHarness):
    def test_sell_startup_issue1_reproduction(self):
        """Even the whole budget floors to 0.002, below the minimum at 350."""
        plan = self.plan("sell", [350, 355, 360], [1, 1, Decimal("0.5")],
                         Decimal("0.002890298712371923638308019134"))
        self.assertEqual([], plan)

    def test_sell_with_sufficient_base(self):
        plan = self.plan("sell", [350, 355, 360], [1, 1, Decimal("0.5")], Decimal("0.010"))
        self.assertEqual([(350, Decimal("0.005")), (355, Decimal("0.005"))],
                         [(r.price, r.amount) for r in plan])
        for rung in plan:
            self.assertGreaterEqual(rung.price * rung.amount, Decimal("1"))


class TestDetermineExecutorActionsDefersCreates(unittest.TestCase):
    """v12 Issue 3: create proposals are deferred PER-SIDE when same-cycle stops exist.

    A stop on one side must set only that side's defer flag and must NOT block the other
    side: create_actions_proposal still runs (the old global early-return was removed, so a
    sell stop no longer needlessly suppresses buy creates and vice versa).
    """

    def _run(self, stop_side):
        from range_inventory_ladder import RangeInventoryLadderController
        controller = MagicMock(spec=RangeInventoryLadderController)

        stop_action = MagicMock()
        stop_action.executor_id = "test_executor_1"
        controller.stop_actions_proposal = MagicMock(return_value=[stop_action])
        controller.create_actions_proposal = MagicMock(return_value=[])

        mock_executor = MagicMock()
        mock_executor.config = MagicMock()

        controller._find_executor_by_id = MagicMock(return_value=mock_executor)
        controller._executor_side = MagicMock(return_value=stop_side)
        controller._emit_structured = MagicMock()
        controller.executors_info = [mock_executor]
        controller.market_data_provider = MagicMock()
        controller.market_data_provider.time.return_value = 1000.0
        controller.config = MagicMock()
        controller.config.id = "ctrl-compress"
        controller.config.event_refresh_enabled = True

        # Bind the REAL side-lookup helper (Phase 7) so it routes through the mocked
        # _find_executor_by_id / _executor_side above, exactly like the old inline lookup.
        controller._executor_side_by_id = (
            RangeInventoryLadderController._executor_side_by_id.__get__(
                controller, RangeInventoryLadderController
            )
        )
        controller.determine_executor_actions = (
            RangeInventoryLadderController.determine_executor_actions.__get__(
                controller, RangeInventoryLadderController
            )
        )
        actions = controller.determine_executor_actions()
        return controller, actions

    def test_buy_stop_defers_only_buy_side_and_creates_still_run(self):
        from hummingbot.core.data_type.common import TradeType
        controller, actions = self._run(TradeType.BUY)
        # the stop itself is still returned
        self.assertEqual(len(actions), 1)
        # v12: creates are NO LONGER globally skipped -- the proposal runs (fall-through)
        controller.create_actions_proposal.assert_called_once()
        # only the BUY side is deferred
        self.assertTrue(controller._defer_buy_creates_this_cycle)
        self.assertFalse(controller._defer_sell_creates_this_cycle)
        emitted = [c.args[0] for c in controller._emit_structured.call_args_list]
        self.assertIn("range_ladder_create_deferred_for_stops", emitted)

    def test_sell_stop_defers_only_sell_side_and_creates_still_run(self):
        from hummingbot.core.data_type.common import TradeType
        controller, actions = self._run(TradeType.SELL)
        self.assertEqual(len(actions), 1)
        controller.create_actions_proposal.assert_called_once()
        self.assertFalse(controller._defer_buy_creates_this_cycle)
        self.assertTrue(controller._defer_sell_creates_this_cycle)


if __name__ == "__main__":
    unittest.main()
