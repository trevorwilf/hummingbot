"""Occupied rungs keep their shares. Compression redistributes only dropped rungs."""
import unittest
from decimal import Decimal

from test.hummingbot.strategy_v2.controllers.test_range_inventory_ladder_compression import _CompressionHarness


class TestWeightDenominatorPlacement(_CompressionHarness):
    prices = [333, 327, 324, 321, 318, 315, 312, 305]
    weights = [1, 1, 1, 3, 5, 4, 1, Decimal("0.5")]

    def buy_values(self, count):
        blocked = {f"buy_{p}" for p in self.prices[count:]}
        ctrl = self.planner("buy", self.prices, self.weights, Decimal(100), blocked=blocked, step="1e-12")
        ctrl._mark_side_dirty("buy", "initial_placement")
        orders = [action.executor_config for action in ctrl._create_buy_actions()]
        self.assertEqual(self.prices[:count], [order.price for order in orders])
        return [order.price * order.amount for order in orders]

    def test_all_levels_eligible_preserves_original_allocation(self):
        for value, weight in zip(self.buy_values(8), self.weights, strict=True):
            self.assertAlmostEqual(value, Decimal(100) * weight / sum(self.weights), places=6)

    def test_blocked_levels_do_not_inflate_eligible_allocations(self):
        values = self.buy_values(6)
        self.assertAlmostEqual(values[0], Decimal(100) / sum(self.weights), places=6)
        self.assertNotAlmostEqual(values[0], Decimal(100) / 14, places=2)
        self.assertAlmostEqual(100 - sum(values), Decimal(150) / sum(self.weights), places=5)

    def test_sell_side_same_behavior(self):
        ctrl = self.planner("sell", [350, 355, 360], [1, 1, Decimal("0.5")], Decimal("0.5"),
                            blocked={"sell_360"})
        ctrl._mark_side_dirty("sell", "initial_placement")
        orders = [action.executor_config for action in ctrl._create_sell_actions()]
        self.assertEqual([(350, Decimal("0.2")), (355, Decimal("0.2"))], [(o.price, o.amount) for o in orders])

    def test_single_eligible_level_still_gets_only_its_configured_share(self):
        value, = self.buy_values(1)
        self.assertAlmostEqual(value, Decimal(100) / sum(self.weights), places=6)
        self.assertLess(value, 50)


class TestCompressionFeasibilityUsesSameDenominator(_CompressionHarness):
    def test_compression_all_8_feasible_with_adequate_budget(self):
        plan = self.plan("buy", [333, 327, 324, 321, 318, 315, 312, 305],
                         [1, 1, 1, 3, 5, 4, 1, Decimal("0.5")], Decimal(50))
        self.assertEqual(list(range(8)), [r.index for r in plan])

    def test_compression_drops_when_smallest_weight_infeasible(self):
        plan = self.plan("buy", [333, 327], [1, Decimal("0.05")], Decimal(3))
        self.assertEqual([(0, Decimal("0.009"))], [(r.index, r.amount) for r in plan])

    def test_sell_compression_same_denominator(self):
        plan = self.plan("sell", [350, 355, 360], [1, 1, Decimal("0.5")], Decimal("0.010"))
        self.assertEqual([(0, Decimal("0.005")), (1, Decimal("0.005"))], [(r.index, r.amount) for r in plan])

    def test_quantization_rounding_doesnt_leak_across_levels(self):
        weights = [1, 1, 3, 5]
        plan = self.plan("buy", [333, 327, 324, 321], weights, Decimal(100))
        values = [r.price * r.amount for r in plan]
        self.assertLessEqual(sum(values), 100)
        for value, weight in zip(values, weights, strict=True):
            self.assertLessEqual(value, Decimal(100) * weight / sum(weights))


if __name__ == "__main__":
    unittest.main()
