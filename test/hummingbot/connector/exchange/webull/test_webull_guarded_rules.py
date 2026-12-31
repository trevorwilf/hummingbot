"""Webull positions include coins committed to the open part of a sell."""

from decimal import Decimal
from test.hummingbot.connector.exchange.webull.test_webull_orders import WebullOrdersTestCase

from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState


class TestWebullGuardedRules(WebullOrdersTestCase):
    async def test_new_positions_after_a_reported_fill_still_reserve_the_unsold_part(self):
        clock = self.patch(self.connector, "_time", return_value=100.0)
        await self.set_position("2")
        order = await self.place(TradeType.SELL, "1.2")
        order_id = order.client_order_id
        self.assertEqual(OrderState.OPEN, order.current_state)
        self.assertEqual("SELL", self.stand_in.orders[order_id].side)
        clock.return_value = 101.0
        self.stand_in.fill(order_id, "0.4", "100", fee="0.1")
        self.assertTrue(await self.read())
        self.assertEqual(100.0, self.connector.balance_generation("BTC"))
        self.assertEqual(Decimal("0.0225"), self.connector.unsellable_amount(self.PAIR))
        self.assertEqual(OrderState.PARTIALLY_FILLED, order.current_state)
        self.assertEqual([(Decimal("0.4"), Decimal(100))], self.fills_of(order))
        self.assertEqual([order_id], [
            request.parameters["client_order_id"] for request in self.stand_in.requests_for(self.dialect.ORDER_PATH)])
        self.assertEqual(Decimal("1.2"), self.connector._holds_of_today[order_id][1])

        positions = self.number_of_requests(self.dialect.POSITIONS_PATH)
        await self.set_position("1.6")
        self.assertEqual(101.0, self.connector.balance_generation("BTC"))
        self.assertEqual(Decimal("0.0225"), self.connector.unsellable_amount(self.PAIR))
        self.assertEqual(positions + 1, self.number_of_requests(self.dialect.POSITIONS_PATH))
        self.assertEqual(Decimal("1.6"), self.connector.get_balance("BTC"))
        # Of the new position, 0.8 is still for this sell and 2.25 USD at the bid reserves another 0.0225.
        self.assertEqual(("BTC", Decimal("0.8")), self.connector._holds_of_today.get(order_id))
        self.assertEqual(Decimal("0.7775"), self.connector.get_available_balance("BTC"))
        self.assertIn("available balance of BTC", await self.refused_locally(TradeType.SELL, "1"))
        self.assertEqual(1, self.number_of_requests(self.dialect.PLACE_PATH))
        self.assertEqual([order_id], [body["client_order_id"] for body in self.sent_orders()])
        self.assertIs(order, self.connector.in_flight_orders[order_id])

        fitting = await self.place(TradeType.SELL, "0.7775")
        self.assertEqual(OrderState.OPEN, fitting.current_state)
        self.assertEqual([order_id, fitting.client_order_id], [body["client_order_id"] for body in self.sent_orders()])
        self.assertEqual(Decimal(0), self.connector.get_available_balance("BTC"))
