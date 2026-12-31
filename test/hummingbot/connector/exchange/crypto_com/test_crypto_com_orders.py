"""What the connector sends to place an order, and what it makes of the look at one: states, fills and fees.

What happens if nobody can say whether the exchange has the order is in test_crypto_com_unknown_outcome.py.
"""

import time
import uuid
from decimal import Decimal
from test.hummingbot.connector.exchange.crypto_com.crypto_com_dialect import (
    DOCUMENTED_ORDER,
    CryptoComDialect,
    CryptoComOrdersTestCase,
    spot_instrument,
)
from typing import List, Set

from hummingbot.client.config.trade_fee_schema_loader import TradeFeeSchemaLoader
from hummingbot.client.settings import AllConnectorSettings
from hummingbot.connector.exchange.crypto_com import crypto_com_constants as CONSTANTS
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledOrderSnapshot
from hummingbot.core.api_throttler.data_types import RateLimit
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.data_type.trade_fee import TokenAmount
from hummingbot.model.trade_fill import TradeFill

PLACE_PATH, ORDER_PATH = CryptoComDialect.PLACE_PATH, CryptoComDialect.ORDER_PATH
BUY, SELL = TradeType.BUY, TradeType.SELL
LIMIT, LIMIT_MAKER = OrderType.LIMIT, OrderType.LIMIT_MAKER

# All that an order may ever say.
PARAMETERS = {
    "instrument_name", "side", "type", "price", "quantity", "client_oid", "time_in_force", "spot_margin", "exec_inst"}


class TestPlacing(CryptoComOrdersTestCase):
    async def test_a_limit_order_has_exactly_these_parameters(self):
        buy = await self.place_order(BUY, "1.23456", "99.129")
        sell = await self.place_order(SELL, "0.5", "102.5")
        self.assertEqual([
            {"instrument_name": "COIN_USD", "side": "BUY", "type": "LIMIT", "price": "99.12", "quantity": "1.2345",
             "client_oid": buy.client_order_id, "time_in_force": "GOOD_TILL_CANCEL", "spot_margin": "SPOT"},
            {"instrument_name": "COIN_USD", "side": "SELL", "type": "LIMIT", "price": "102.50", "quantity": "0.5000",
             "client_oid": sell.client_order_id, "time_in_force": "GOOD_TILL_CANCEL", "spot_margin": "SPOT"},
        ], self.parameters_of(PLACE_PATH))

    async def test_a_post_only_order_has_one_parameter_more(self):
        for trade_type, price in ((BUY, "99"), (SELL, "102")):
            with self.subTest(trade_type=trade_type):
                await self.place_order(trade_type, "0.5", price, LIMIT)
                order = await self.place_order(trade_type, "0.5", price, LIMIT_MAKER)
                plain, post_only = self.parameters_of(PLACE_PATH)[-2:]
                self.assertEqual(
                    {**plain, "client_oid": order.client_order_id, "exec_inst": ["POST_ONLY"]}, post_only)

    async def test_every_order_says_spot_and_none_says_anything_else_about_margin(self):
        for trade_type, price in ((BUY, "4"), (SELL, "102")):
            for order_type in self.connector.supported_order_types():
                pair = self.OTHER_PAIR if trade_type is BUY else self.PAIR
                await self.place_order(trade_type, "0.5", price, order_type, pair)
        sent = self.parameters_of(PLACE_PATH)
        self.assertEqual(["SPOT"] * 4, [parameters["spot_margin"] for parameters in sent])
        self.assertEqual(set(), {name for parameters in sent for name in parameters} - PARAMETERS)
        self.assertEqual({"BUY", "SELL"}, {parameters["side"] for parameters in sent})
        for request in self.stand_in.requests_for(PLACE_PATH):
            self.assertNotIn(b"SMART_POST_ONLY", request.body)

    async def test_a_small_number_goes_out_as_a_plain_text(self):
        self.dialect.instruments = [spot_instrument("COIN", price_tick_size="0.00000001", qty_tick_size="1")]
        self.stand_in.set_quote(self.SYMBOL, "0.00000011", "0.00000013")
        await self.connector._update_trading_rules()
        await self.connector._update_quotes([self.PAIR])
        order = await self.place_order(BUY, "1000", "0.00000012")
        self.assertEqual("1.2E-7", str(order.price))
        parameters, = self.parameters_of(PLACE_PATH)
        self.assertEqual(("0.00000012", "1000"), (parameters["price"], parameters["quantity"]))

    async def test_the_client_order_id_is_a_new_uuid_for_each_order(self):
        order_ids = [(await self.place_order(amount="0.1")).client_order_id for _ in range(3)]
        self.assertEqual(order_ids, [parameters["client_oid"] for parameters in self.parameters_of(PLACE_PATH)])
        self.assertEqual(3, len(set(order_ids)))
        for order_id in order_ids:
            self.assertEqual((4, order_id), (uuid.UUID(order_id).version, uuid.UUID(order_id).hex))
            self.assertLessEqual(len(order_id), self.connector.client_order_id_max_length)

    async def test_an_order_is_one_signed_post_with_the_symbol_that_the_exchange_gives(self):
        symbol = "X/Y.USDT_EUR"  # whoever makes it of the pair gets another one
        self.dialect.instruments = [spot_instrument("COIN", symbol=symbol)]
        self.stand_in.set_quote(symbol, 100, 101)
        await self.connector._update_trading_rules()
        await self.connector._update_quotes([self.PAIR])
        self.stand_in.requests.clear()
        order = await self.place_order()
        request, = self.stand_in.requests
        self.assertEqual(("POST", PLACE_PATH), (request.method, request.path))
        self.assertTrue(self.dialect.is_signed(request))
        self.assertEqual(symbol, self.parameters_of(PLACE_PATH)[0]["instrument_name"])
        self.assertTrue(await self.read())
        self.assertIs(OrderState.OPEN, order.current_state)

    async def test_the_confirmation_makes_the_order_open_and_gives_its_id(self):
        order = await self.place_order()
        self.assertIs(OrderState.OPEN, order.current_state)
        self.assertEqual(self.stand_in.orders[order.client_order_id].exchange_order_id, order.exchange_order_id)
        self.assertEqual(["BuyOrderCreatedEvent"], self.event_names)
        self.assertEqual(order.exchange_order_id, self.saved_orders()[order.client_order_id]["exchange_order_id"])

    async def test_the_id_of_the_exchange_can_be_a_number(self):
        """So the schema of the documentation has it. Its examples have a text."""
        order_id = self.start_order()
        self.stand_in.change_next_answer(PLACE_PATH, result={"client_oid": order_id, "order_id": 18342311})
        order = await self.outcome_of(order_id)
        self.assertEqual("18342311", order.exchange_order_id)
        for exchange_order_id in (18342311, "18342311"):
            self.change_next_row(order, order_id=exchange_order_id)
            self.assertTrue(await self.read())

    async def test_an_order_that_cannot_be_signed_was_not_sent(self):
        self.patch(self.connector._auth, "_secret_key", "")
        order = await self.place_order()
        self.assertTrue(order.is_failure)
        self.assertEqual("OrderNotSentError", self.events[-1].error_type)
        self.assertEqual([], self.stand_in.requests_for(PLACE_PATH))
        self.assertEqual({}, self.connector.in_flight_orders)

    async def test_the_fee_is_the_percentage_that_the_owner_has_set_for_a_maker_or_for_a_taker(self):
        """A post-only order is the one of a maker, unless somebody says something else. Any other order is the one of a taker."""
        for order_type, is_maker, percent in (
            (LIMIT, None, self.TAKER_FEE), (LIMIT, True, self.MAKER_FEE), (LIMIT, False, self.TAKER_FEE),
            (LIMIT_MAKER, None, self.MAKER_FEE), (LIMIT_MAKER, True, self.MAKER_FEE), (LIMIT_MAKER, False, self.TAKER_FEE),
        ):
            for side in (BUY, SELL):
                with self.subTest(order_type=order_type, is_maker=is_maker, side=side):
                    fee = self.connector.get_fee("COIN", "USD", order_type, side, Decimal("0.1"), Decimal(99), is_maker)
                    self.assertEqual((percent, []), (fee.percent, fee.flat_fees))

    async def test_buy_reserve_uses_the_taker_rate_with_the_default_as_a_floor(self):
        asked = len(self.stand_in.requests)
        self.assertTrue(self.connector.SELL_FEE_CAN_BE_IN_BASE)
        self.assertEqual(self.TAKER_FEE, self.connector.buy_reserve_rate(self.PAIR))
        settings = TradeFeeSchemaLoader.configured_schema_for_exchange("crypto_com")
        self.patch(settings, "taker_percent_fee_decimal", Decimal("0.001"))
        self.assertEqual(self.DEFAULT_TAKER_FEE, self.connector.buy_reserve_rate(self.PAIR))
        self.assertEqual(asked, len(self.stand_in.requests))
        order = await self.place_order()
        self.assertEqual({"USD": Decimal(99) * (1 + self.DEFAULT_TAKER_FEE)},
                         self.connector.in_flight_asset_balances({order.client_order_id: order}))

    async def test_without_a_fee_no_order_is_sent(self):
        """The shared base needs one for each fill. A sell order could be placed without it, but its fills not be booked."""
        self.patch(TradeFeeSchemaLoader, "configured_schema_for_exchange", side_effect=LookupError("made up by this test"))
        self.assertIsNone(self.connector.buy_reserve_rate(self.PAIR))
        for trade_type, price in ((BUY, "99"), (SELL, "102")):
            for order_type in self.connector.supported_order_types():
                with self.subTest(trade_type=trade_type, order_type=order_type):
                    order = await self.place_order(trade_type, "0.5", price, order_type)
                    self.assertIs(OrderState.FAILED, order.current_state)
                    self.assertEqual(
                        ("MarketOrderFailureEvent", order.client_order_id), (self.event_names[-1], self.events[-1].order_id))
        self.assertEqual([], self.stand_in.requests_for(PLACE_PATH))
        self.assertEqual(({}, {}), (self.connector.in_flight_orders, self.saved_orders()))

    async def test_without_default_fees_no_order_is_sent(self):
        """As long as the settings of the bot do not know this exchange. A fill whose fee is not named could not be booked."""
        AllConnectorSettings.get_connector_settings().pop("crypto_com")  # until the end of the test
        await self.restart()
        self.assertIsNone(self.connector.buy_reserve_rate(self.PAIR))
        for trade_type, price in ((BUY, "99"), (SELL, "102")):
            with self.subTest(trade_type=trade_type):
                order = await self.place_order(trade_type, "0.5", price)
                self.assertIs(OrderState.FAILED, order.current_state)
                self.assertEqual("OrderNotSentError", self.events[-1].error_type)
                self.assertIn("Without DEFAULT_FEES", self.events[-1].error_message)
        self.assertEqual([], self.stand_in.requests_for(PLACE_PATH))
        self.assertEqual(({}, {}), (self.connector.in_flight_orders, self.saved_orders()))

    def allow_one_order_per_minute(self):
        """For each connector that is made from now on."""
        self.patch(CONSTANTS, "RATE_LIMITS", [
            RateLimit(
                limit_id=limit.limit_id, limit=1 if limit.limit_id == CONSTANTS.CREATE_ORDER_METHOD else 1000, time_interval=60)
            for limit in CONSTANTS.RATE_LIMITS])

    async def assert_nothing_is_left_of_the_other_order(self, sent: str):
        """
        Only this one was sent. The other one was saved with its hold before it could be sent, and nobody else saves that it is
        gone. So a restart would bring it back, and with it a hold for an order that never was.
        """
        self.assert_only_these_were_sent(sent)
        self.assertEqual(({sent}, {sent}), (set(self.connector.in_flight_orders), set(self.saved_orders())))
        await self.restart()
        self.assertEqual({sent}, set(self.connector.in_flight_orders))
        self.assertEqual(
            900 - 99 * Decimal("0.1") * (1 + self.TAKER_FEE), self.connector.get_available_balance("USD"))
        self.assertTrue(await self.read())
        self.assertEqual([{"client_oid": sent}], self.parameters_of(ORDER_PATH))
        self.assert_only_these_were_sent(sent)

    async def test_an_order_that_leaves_the_tracker_while_it_waits_for_the_rate_limit_is_not_sent(self):
        self.allow_one_order_per_minute()
        await self.restart()
        sent = (await self.place_order(amount="0.1")).client_order_id
        order_id = self.start_order(amount="0.1")
        await self.until(lambda: order_id in self.connector._waiting_to_be_sent)
        self.assertEqual({sent, order_id}, set(self.saved_orders()))
        self.connector.stop_tracking_order(order_id)
        self.connector._throttler._task_logs.clear()  # as if the minute was over
        await self.until(lambda: order_id not in self.connector._placing_in_progress)
        await self.assert_nothing_is_left_of_the_other_order(sent)

    async def test_an_order_that_leaves_the_tracker_right_after_its_refusal_is_not_brought_back(self):
        """The tracker reports a refusal a moment later. It has nothing to report any more then, and saves nothing."""
        sent = (await self.place_order(amount="0.1")).client_order_id
        on_order_failure = self.connector._on_order_failure

        def fail_and_leave(order_id, *args, **kwargs):
            on_order_failure(order_id, *args, **kwargs)
            self.connector.stop_tracking_order(order_id)

        self.patch(self.connector, "_on_order_failure", side_effect=fail_and_leave)
        self.patch(self.connector._auth, "_secret_key", "")  # so it is refused after it was saved, and before it is sent
        order_id = self.start_order(amount="0.1")
        await self.until(
            lambda: order_id in self.connector._order_tracker.all_orders and order_id not in self.connector.in_flight_orders)
        await self.assert_nothing_is_left_of_the_other_order(sent)

    async def test_an_order_whose_symbol_changes_while_it_waits_for_the_rate_limit_is_not_sent(self):
        """Its request has the old symbol. The price and the steps are checked after the wait, and are those of the new one."""
        self.allow_one_order_per_minute()
        sent = []
        for symbol, state in ((self.SYMBOL, OrderState.OPEN), ("COIN_USD_2", OrderState.FAILED)):
            with self.subTest(symbol=symbol):
                await self.restart()  # with a new budget, which is for one order
                self.assertTrue(await self.read())  # no new order is accepted before those that came back were looked up
                sent.append((await self.place_order(amount="0.1")).client_order_id)
                order_id = self.start_order(amount="0.1")
                await self.until(lambda: order_id in self.connector._waiting_to_be_sent)
                self.dialect.instruments = [spot_instrument("COIN", symbol=symbol), spot_instrument("OTHER")]
                self.stand_in.set_quote(symbol, 100, 101)
                await self.connector._update_trading_rules()
                await self.connector._update_quotes([self.PAIR])
                self.assert_only_these_were_sent(*sent)
                self.connector._throttler._task_logs.clear()  # as if the minute was over
                self.assertIs(state, (await self.outcome_of(order_id)).current_state)
                if state is OrderState.OPEN:
                    sent.append(order_id)
                self.assert_only_these_were_sent(*sent)
        self.assertEqual("OrderNotSentError", self.events[-1].error_type)
        self.assertIn("The symbol of COIN-USD has changed", self.events[-1].error_message)


class TestStates(CryptoComOrdersTestCase):
    async def test_a_post_only_order_that_would_take_liquidity_fails_only_when_the_look_up_says_so(self):
        for trade_type, price in ((BUY, "101"), (SELL, "100")):
            with self.subTest(trade_type=trade_type):
                self.events.clear()
                order = await self.place_order(trade_type, "1", price, LIMIT_MAKER)
                created = f"{trade_type.name.capitalize()}OrderCreatedEvent"
                self.assertEqual("REJECTED", self.stand_in.orders[order.client_order_id].state)
                # The answer to the placing was a confirmation like any other.
                self.assertIs(OrderState.OPEN, order.current_state)
                self.assertEqual([created], self.event_names)
                self.assertTrue(await self.read())
                self.assertIs(OrderState.FAILED, order.current_state)
                self.assertEqual([created, "MarketOrderFailureEvent"], self.event_names)
                self.assertEqual(0, order.executed_amount_base)
                self.assertEqual({}, self.connector.in_flight_orders)
        self.assertEqual(2, len(self.stand_in.requests_for(PLACE_PATH)))
        # Without POST_ONLY the same price is fine.
        order = await self.place_order(BUY, "1", "101", LIMIT)
        self.assertEqual("ACTIVE", self.stand_in.orders[order.client_order_id].state)

    async def test_each_state_of_the_documentation(self):
        end_events = {
            OrderState.FILLED: ["BuyOrderCompletedEvent"], OrderState.CANCELED: ["OrderCancelledEvent"],
            OrderState.FAILED: ["MarketOrderFailureEvent"]}
        for word, filled, state in (
            ("PENDING", "0", OrderState.OPEN), ("NEW", "0", OrderState.OPEN), ("ACTIVE", "0", OrderState.OPEN),
            ("NEW", "0.4", OrderState.PARTIALLY_FILLED), ("ACTIVE", "0.4", OrderState.PARTIALLY_FILLED),
            ("FILLED", "1", OrderState.FILLED), ("CANCELED", "0", OrderState.CANCELED), ("CANCELED", "0.4", OrderState.CANCELED),
            ("EXPIRED", "0", OrderState.CANCELED), ("REJECTED", "0", OrderState.FAILED),
            ("REJECTED", "0.4", OrderState.CANCELED),  # what has filled is not undone
        ):
            with self.subTest(word=word, filled=filled):
                self.events.clear()
                order = await self.place_order()
                if filled != "0":
                    self.stand_in.fill(order.client_order_id, filled, 99, "0.1")
                self.stand_in.end_order(order.client_order_id, word)  # it only sets the word that the exchange has for it
                self.assertTrue(await self.read())
                self.assertIs(state, order.current_state)
                self.assertEqual(Decimal(filled), order.executed_amount_base)
                self.assertEqual(state in end_events, order.client_order_id not in self.connector.in_flight_orders)
                fills = [] if filled == "0" else ["OrderFilledEvent"]
                self.assertEqual(["BuyOrderCreatedEvent", *fills, *end_events.get(state, [])], self.event_names)
                await self.connector._update_balances()  # what the order held is free for the next one

    async def test_an_expired_order_with_a_fill_books_the_fill_and_ends_canceled(self):
        order = await self.place_order()
        self.stand_in.fill(order.client_order_id, "0.4", 99, "0.1")
        self.stand_in.end_order(order.client_order_id, CryptoComDialect.EXPIRED)
        self.assertTrue(await self.read())
        self.assertIs(OrderState.CANCELED, order.current_state)
        self.assertEqual(["BuyOrderCreatedEvent", "OrderFilledEvent", "OrderCancelledEvent"], self.event_names)
        fill, = self.fills
        self.assertEqual((Decimal("0.4"), Decimal(99)), (fill.amount, fill.price))
        self.assertEqual([TokenAmount("USD", Decimal("0.1"))], fill.trade_fee.flat_fees)
        self.assertTrue(await self.read())
        self.assertEqual(3, len(self.events))
        self.assert_only_these_were_sent(order.client_order_id)

    async def test_a_state_that_is_not_in_the_list_changes_nothing(self):
        order = await self.place_order()
        self.stand_in.fill(order.client_order_id, "0.4", 99, "0.1")
        for word in ("DONE", "active", "", None, 7, ["ACTIVE"]):
            with self.subTest(word=word):
                self.change_next_row(order, status=word)
                self.assertFalse(await self.read())
                self.assertIs(OrderState.OPEN, order.current_state)
                self.assertEqual(0, order.executed_amount_base)
        self.assertTrue(await self.read())
        self.assertEqual(Decimal("0.4"), order.executed_amount_base)


class TestFills(CryptoComOrdersTestCase):
    async def filled_order(self, *fill, without=(), **changes) -> InFlightOrder:
        """Places a small order that fills with all of its amount, and reads it once. See change_next_row for the changes."""
        order = await self.place_order(amount="0.1")
        self.stand_in.fill(order.client_order_id, "0.1", *fill)
        self.change_next_row(order, without, **changes)
        self.assertTrue(await self.read())
        self.assertIs(OrderState.FILLED, order.current_state)
        return order

    async def test_each_look_books_what_is_new_in_the_running_totals(self):
        order = await self.place_order()
        order_id = order.client_order_id
        before = self.connector.balance_generation("USD")
        self.assertIsNotNone(before)
        self.patch(self.connector, "_time", return_value=before + 1)
        self.stand_in.fill(order_id, "0.2", 99, "0.05")
        self.stand_in.fill(order_id, "0.1", 90, "0.01")
        self.assertTrue(await self.read())
        self.assertEqual(before, self.connector.balance_generation("USD"))
        self.assertEqual(self.TAKER_FEE, self.connector.buy_reserve_rate(self.PAIR))
        self.assertTrue(self.connector.SELL_FEE_CAN_BE_IN_BASE)
        await self.connector._update_balances()
        self.assertEqual(before + 1, self.connector.balance_generation("USD"))
        self.stand_in.fill(order_id, "0.7", 95, "0.04")
        self.assertTrue(await self.read())
        self.assertEqual([
            (f"{order_id}-0.3", Decimal("0.3"), Decimal(96), [TokenAmount("USD", Decimal("0.06"))]),
            (f"{order_id}-1", Decimal("0.7"), Decimal(95), [TokenAmount("USD", Decimal("0.04"))]),
        ], [(fill.exchange_trade_id, fill.amount, fill.price, fill.trade_fee.flat_fees) for fill in self.fills])
        self.assertEqual(
            ["BuyOrderCreatedEvent", "OrderFilledEvent", "OrderFilledEvent", "BuyOrderCompletedEvent"], self.event_names)
        self.assertEqual({"rest_poll"}, {fill.source_channel for fill in order.order_fills.values()})

    async def test_the_same_totals_are_booked_once_also_after_a_restart(self):
        order_id = (await self.place_order()).client_order_id
        self.stand_in.fill(order_id, "0.4", 99, "0.1")
        for _ in range(3):
            self.assertTrue(await self.read())
        self.assertEqual([f"{order_id}-0.4"], [fill.exchange_trade_id for fill in self.fills])
        await self.restart()
        self.assertTrue(await self.read())
        self.assertEqual([], self.fills)
        order = self.connector.in_flight_orders[order_id]
        self.assertEqual(Decimal("0.4"), order.executed_amount_base)
        self.stand_in.fill(order_id, "0.6", 99, "0.2")
        self.assertTrue(await self.read())
        fill, = self.fills
        self.assertEqual((f"{order_id}-1", Decimal("0.6")), (fill.exchange_trade_id, fill.amount))
        self.assertEqual([TokenAmount("USD", Decimal("0.2"))], fill.trade_fee.flat_fees)
        self.assertIs(OrderState.FILLED, order.current_state)
        self.assert_only_these_were_sent(order_id)

    async def test_a_negative_fee_is_booked_and_logged_as_it_came(self):
        order_id = (await self.place_order()).client_order_id
        booked = []
        for amount, fee, total in (("0.4", "-0.3", "-0.3"), ("0.6", "-0.2", "-0.5")):
            self.stand_in.fill(order_id, amount, 99, fee)
            with self.assertLogs(level="INFO") as logs:
                self.assertTrue(await self.read())
                self.assertTrue(await self.read())  # nothing is new, so there is no second line
            lines = [line for line in logs.output if "the exchange reports a fee of" in line]
            self.assertEqual(1, len(lines))
            self.assertIn(f"a fee of {total} USD.", lines[0])
            booked += [fill.trade_fee.flat_fees for fill in self.fills]
            await self.restart()
        self.assertEqual([[TokenAmount("USD", Decimal("-0.3"))], [TokenAmount("USD", Decimal("-0.2"))]], booked)

    @staticmethod
    def fees_of(order: InFlightOrder):
        return [(charge.token, charge.amount) for fill in order.order_fills.values() for charge in fill.fee.flat_fees]

    async def test_the_fee_of_a_fill_is_what_the_total_has_changed_by_up_or_down(self):
        """What a total means that falls or changes its sign is not known. The rule is the same for each, also after a restart."""
        for totals, booked in (
            (("0.3", "0.5"), ("0.3", "0.2")), (("-0.3", "-0.5"), ("-0.3", "-0.2")), (("0.3", "0.2"), ("0.3", "-0.1")),
            (("-0.3", "-0.2"), ("-0.3", "0.1")), (("0.3", "-0.2"), ("0.3", "-0.5")), (("0.3", "0.3"), ("0.3", "0")),
        ):
            for has_restart in (False, True):
                with self.subTest(totals=totals, has_restart=has_restart):
                    order_id = (await self.place_order(amount="0.2")).client_order_id
                    for total in totals:
                        order = self.connector.in_flight_orders[order_id]
                        self.stand_in.fill(order_id, "0.1", 99, "0")
                        self.change_next_row(order, cumulative_fee=total)
                        self.assertTrue(await self.read())
                        if has_restart:
                            await self.restart()
                    self.assertIs(OrderState.FILLED, order.current_state)
                    self.assertEqual([("USD", Decimal(fee)) for fee in booked], self.fees_of(order))

    async def test_a_total_fee_that_changes_without_a_fill_counts_with_the_next_fill(self):
        order = await self.place_order()
        self.stand_in.fill(order.client_order_id, "0.4", 99, "0.3")
        self.assertTrue(await self.read())
        for total in ("0.1", "-0.4"):
            self.change_next_row(order, cumulative_fee=total)
            self.assertTrue(await self.read())
        self.stand_in.fill(order.client_order_id, "0.6", 99, "0.2")
        self.assertTrue(await self.read())
        self.assertEqual([("USD", Decimal("0.3")), ("USD", Decimal("0.2"))], self.fees_of(order))

    async def test_a_total_fee_is_saved_only_with_the_fill_that_is_booked_with_it(self):
        """
        An order whose placing had no answer gets its id from the first look at it, and is saved with that at once. If the bot
        stops right then, the fee that this look has named is booked nowhere, so nothing may be counted from it later.
        """
        for filled in ("0", "0.1"):
            with self.subTest(filled=filled):
                self.stand_in.refuse_next(PLACE_PATH, 503, "50001", is_carried_out=True)
                order_id = (await self.place_order(amount="0.1")).client_order_id
                self.assertEqual("UNKNOWN", self.saved_orders()[order_id]["exchange_order_id"])
                if filled != "0":
                    self.stand_in.fill(order_id, filled, 99, "0.2")
                self.change_next_row(self.connector.in_flight_orders[order_id], cumulative_fee="0.3")
                # The bot stops before the fill is booked, if there is one.
                self.patch(self.connector._order_tracker, "process_trade_update", side_effect=RuntimeError("made up"))
                self.assertIs(filled == "0", await self.read())
                saved = self.saved_orders()[order_id]
                self.assertEqual(
                    (self.stand_in.orders[order_id].exchange_order_id, {}), (saved["exchange_order_id"], saved["order_fills"]))
                await self.restart()
                order = self.connector.in_flight_orders[order_id]
                if filled == "0":
                    self.stand_in.fill(order_id, "0.1", 99, "0.2")
                self.assertTrue(await self.read())
                self.assertIs(OrderState.FILLED, order.current_state)
                self.assertEqual([("USD", Decimal("0.2"))], self.fees_of(order))

    async def test_the_next_total_after_an_estimate_makes_the_sum_right(self):
        """Whatever sign the exchange gives to a fee: after the last fill all that is booked adds up to the total that it names."""
        estimate = 99 * Decimal("0.2") * self.DEFAULT_TAKER_FEE
        for sign in ("", "-"):
            with self.subTest(sign=sign):
                order = await self.place_order()
                for amount, total in (("0.4", f"{sign}0.3"), ("0.2", None), ("0.4", f"{sign}0.9")):
                    self.stand_in.fill(order.client_order_id, amount, 99, "0")
                    self.change_next_row(order, cumulative_fee=total)
                    self.assertTrue(await self.read())
                self.assertEqual(
                    [("USD", Decimal(f"{sign}0.3")), ("USD", estimate), ("USD", Decimal(f"{sign}0.6") - estimate)],
                    self.fees_of(order))
                self.assertEqual(Decimal(f"{sign}0.9"), sum(amount for _, amount in self.fees_of(order)))

    async def test_the_line_about_a_fee_comes_only_with_a_fill_that_is_booked_with_it(self):
        order = await self.place_order()
        order_id, key, account = order.client_order_id, self.dialect.key, self.dialect.account
        self.stand_in.fill(order_id, "0.1", 99, "-0.1")
        with self.assertLogs(level="DEBUG") as logs:
            for changes in ({"cumulative_value": "0"}, {"status": "DONE"}, {"instrument_name": "another"}, {"order_id": "7"}):
                self.change_next_row(order, **changes)
                self.assertFalse(await self.read())
            self.assertEqual({}, order.order_fills)
            for fills, no_token in enumerate(([key], {"account": account}, key), start=1):
                self.change_next_row(order, fee_instrument_name=no_token)
                self.assertTrue(await self.read())
                self.assertEqual(fills, len(order.order_fills))
                self.stand_in.fill(order_id, "0.1", 99, "-0.1")
        said = "\n".join(logs.output)
        self.assertNotIn("the exchange reports a fee of", said)
        self.assertNotIn(key, said)
        self.assertNotIn(account, said)
        with self.assertLogs(level="INFO") as logs:
            self.assertTrue(await self.read())
        self.assertIn(
            f"Order {order_id}: for the 0.4 that have filled so far the exchange reports a fee of -0.4 USD.",
            "\n".join(logs.output))
        estimate = 99 * Decimal("0.1") * self.DEFAULT_TAKER_FEE
        self.assertEqual([("USD", estimate)] * 3 + [("USD", Decimal("-0.4") - 3 * estimate)], self.fees_of(order))

    async def test_a_fee_is_in_the_token_that_the_exchange_names(self):
        self.dialect.fee_token = "COIN"
        await self.filled_order(99, "-0.0005")
        self.assertEqual([TokenAmount("COIN", Decimal("-0.0005"))], self.fills[0].trade_fee.flat_fees)

    async def test_a_fee_that_is_not_known_is_an_estimate_that_is_marked(self):
        """By DEFAULT_FEES and not by the fee that the owner has set: so the shared base has it for every exchange."""
        self.assertNotEqual(self.TAKER_FEE, self.DEFAULT_TAKER_FEE)
        for without, changes in (
            (("cumulative_fee",), {}), (("fee_instrument_name",), {}), ((), {"cumulative_fee": None}),
            ((), {"cumulative_fee": ""}), ((), {"cumulative_fee": "abc"}), ((), {"cumulative_fee": True}),
            ((), {"fee_instrument_name": None}), ((), {"fee_instrument_name": ""}), ((), {"fee_instrument_name": ["USD"]}),
            ((), {"fee_instrument_name": "US D"}), ((), {"fee_instrument_name": "U" * 21}),
        ):
            with self.subTest(without=without, changes=changes):
                order = await self.filled_order(98, "0.5", without=without, **changes)
                fill, = order.order_fills.values()
                self.assertEqual("rest_poll (fee estimated)", fill.source_channel)
                self.assertEqual([TokenAmount("USD", 98 * Decimal("0.1") * self.DEFAULT_TAKER_FEE)], fill.fee.flat_fees)

    async def test_the_fills_of_a_post_only_order_are_the_ones_of_a_maker(self):
        for order_type, role in ((LIMIT_MAKER, "maker"), (LIMIT, "taker")):
            with self.subTest(order_type=order_type):
                order_id = (await self.place_order(order_type=order_type)).client_order_id
                self.stand_in.fill(order_id, "0.4", 99, "0.1")
                self.assertTrue(await self.read())
                with self.sql.get_new_session() as session:
                    self.assertEqual(role, session.query(TradeFill).filter_by(order_id=order_id).one().liquidity_role)
                await self.restart()
                fill, = self.connector.in_flight_orders[order_id].order_fills.values()
                self.assertIs(role == "taker", fill.is_taker)
                self.assertTrue(await self.read())  # no new order is accepted before the one that came back was looked up

    async def test_a_new_fill_waits_for_a_report_that_has_the_value(self):
        """The average price is the one of all fills together. With it the second fill here would have a wrong price for good."""
        order_id = (await self.place_order()).client_order_id
        for fills_of_the_stand_in, booked in (
            ((("0.5", 90), ("0.3", 98)), [(Decimal("0.8"), Decimal(93))]),
            ((("0.1", 99), ("0.1", 101)), [(Decimal("0.8"), Decimal(93)), (Decimal("0.2"), Decimal(100))]),
        ):
            first, second = fills_of_the_stand_in
            order = self.connector.in_flight_orders[order_id]
            before = order.executed_amount_base
            self.stand_in.fill(order_id, *first, "0.1")
            for without in (("cumulative_value",), ("cumulative_value", "avg_price")):
                self.change_next_row(order, without=without)
                self.assertFalse(await self.read())
                self.assertEqual(before, order.executed_amount_base)
            await self.restart()
            order = self.connector.in_flight_orders[order_id]
            self.stand_in.fill(order_id, *second, "0.1")
            self.assertTrue(await self.read())
            self.assertEqual(booked, [(fill.fill_base_amount, fill.fill_price) for fill in order.order_fills.values()])
        self.assertIs(OrderState.FILLED, order.current_state)
        self.assertEqual(self.stand_in.orders[order_id].filled_quote, order.executed_amount_quote)
        self.assert_only_these_were_sent(order_id)

    async def test_an_end_without_a_new_fill_needs_no_value(self):
        for filled in ("0", "0.4"):
            with self.subTest(filled=filled):
                order = await self.place_order()
                if filled != "0":
                    self.stand_in.fill(order.client_order_id, filled, 99, "0.1")
                    self.assertTrue(await self.read())
                self.stand_in.end_order(order.client_order_id, CryptoComDialect.CANCELED)
                self.change_next_row(order, without=("cumulative_value",))
                self.assertTrue(await self.read())
                self.assertEqual((OrderState.CANCELED, Decimal(filled)), (order.current_state, order.executed_amount_base))

    async def test_the_time_of_a_fill_is_the_one_of_the_exchange_if_it_says_one(self):
        for update_time, expected in (
            ("1613575617173", 1613575617.173), (1613575617173, 1613575617.173), (None, None), ("", None), ("abc", None),
            ("0", None), (True, None), ("-5", None), ("1" * 30, None), ("1E+999999", None),
        ):
            with self.subTest(update_time=update_time):
                fill, = (await self.filled_order(99, "0.1", update_time=update_time)).order_fills.values()
                if expected is None:
                    self.assertAlmostEqual(time.time(), fill.fill_timestamp, delta=60)
                else:
                    self.assertEqual(expected, fill.fill_timestamp)

    async def test_the_list_of_the_trades_is_never_asked_for(self):
        order = await self.place_order()
        self.stand_in.fill(order.client_order_id, "0.4", 99, "0.1")
        self.assertTrue(await self.read())
        await self.restart()
        self.stand_in.fill(order.client_order_id, "0.6", 99, "0.1")
        self.assertTrue(await self.read())
        self.assertEqual({
            PLACE_PATH, ORDER_PATH, CryptoComDialect.BALANCES_PATH, CryptoComDialect.INSTRUMENTS_PATH,
            CryptoComDialect.BOOK_PATH, CryptoComDialect.TICKERS_PATH}, {request.path for request in self.stand_in.requests})


class TestLookUp(CryptoComOrdersTestCase):
    async def test_an_order_is_asked_for_by_its_client_order_id_only(self):
        order = await self.place_order()
        self.assertTrue(await self.read())
        self.assertEqual([{"client_oid": order.client_order_id}], self.parameters_of(ORDER_PATH))
        request, = self.stand_in.requests_for(ORDER_PATH)
        self.assertEqual("POST", request.method)
        self.assertTrue(self.dialect.is_signed(request))

    async def test_the_documented_example_can_be_read(self):
        """It is about a perpetual. So the spot instrument that is made for this test has the same symbol."""
        symbol = DOCUMENTED_ORDER["instrument_name"]
        self.dialect.instruments = [spot_instrument("COIN", symbol=symbol)]
        self.stand_in.set_quote(symbol, "50113.5", "50126")
        await self.connector._update_trading_rules()
        await self.connector._update_quotes([self.PAIR])
        order = await self.place_order(amount="0.01", price="50000")
        self.dialect.results[ORDER_PATH] = {**DOCUMENTED_ORDER, "client_oid": order.client_order_id}
        self.assertEqual(
            PolledOrderSnapshot(
                client_order_id=order.client_order_id, exchange_order_id="19848525", trading_pair=self.PAIR, is_buy=True,
                state=OrderState.OPEN, cumulative_base=Decimal(0), cumulative_quote=Decimal(0), average_price=Decimal(0),
                cumulative_fee=Decimal(0), fee_token="USD", update_time=1613575617.173),
            await self.connector._request_order_snapshot(order))

    async def test_an_answer_that_does_not_fit_the_order_changes_nothing(self):
        order = await self.place_order()
        self.stand_in.fill(order.client_order_id, "0.4", 99, "0.1")
        for without, changes in (
            ((), {"client_oid": "another"}), ((), {"order_id": "another"}), (("order_id",), {}), ((), {"order_id": True}),
            ((), {"order_id": "7"}), ((), {"order_id": 0}),
            ((), {"instrument_name": self.OTHER_SYMBOL}), ((), {"instrument_name": None}), (("instrument_name",), {}),
            # No pair here has one of these two. Neither is the instrument that the order was sent for.
            ((), {"instrument_name": "BTCUSD-PERP"}), ((), {"instrument_name": "COIN_USDT"}),
            ((), {"side": "SELL"}), ((), {"side": "buy"}), (("side",), {}), ((), {"side": ["BUY"]}),
            (("cumulative_quantity",), {}), ((), {"cumulative_fee": "1E-99"}), ((), {"cumulative_fee": "1E+9999999"}),
            *(((), {"cumulative_quantity": value}) for value in (None, "", "abc", "NaN", True, [], "-0.1", "1.1")),
            *(((), {"cumulative_value": value}) for value in ("abc", "0", "-1", True)), ((), {"avg_price": "abc"}),
        ):
            with self.subTest(without=without, changes=changes):
                self.change_next_row(order, without, **changes)
                self.assertFalse(await self.read())
                self.assertIs(OrderState.OPEN, order.current_state)
                self.assertEqual(["BuyOrderCreatedEvent"], self.event_names)
        for result in (None, [], "ACTIVE", {}):
            with self.subTest(result=result):
                self.stand_in.change_next_answer(ORDER_PATH, result=result)
                self.assertFalse(await self.read())
                self.assertEqual(["BuyOrderCreatedEvent"], self.event_names)
        self.assertTrue(await self.read())
        self.assertEqual(Decimal("0.4"), order.executed_amount_base)

    async def test_an_order_is_read_to_its_end_whatever_becomes_of_its_instrument(self):
        """The order keeps the symbol that it was sent for, also over a restart. No other one is taken for it."""
        listed, other = self.dialect.instruments, spot_instrument("OTHER")
        for instruments in (
            [spot_instrument("COIN", tradable=False), other], [other], [spot_instrument("COIN", symbol="COIN_USD_2"), other],
        ):
            with self.subTest(instruments=instruments):
                self.dialect.instruments = listed
                await self.connector._update_trading_rules()
                await self.connector._update_quotes([self.PAIR])
                order_id = (await self.place_order(amount="0.5")).client_order_id
                self.dialect.instruments = instruments
                await self.connector._update_trading_rules()
                self.assertNotIn(self.SYMBOL, [market.symbol for market in self.connector.markets.values()])
                self.stand_in.fill(order_id, "0.2", 99, "0.1")
                self.assertTrue(await self.read())
                self.assertEqual(Decimal("0.2"), self.connector.in_flight_orders[order_id].executed_amount_base)
                await self.restart()
                order = self.connector.in_flight_orders[order_id]
                self.stand_in.fill(order_id, "0.3", 99, "0.1")
                self.change_next_row(order, instrument_name="COIN_USD_2")
                self.assertFalse(await self.read())
                self.assertEqual(Decimal("0.2"), order.executed_amount_base)
                self.assertTrue(await self.read())
                self.assertIs(OrderState.FILLED, order.current_state)
                self.assertEqual({}, self.connector.in_flight_orders)


class TestEnds(CryptoComOrdersTestCase):
    def known_orders(self) -> List[Set[str]]:
        """Of which orders the connector has a symbol, and of which that a look-up has given a report that could be used."""
        return [set(self.connector._sent_symbols), set(self.connector._looked_up_orders)]

    async def test_what_only_this_connector_knows_of_an_order_goes_with_its_end(self):
        resting = (await self.place_order(amount="0.1")).client_order_id
        self.stand_in.fill(resting, "0.05", 99, "0.01")
        self.assertTrue(await self.read())
        self.assertEqual([{resting}] * 2, self.known_orders())
        # The exchange refuses the first one. The second one is never sent, as there is not enough money for it.
        self.stand_in.refuse_next(PLACE_PATH, 400, "213")
        for amount in ("0.1", "50"):
            with self.subTest(amount=amount):
                self.assertIs(OrderState.FAILED, (await self.place_order(amount=amount)).current_state)
                self.assertEqual([{resting}] * 2, self.known_orders())
        self.assertEqual(2, len(self.stand_in.requests_for(PLACE_PATH)))
        for filled, word, total_fee in (
            ("0.1", "FILLED", "0.02"), ("0", "REJECTED", None), ("0", "EXPIRED", None), ("0.04", "CANCELED", "0.02"),
            ("0.04", "CANCELED", "0.05"),  # the total has changed since the fill
        ):
            with self.subTest(filled=filled, word=word, total_fee=total_fee):
                order = await self.place_order(amount="0.1")
                order_id = order.client_order_id
                if filled != "0":
                    self.stand_in.fill(order_id, filled, 99, "0.02")
                if word != "FILLED":  # that one ends with the first look at it
                    self.assertTrue(await self.read())
                    self.assertEqual([{resting, order_id}] * 2, self.known_orders())
                self.stand_in.end_order(order_id, word)
                if total_fee is not None:
                    self.stand_in.orders[order_id].fee = Decimal(total_fee)
                self.assertTrue(await self.read())
                self.assertFalse(order.is_open)
                self.assertEqual([{resting}] * 2, self.known_orders())
        # The last save is from the moment of the last end, so it still has that order.
        self.assertEqual({resting, order_id}, set(self.saved_orders()))
        await self.restart()
        self.assertEqual({resting}, set(self.connector.in_flight_orders))
        self.assertEqual([{resting}, set()], self.known_orders())

    async def test_an_answer_that_comes_after_the_end_of_its_order_is_still_about_its_instrument(self):
        """So the one line about what is not booked any more comes, and not one about another pair."""
        order_id = (await self.place_order()).client_order_id
        self.stand_in.fill(order_id, "0.4", 99, "0.1")
        read_account = self.connector._read_account

        async def read_account_too_late(*args):
            answer = await read_account(*args)
            self.connector.stop_tracking_order(order_id)
            return answer

        self.patch(self.connector, "_read_account", side_effect=read_account_too_late)
        with self.assertLogs(level="ERROR") as logs:
            self.assertTrue(await self.read())
        self.assertIn(
            f"Order {order_id} has ended with a filled amount of 0, but now the exchange says 0.4.", "".join(logs.output))
        self.assertEqual([], self.fills)
