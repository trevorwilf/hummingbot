"""An order's creation time must survive the trip through the C++ LimitOrder class.

The time is in microseconds, so a present-day value needs more than 32 bits. The C++ class
declared it `long`, which is 32 bits with Microsoft's compiler, while LimitOrder.pxd says
`long long`. On Windows the value was cut and every order looked decades old. These tests
can only fail where `long` is 32 bits; on Linux it is 64 bits and the value was never cut.
"""

import unittest
from decimal import Decimal

from hummingbot.core.data_type.limit_order import LimitOrder

CREATED = 1_640_001_110_000_000  # 2021-12-20 11:51:50 UTC, in microseconds


class TestLimitOrderTimestamp(unittest.TestCase):
    def setUp(self):
        self.order = LimitOrder(
            client_order_id="OID1",
            trading_pair="COINALPHA-HBOT",
            is_buy=True,
            base_currency="COINALPHA",
            quote_currency="HBOT",
            price=Decimal("1000"),
            quantity=Decimal("1"),
            creation_timestamp=CREATED,
        )

    def test_a_present_day_creation_time_is_kept(self):
        self.assertEqual(CREATED, self.order.creation_timestamp)

    def test_the_age_is_counted_from_that_time(self):
        self.assertEqual(2, self.order.age_til(CREATED + 2_000_000))
        self.assertEqual(-1, self.order.age_til(CREATED - 1))

    def test_a_copy_keeps_the_creation_time(self):
        copy = self.order.copy_with_id("OID2")
        self.assertEqual("OID2", copy.client_order_id)
        self.assertEqual(CREATED, copy.creation_timestamp)


if __name__ == "__main__":
    unittest.main()
