"""Tests for rate_oracle/utils.py — find_rate returns a finite, positive rate or None, never zero."""
from decimal import Decimal
from unittest import TestCase

from hummingbot.core.rate_oracle.utils import find_rate

UNUSABLE = [Decimal("0"), Decimal("-1"), Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), Decimal("-Infinity")]


class TestFindRate(TestCase):

    def test_find_rate_direct(self):
        prices = {"HBOT-USDT": Decimal("100")}
        self.assertEqual(Decimal("100"), find_rate(prices, "HBOT-USDT"))

    def test_find_rate_reverse(self):
        prices = {"USDT-HBOT": Decimal("100")}
        self.assertEqual(Decimal("0.01"), find_rate(prices, "HBOT-USDT"))

    def test_find_rate_reverse_zero_denominator(self):
        prices = {"USDT-HBOT": Decimal("0")}
        result = find_rate(prices, "HBOT-USDT")
        self.assertIsNone(result)

    def test_find_rate_proxy(self):
        prices = {"HBOT-USDT": Decimal("100"), "USDT-GBP": Decimal("0.75")}
        result = find_rate(prices, "HBOT-GBP")
        self.assertEqual(Decimal("75"), result)

    def test_find_rate_common_denom_zero(self):
        prices = {"HBOT-USDT": Decimal("100"), "GBP-USDT": Decimal("0")}
        result = find_rate(prices, "HBOT-GBP")
        self.assertIsNone(result)

    def test_find_rate_missing(self):
        prices = {"HBOT-USDT": Decimal("100")}
        result = find_rate(prices, "AAVE-BTC")
        self.assertIsNone(result)

    def test_find_rate_same_base_quote(self):
        result = find_rate({}, "USDT-USDT")
        self.assertEqual(Decimal("1"), result)

    def test_an_unusable_price_on_the_only_route_gives_no_rate(self):
        for bad in UNUSABLE:
            routes = {
                "direct": ({"HBOT-USDT": bad}, "HBOT-USDT"),
                "direct after normalizing": ({"HBOT-USDT": bad}, "HBOT-USD"),
                "reverse": ({"USDT-HBOT": bad}, "HBOT-USDT"),
                "bridge, first leg": ({"HBOT-USDT": bad, "USDT-GBP": Decimal("0.75")}, "HBOT-GBP"),
                "bridge, second leg": ({"HBOT-USDT": Decimal("100"), "USDT-GBP": bad}, "HBOT-GBP"),
                "bridge, common denominator": ({"HBOT-USDT": Decimal("100"), "GBP-USDT": bad}, "HBOT-GBP"),
            }
            for route, (prices, pair) in routes.items():
                with self.subTest(route=route, price=str(bad)):
                    self.assertIsNone(find_rate(prices, pair))

    def test_an_unusable_first_bridge_is_followed_by_a_good_one(self):
        # A dictionary keeps its order, so the bridge over BTC is tried first.
        good_bridge = {"HBOT-USDT": Decimal("100"), "USDT-GBP": Decimal("0.75")}
        for bad in UNUSABLE:
            bad_bridges = {
                "first leg": {"HBOT-BTC": bad, "BTC-GBP": Decimal("30000")},
                "second leg": {"HBOT-BTC": Decimal("0.002"), "BTC-GBP": bad},
                "common denominator": {"HBOT-BTC": Decimal("0.002"), "GBP-BTC": bad},
            }
            for leg, bad_bridge in bad_bridges.items():
                with self.subTest(leg=leg, price=str(bad)):
                    self.assertEqual(Decimal("75"), find_rate({**bad_bridge, **good_bridge}, "HBOT-GBP"))

    def test_two_negative_legs_do_not_make_a_rate(self):
        # The product and the quotient of two negative prices are positive, so checking only the result is not enough.
        bridges = {
            "product": {"HBOT-BTC": Decimal("-2"), "BTC-GBP": Decimal("-3")},
            "quotient": {"HBOT-BTC": Decimal("-2"), "GBP-BTC": Decimal("-4")},
        }
        good_bridge = {"HBOT-USDT": Decimal("100"), "USDT-GBP": Decimal("0.75")}
        for operation, prices in bridges.items():
            with self.subTest(operation=operation):
                self.assertIsNone(find_rate(prices, "HBOT-GBP"))
                self.assertEqual(Decimal("75"), find_rate({**prices, **good_bridge}, "HBOT-GBP"))

    def test_a_real_reverse_market_comes_before_the_usd_equivalence(self):
        for direct in [None, *UNUSABLE]:
            stored = {} if direct is None else {"USDT-USD": direct, "HYPE-USD": direct}
            with self.subTest(direct=str(direct)):
                self.assertEqual(Decimal("0.8"), find_rate({**stored, "USD-USDT": Decimal("1.25")}, "USDT-USD"))
                self.assertEqual(
                    Decimal("50"),
                    find_rate({**stored, "USD-HYPE": Decimal("0.02"), "HYPE-USDT": Decimal("60")}, "HYPE-USD"))
                for bad in UNUSABLE:
                    self.assertEqual(Decimal("1"), find_rate({**stored, "USD-USDT": bad}, "USDT-USD"))

    def test_without_the_usd_equivalence_only_real_usd_markets_count(self):
        prices = {"HYPE-USDT": Decimal("60"), "USDT-GBP": Decimal("0.75")}
        for pair, stand_in_rate in {"USDT-USD": "1", "USD-USDT": "1", "HYPE-USD": "60", "USD-GBP": "0.75"}.items():
            with self.subTest(pair=pair):
                self.assertEqual(Decimal(stand_in_rate), find_rate(prices, pair))
                self.assertIsNone(find_rate(prices, pair, usd_equivalence=False))
                self.assertEqual(Decimal("7"), find_rate({**prices, pair: Decimal("7")}, pair, usd_equivalence=False))
        self.assertEqual(Decimal("0.8"), find_rate({"USD-USDT": Decimal("1.25")}, "USDT-USD", usd_equivalence=False))
        # Pairs without a USD-equivalent token keep all their routes, and a token is still worth one of itself.
        self.assertEqual(Decimal("45"), find_rate(prices, "HYPE-GBP", usd_equivalence=False))
        self.assertEqual(Decimal("1"), find_rate(prices, "USD-USD", usd_equivalence=False))

    def test_a_bridge_whose_link_is_unusable_can_use_its_common_denominator(self):
        prices = {"HBOT-USDT": Decimal("100"), "USDT-GBP": Decimal("0"), "GBP-USDT": Decimal("1.25")}
        self.assertEqual(Decimal("80"), find_rate(prices, "HBOT-GBP"))

    def test_a_stored_pair_with_a_second_hyphen_does_not_end_the_search(self):
        # A token symbol can hold a hyphen of its own, and the CoinGecko source passes symbols on as they are.
        odd_pair = {"HBOT-X-USDT": Decimal("7")}
        good_bridge = {"HBOT-USDT": Decimal("100"), "USDT-GBP": Decimal("0.75")}
        self.assertIsNone(find_rate(odd_pair, "HBOT-GBP"))
        self.assertEqual(Decimal("75"), find_rate({**odd_pair, **good_bridge}, "HBOT-GBP"))
        # HBOT-X and GBP-X are tokens of their own. Their prices say nothing about HBOT and GBP.
        self.assertIsNone(find_rate({**odd_pair, "GBP-X-USDT": Decimal("2")}, "HBOT-GBP"))
        self.assertEqual(Decimal("7"), find_rate(odd_pair, "HBOT-X-USDT"))

    def test_a_requested_pair_that_is_not_two_tokens_has_only_its_own_price(self):
        prices = {"HBOT-USDT": Decimal("100"), "X-USDT": Decimal("2")}
        for pair in ("HBOT-X-USDT", "HBOTUSDT", ""):
            with self.subTest(pair=pair):
                self.assertIsNone(find_rate(prices, pair))
                self.assertEqual(Decimal("7"), find_rate({**prices, pair: Decimal("7")}, pair))
                for bad in UNUSABLE:
                    self.assertIsNone(find_rate({**prices, pair: bad}, pair))

    def test_an_unusable_direct_price_gives_way_to_the_other_routes(self):
        for bad in UNUSABLE:
            with self.subTest(price=str(bad)):
                self.assertEqual(
                    Decimal("2"), find_rate({"HBOT-GBP": bad, "GBP-HBOT": Decimal("0.5")}, "HBOT-GBP"))
                self.assertEqual(
                    Decimal("75"),
                    find_rate({"HBOT-GBP": bad, "GBP-HBOT": bad, "HBOT-USDT": Decimal("100"),
                               "USDT-GBP": Decimal("0.75")}, "HBOT-GBP"))
                self.assertEqual(
                    Decimal("60"), find_rate({"HYPE-USD": bad, "HYPE-USDT": Decimal("60")}, "HYPE-USD"))

    def test_a_stored_price_does_not_change_the_rate_of_identical_tokens(self):
        for price in (Decimal("0"), Decimal("2")):
            with self.subTest(price=price):
                self.assertEqual(Decimal("1"), find_rate({"BTC-BTC": price}, "BTC-BTC"))

    def test_a_result_that_is_zero_or_too_large_is_no_rate(self):
        # Every price is finite and positive. The result does not fit the decimal context: it becomes zero or overflows.
        tiny, huge = Decimal("1E-600000"), Decimal("1E+600000")
        routes = {
            "product is zero": {"HBOT-BTC": tiny, "BTC-GBP": tiny},
            "product overflows": {"HBOT-BTC": huge, "BTC-GBP": huge},
            "quotient is zero": {"HBOT-BTC": tiny, "GBP-BTC": huge},
            "quotient overflows": {"HBOT-BTC": huge, "GBP-BTC": tiny},
            "inverse is zero": {"GBP-HBOT": Decimal("1E+1100000")},
            "inverse overflows": {"GBP-HBOT": Decimal("1E-1100000")},
        }
        good_bridge = {"HBOT-USDT": Decimal("100"), "USDT-GBP": Decimal("0.75")}
        for route, prices in routes.items():
            with self.subTest(route=route):
                self.assertIsNone(find_rate(prices, "HBOT-GBP"))
                self.assertEqual(Decimal("75"), find_rate({**prices, **good_bridge}, "HBOT-GBP"))
