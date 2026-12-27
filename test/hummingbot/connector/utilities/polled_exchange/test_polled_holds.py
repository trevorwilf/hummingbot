"""What an order holds until a balance of the exchange has it, when the balances are asked for, and the amount steps."""

import asyncio
import math
from decimal import Decimal
from itertools import product
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    PlacingTestCase,
    PlainPolledExchange,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS, polled_exchange_base
from hummingbot.connector.utilities.polled_exchange.polled_errors import (
    PolledAnswerIncompleteError,
    PolledAuthError,
    PolledRefusalError,
)
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import BuyOrderCompletedEvent, MarketEvent

UNKNOWN = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
BALANCES_PATH = PlainDialect.BALANCES_PATH
PLACE_PATH = PlainDialect.PLACE_PATH


class HoldsTestCase(PlacingTestCase):
    """The exchange has 900 USD and 2 COIN available. A buy order for 1 COIN at 100 USD holds 101 USD."""

    limits = None  # those of the owner

    @property
    def available(self):
        return self.connector.get_available_balance("USD")

    async def restart_with(self, saved_order, **changes):
        """As after a crash, if this order had been saved with these changes, and no other one."""
        await self.restart_with_all({saved_order["client_order_id"]: {**saved_order, **changes}})

    async def restart_with_all(self, saved_orders):
        self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR], balance_asset_limit=self.limits)
        self.start_recorder(self.connector)
        self.connector.restore_tracking_states(saved_orders)
        await self.prepare()

    def balance_requests(self):
        return len(self.stand_in.requests_for(BALANCES_PATH))

    async def place_with_unknown_outcome(self):
        self.stand_in.refuse_next(PLACE_PATH, 503, "BUSY", is_carried_out=True)
        order = await self.place()
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        return order

    def hold_the_balances(self):
        """
        The exchange answers each request for the balances at once, but the answer arrives only after its own event. That
        goes for a refusal too. self.most_at_once says how many requests were under way at the same time.
        """
        request_balances, arrivals, under_way = self.connector._request_balances, [], []
        self.most_at_once = 0

        async def request():
            answer, refusal, may_arrive = None, None, asyncio.Event()
            under_way.append(may_arrive)
            self.most_at_once = max(self.most_at_once, len(under_way))
            try:
                answer = await request_balances()
            except Exception as error:
                refusal = error
            arrivals.append(may_arrive)
            await may_arrive.wait()
            under_way.remove(may_arrive)
            if refusal is not None:
                raise refusal
            return answer

        self.patch(self.connector, "_request_balances", request)
        return arrivals

    async def ask_for_the_balances(self, arrivals):
        """The exchange has answered when this returns. The answer is still under way."""
        asked = len(arrivals)
        asking = asyncio.ensure_future(self.connector._update_balances())
        await self.until(lambda: len(arrivals) > asked)
        return asking

    async def ask_at_the_same_time(self, arrivals, *faults):
        """
        One caller for each fault, or for None, and all of them ask at the same moment. Gives what each of them got. The
        request of the next one leaves only after the answer to the one before has arrived.
        """
        callers = [asyncio.ensure_future(self.connector._update_balances()) for _ in faults]
        first = len(arrivals)
        for number, fault in enumerate(faults, start=first):
            if fault is not None:
                self.stand_in.refuse_next(BALANCES_PATH, *fault)
            if number > first:
                arrivals[number - 1].set()
            await self.until(lambda: len(arrivals) > number)
        arrivals[-1].set()
        results = await asyncio.gather(*callers, return_exceptions=True)
        self.assertEqual(1, self.most_at_once)
        return results


class TestWhatAnOrderHolds(HoldsTestCase):
    async def test_a_buy_order_holds_its_value_with_the_fee_and_a_sell_order_its_amount(self):
        may_arrive = self.hold_the_answers()
        buying = self.start_order(TradeType.BUY, "2", "100")
        selling = self.start_order(TradeType.SELL, "0.5", "101")
        await self.until(lambda: len(self.answered) == 2)
        self.assertEqual(
            {buying: ("USD", Decimal(202)), selling: ("COIN", Decimal("0.5"))}, self.connector._holds)
        self.assertEqual({"USD": Decimal(698), "COIN": Decimal("1.5")}, self.connector.available_balances)
        self.assertEqual({"USD": Decimal(1000), "COIN": Decimal(3)}, self.connector.get_all_balances())
        may_arrive.set()
        await self.outcome_of(buying)
        await self.outcome_of(selling)

    async def test_the_hold_of_a_buy_order_has_the_fee_of_a_taker(self):
        get_fee = self.patch(
            self.connector, "_get_fee", return_value=AddedToCostTradeFee(percent=Decimal("0.02")))
        order = await self.place()
        self.assertEqual(("USD", Decimal(102)), self.connector._holds[order.client_order_id])
        self.assertIs(False, get_fee.call_args.args[-1])

    async def test_two_orders_placed_at_once_cannot_both_count_on_the_same_funds(self):
        """Each of them alone could be paid. A buy order for 5 COIN holds 505 USD, and 900 are there."""
        for trade_type, amount, token, left in (
                (TradeType.BUY, "5", "USD", Decimal(395)), (TradeType.SELL, "1.5", "COIN", Decimal("0.5"))):
            with self.subTest(trade_type):
                first, second = self.start_order(trade_type, amount), self.start_order(trade_type, amount)
                self.assertEqual(OrderState.OPEN, (await self.outcome_of(first)).current_state)
                self.assertEqual(OrderState.FAILED, (await self.outcome_of(second)).current_state)
                self.assertEqual((1, 0), (len(self.sent_orders(first)), len(self.sent_orders(second))))
                failure = self.failed.event_log[-1]
                self.assertEqual((second, "OrderNotSentError"), (failure.order_id, failure.error_type))
                self.assertIn(f"The available balance of {token} is lower", failure.error_message)
                self.assertIn(first, self.connector._holds)
                self.assertNotIn(second, self.connector._holds)
                self.assertEqual(left, self.connector.get_available_balance(token))
        # What is left can be used, but the fee has to fit in too: 3.95 COIN would cost 398.95 USD.
        self.assertEqual(OrderState.FAILED, (await self.place(amount="3.95")).current_state)
        self.assertEqual(OrderState.OPEN, (await self.place(amount="3.9")).current_state)
        self.assertEqual(Decimal("1.1"), self.available)

    async def test_the_available_balance_is_never_below_zero_and_no_token_appears(self):
        may_arrive = self.hold_the_answers()
        del self.stand_in.balances["COIN"]
        self.stand_in.set_balance("USD", 50, 50)
        orders = [self.start_order(TradeType.BUY), self.start_order(TradeType.SELL)]
        await self.until(lambda: len(self.answered) == 2)
        await self.connector._update_balances()
        self.assertEqual({"USD": Decimal(0)}, self.connector.available_balances)
        self.assertEqual({"USD": Decimal(50)}, self.connector.get_all_balances())
        may_arrive.set()
        for order_id in orders:
            await self.outcome_of(order_id)

    async def test_orders_that_wait_are_sent_only_as_far_as_the_newest_balance_goes(self):
        """All of them can be paid when they are placed. Then they wait for the rate limit, and a lower balance comes in."""
        for trade_type, amounts, token, available, states in (
                (TradeType.BUY, ("5",), "USD", 100, (OrderState.FAILED,)),
                (TradeType.BUY, ("5", "3"), "USD", 600, (OrderState.OPEN, OrderState.FAILED)),
                (TradeType.SELL, ("1.2", "0.7"), "COIN", "1.5", (OrderState.OPEN, OrderState.FAILED))):
            with self.subTest(trade_type=trade_type, amounts=amounts):
                self.stand_in.set_balance("USD", 1000, 900)
                await self.connector._update_balances()
                self.assertEqual({}, self.connector._holds)
                waiting, may_go_on = self.hold_the_rate_limit()
                orders = [self.start_order(trade_type, amount) for amount in amounts]
                await self.until(lambda: len(waiting) == len(orders))
                self.stand_in.set_balance(token, 1000, available)
                await self.connector._update_balances()
                self.assertEqual(orders, list(self.connector._holds))
                may_go_on.set()
                self.assertEqual(states, tuple([(await self.outcome_of(order_id)).current_state for order_id in orders]))
                self.assertEqual(
                    [int(state is OrderState.OPEN) for state in states],
                    [len(self.sent_orders(order_id)) for order_id in orders])
                failure = self.failed.event_log[-1]
                self.assertEqual((orders[-1], "OrderNotSentError"), (failure.order_id, failure.error_type))
                self.assertIn(f"The available balance of {token} is lower", failure.error_message)
        self.assertEqual(set(), self.connector._waiting_to_be_sent)

    async def test_a_fee_that_has_risen_counts_for_the_orders_that_hold_something_already(self):
        """The first order holds 101 of the 203 USD. By the fee of today each of the two can cost 102 USD."""
        self.stand_in.set_balance("USD", 1000, 203)
        await self.connector._update_balances()
        first = await self.place_with_unknown_outcome()
        self.assertEqual(Decimal(102), self.available)
        get_fee, requests = self.patch(self.connector, "_get_fee"), self.balance_requests()
        # Whoever asks hears of it at once, in both ways to ask. If the fee falls, the saved hold still counts.
        for percent, left in (("0.02", 101), ("0.03", 100), ("0.005", 102), ("0.02", 101)):
            with self.subTest(percent=percent):
                get_fee.return_value = AddedToCostTradeFee(percent=Decimal(percent))
                self.assertEqual(Decimal(left), self.available)
        for percent, left in (("0.03", 100), ("0.02", 101)):
            with self.subTest(percent=percent):
                get_fee.return_value = AddedToCostTradeFee(percent=Decimal(percent))
                self.assertEqual({"USD": Decimal(left), "COIN": Decimal(2)}, self.connector.available_balances)
        self.assertEqual(requests, self.balance_requests())
        refused = await self.place()
        self.assertEqual(OrderState.FAILED, refused.current_state)
        self.assertEqual([], self.sent_orders(refused.client_order_id))
        self.assertIn("The available balance of USD is lower", self.failed.event_log[-1].error_message)
        self.assertEqual({first.client_order_id: ("USD", Decimal(101))}, self.connector._holds)
        await self.connector._update_balances()
        self.assertEqual(Decimal(101), self.available)


class TestTheLimitOfTheOwner(HoldsTestCase):
    """The owner lets the bot use only 1 COIN and 300 USD of what is there."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.limits = {"plain_polled": {"COIN": Decimal(1), "USD": Decimal(300)}}
        # The settings do not know this exchange. So it would be an error to take the fee of the orders from there.
        self.connector = self.new_connector([self.PAIR, self.OTHER_PAIR], balance_asset_limit=self.limits)
        self.start_recorder(self.connector)
        await self.prepare()

    async def test_orders_placed_at_once_cannot_cost_more_than_the_limit(self):
        for trade_type, amount, token, left in (
                (TradeType.SELL, "0.75", "COIN", Decimal("0.25")), (TradeType.BUY, "2", "USD", Decimal(98))):
            with self.subTest(trade_type):
                first, second = self.start_order(trade_type, amount), self.start_order(trade_type, amount)
                self.assertEqual(OrderState.OPEN, (await self.outcome_of(first)).current_state)
                self.assertEqual(OrderState.FAILED, (await self.outcome_of(second)).current_state)
                self.assertEqual((1, 0), (len(self.sent_orders(first)), len(self.sent_orders(second))))
                failure = self.failed.event_log[-1]
                self.assertEqual((second, "OrderNotSentError"), (failure.order_id, failure.error_type))
                self.assertIn(f"The limit that is set for {token}", failure.error_message)
                self.assertEqual(left, self.connector.get_available_balance(token))
        # What is left can be used to the last bit, so no order counts twice.
        self.assertEqual(OrderState.FAILED, (await self.place(TradeType.SELL, "0.2501")).current_state)
        self.assertEqual(OrderState.OPEN, (await self.place(TradeType.SELL, "0.25")).current_state)
        self.assertEqual(Decimal(0), self.connector.get_available_balance("COIN"))

    async def test_what_is_filled_counts_once(self):
        self.fill(await self.place(TradeType.SELL, "0.75"), "0.5")
        self.assertEqual(OrderState.FAILED, (await self.place(TradeType.SELL, "0.2501")).current_state)
        self.assertEqual(OrderState.OPEN, (await self.place(TradeType.SELL, "0.25")).current_state)

    async def test_what_is_filled_of_a_buy_order_counts_once_and_the_rest_with_its_fee(self):
        """Of the 300 USD the fill has used 100, and the rest of the order can take 101."""
        self.fill(await self.place(TradeType.BUY, "2"), "1")
        self.assertEqual(Decimal(99), self.available)
        self.assertEqual(OrderState.FAILED, (await self.place(TradeType.BUY, "0.99")).current_state)  # 99.99 USD
        self.assertEqual(OrderState.OPEN, (await self.place(TradeType.BUY, "0.98")).current_state)

    async def test_an_open_order_counts_with_the_fee_of_a_taker_like_the_next_one(self):
        """Each buy order for 1 COIN at 100 USD can cost 102 USD. With the fee of a maker it would be 101."""
        self.limits["plain_polled"]["USD"] = Decimal(203)
        self.patch(self.connector, "_get_fee", side_effect=lambda *args: AddedToCostTradeFee(
            percent=Decimal("0.02") if args[-1] is False else Decimal("0.01")))
        first, second = self.start_order(), self.start_order()
        self.assertEqual(OrderState.OPEN, (await self.outcome_of(first)).current_state)
        self.assertEqual(OrderState.FAILED, (await self.outcome_of(second)).current_state)
        self.assertEqual((1, 0), (len(self.sent_orders(first)), len(self.sent_orders(second))))
        self.assertIn("The limit that is set for USD", self.failed.event_log[-1].error_message)
        self.assertEqual(Decimal(101), self.available)
        # It counts for as much when its hold has ended.
        await self.connector._update_balances()
        self.assertEqual({}, self.connector._holds)
        self.assertEqual(Decimal(101), self.available)
        self.assertEqual(OrderState.FAILED, (await self.place()).current_state)
        self.limits["plain_polled"]["USD"] = Decimal(204)
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)
        self.assertEqual(Decimal(0), self.available)

    async def test_an_order_counts_with_its_hold_or_with_the_fee_of_today_whichever_is_more(self):
        """By a fee of 2 percent a buy order for 1 COIN at 100 USD costs 102 USD, and by one of 1 percent 101."""
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        saved = self.saved_orders()[order_id]
        for held, percent in (("102", "0.01"), ("101", "0.02")):
            with self.subTest(held=held, percent=percent):
                self.limits["plain_polled"]["USD"] = Decimal(202)
                await self.restart_with(saved, polled_hold=["USD", held])
                self.patch(self.connector, "_get_fee", return_value=AddedToCostTradeFee(percent=Decimal(percent)))
                self.assertEqual({order_id: ("USD", Decimal(held))}, self.connector._holds)
                self.assertEqual(Decimal(100), self.available)
                refused = await self.place()
                self.assertEqual(OrderState.FAILED, refused.current_state)
                self.assertEqual([], self.sent_orders(refused.client_order_id))
                self.assertIn("The limit that is set for USD", self.failed.event_log[-1].error_message)
                self.limits["plain_polled"]["USD"] = Decimal(204)
                self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_after_a_restart_a_hold_takes_the_fee_of_today_from_the_balance_if_that_is_more(self):
        """101 USD were saved for the order. By now each buy order for 1 COIN can cost 102, and 203 are there."""
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        saved = self.saved_orders()[order_id]
        self.patch(PlainPolledExchange, "_get_fee", return_value=AddedToCostTradeFee(percent=Decimal("0.02")))
        for limits in ({}, {"USD": Decimal(204)}):
            with self.subTest(limits=limits):
                self.limits["plain_polled"] = limits
                self.stand_in.set_balance("USD", 1000, 203)
                await self.restart_with(saved)
                self.assertEqual({order_id: ("USD", Decimal(101))}, self.connector._holds)
                self.assertEqual(Decimal(101), self.available)
                refused = await self.place()
                self.assertEqual(OrderState.FAILED, refused.current_state)
                self.assertEqual([], self.sent_orders(refused.client_order_id))
                self.assertIn("The available balance of USD is lower", self.failed.event_log[-1].error_message)
                self.stand_in.set_balance("USD", 1000, 204)
                await self.connector._update_balances()
                self.assertEqual(OrderState.OPEN, (await self.place()).current_state)
                self.assertEqual(Decimal(0), self.available)

    async def test_a_fee_that_rises_while_an_order_waits_stops_it(self):
        """101 USD were checked and saved for the buy order. When it is about to leave, it can cost 102."""
        for limit in (Decimal(101), Decimal(300)):
            with self.subTest(limit=limit):
                self.limits["plain_polled"]["USD"] = limit
                get_fee = self.patch(
                    self.connector, "_get_fee", return_value=AddedToCostTradeFee(percent=Decimal("0.01")))
                waiting, may_go_on = self.hold_the_rate_limit()
                buying, selling = self.start_order(TradeType.BUY), self.start_order(TradeType.SELL, "0.5")
                await self.until(lambda: len(waiting) == 2)
                self.assertEqual(("USD", Decimal(101)), self.connector._holds[buying])
                get_fee.return_value = AddedToCostTradeFee(percent=Decimal("0.02"))
                may_go_on.set()
                self.assertEqual(OrderState.FAILED, (await self.outcome_of(buying)).current_state)
                self.assertEqual(OrderState.OPEN, (await self.outcome_of(selling)).current_state)
                self.assertEqual((0, 1), (len(self.sent_orders(buying)), len(self.sent_orders(selling))))
                failure = self.failed.event_log[-1]
                self.assertEqual((buying, "OrderNotSentError"), (failure.order_id, failure.error_type))
                self.assertIn("The fee has risen", failure.error_message)
                self.assertNotIn(buying, self.saved_orders())

    async def test_a_sell_order_that_the_exchange_has_named_counts_without_a_usable_price(self):
        """The first balance after the restart ends its hold. It still takes its 0.75 of the 1 COIN."""
        order = await self.place(TradeType.SELL, "0.75")
        order_id = order.client_order_id
        saved = self.saved_orders()[order_id]
        self.assertIn("polled_hold", saved)
        self.stand_in.set_balance("COIN", 3, "1.25")
        for price in ("NaN", "-100", "0"):
            with self.subTest(price=price):
                await self.restart_with(saved, price=price)
                self.assertEqual(
                    order.exchange_order_id, self.connector.in_flight_orders[order_id].exchange_order_id)
                self.assertEqual({}, self.connector._holds)
                self.assertEqual(Decimal("0.25"), self.connector.get_available_balance("COIN"))
                refused = await self.place(TradeType.SELL, "1")
                self.assertEqual(OrderState.FAILED, refused.current_state)
                self.assertEqual([], self.sent_orders(refused.client_order_id))
                self.assertIn("The limit that is set for COIN", self.failed.event_log[-1].error_message)
                self.assertEqual(OrderState.OPEN, (await self.place(TradeType.SELL, "0.25")).current_state)

    async def test_an_open_order_whose_cost_nobody_knows_leaves_nothing_of_the_limit(self):
        """As long as it has its hold, that says it. The first balance after the restart ends the hold."""
        order_id = (await self.place()).client_order_id
        saved = self.saved_orders()[order_id]
        for changes in ({"price": "NaN"}, {"price": "-100"}, {"amount": "0"}):
            with self.subTest(**changes):
                await self.restart_with(saved, **changes)
                self.assertEqual({}, self.connector._holds)
                self.assertEqual(Decimal(0), self.available)
                self.assertEqual(Decimal(1), self.connector.get_available_balance("COIN"))
                refused = await self.place(amount="0.1")
                self.assertEqual(OrderState.FAILED, refused.current_state)
                self.assertEqual([], self.sent_orders(refused.client_order_id))
                self.assertIn("The limit that is set for USD", self.failed.event_log[-1].error_message)
                await self.update(order_id, OrderState.CANCELED)
                self.assertEqual(Decimal(300), self.available)
                self.assertEqual(OrderState.OPEN, (await self.place(amount="0.1")).current_state)

    async def test_of_a_hold_only_the_part_that_is_not_filled_counts(self):
        """The order holds 102 USD. The fill has used 50 of the 300 USD, and the rest of the order can take 51."""
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        await self.restart_with(self.saved_orders()[order_id], polled_hold=["USD", "102"])
        self.fill(self.connector.in_flight_orders[order_id], "0.5")
        self.assertEqual(Decimal(199), self.available)
        # When the hold has ended, the rest counts with the fee of today, which is 1 percent.
        await self.update(order_id, OrderState.OPEN, "E-real")
        await self.connector._update_balances()
        self.assertEqual({}, self.connector._holds)
        self.assertEqual(Decimal("199.5"), self.available)

    async def test_a_saved_order_without_a_usable_price_never_adds_to_what_is_left(self):
        """
        With its price below zero it would, if it counted with that. Nobody can say what the buy order costs, and the sell
        order takes its 1 COIN. So nothing is left for another one of the same side until the order has ended.
        """
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        saved = self.saved_orders()[order_id]
        del saved["polled_hold"]
        for trade_type, left, reason in (
                (TradeType.BUY, (0, 1), "The available balance of USD is lower"),
                (TradeType.SELL, (300, 0), "The limit that is set for COIN")):
            for price in ("-100", "0", "NaN"):
                with self.subTest(trade_type=trade_type, price=price):
                    await self.restart_with(
                        saved, trade_type=trade_type.name, price=price, exchange_order_id=None,
                        last_state=str(OrderState.PENDING_CREATE.value))
                    self.assertEqual([order_id], list(self.connector.in_flight_orders))
                    self.assertEqual([order_id], list(self.connector._holds))
                    self.assertEqual(left, (self.available, self.connector.get_available_balance("COIN")))
                    refused = await self.place(trade_type, "0.1")
                    self.assertEqual(OrderState.FAILED, refused.current_state)
                    self.assertEqual([], self.sent_orders(refused.client_order_id))
                    self.assertIn(reason, self.failed.event_log[-1].error_message)
                    await self.update(order_id, OrderState.CANCELED)
                    await self.connector._update_balances()
                    self.assertEqual({}, self.connector._holds)
                    self.assertEqual(Decimal(300), self.available)
                    self.assertEqual(Decimal(1), self.connector.get_available_balance("COIN"))
                    refused = await self.place(TradeType.BUY, "3")  # 303 USD
                    self.assertEqual(OrderState.FAILED, refused.current_state)
                    self.assertEqual([], self.sent_orders(refused.client_order_id))
                    self.assertIn("The limit that is set for USD", self.failed.event_log[-1].error_message)
                    self.assertEqual(OrderState.OPEN, (await self.place(TradeType.BUY, "2.9")).current_state)
                    self.assertEqual(OrderState.OPEN, (await self.place(TradeType.SELL, "1")).current_state)

    async def test_a_partly_filled_sell_order_counts_even_without_an_id_a_hold_and_a_usable_price(self):
        """A fill can be known before the exchange order id. The order holds its 0.75 COIN, and 0.5 of them are open."""
        order_id = (await self.place(TradeType.SELL, "0.75")).client_order_id
        saved = self.saved_orders()[order_id]
        del saved["polled_hold"]
        saved.update(exchange_order_id=None, last_state=str(OrderState.PARTIALLY_FILLED.value),
                     executed_amount_base="0.25", executed_amount_quote="25")
        for price in ("NaN", "-100", "0"):
            with self.subTest(price=price):
                self.stand_in.set_balance("COIN", 3, "1.25")
                await self.restart_with(saved, price=price)
                self.assertEqual({order_id: ("COIN", Decimal("0.75"))}, self.connector._holds)
                self.assertEqual(Decimal("0.5"), self.connector.get_available_balance("COIN"))
                refused = [await self.place(TradeType.SELL, "1")]
                self.assertIn("The available balance of COIN is lower", self.failed.event_log[-1].error_message)
                self.stand_in.set_balance("COIN", 3, 3)
                await self.connector._update_balances()
                self.assertEqual(Decimal("0.5"), self.connector.get_available_balance("COIN"))
                refused.append(await self.place(TradeType.SELL, "0.5001"))
                self.assertIn("The limit that is set for COIN", self.failed.event_log[-1].error_message)
                for order in refused:
                    self.assertEqual(OrderState.FAILED, order.current_state)
                    self.assertEqual([], self.sent_orders(order.client_order_id))
                self.assertEqual(OrderState.OPEN, (await self.place(TradeType.SELL, "0.5")).current_state)

    async def test_a_saved_hold_counts_even_if_the_price_or_the_amount_cannot_be_used(self):
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        saved = self.saved_orders()[order_id]
        for changes in ({"price": "-100"}, {"price": "NaN"}, {"amount": "0"}):
            with self.subTest(**changes):
                await self.restart_with(saved, **changes)
                self.assertEqual({order_id: ("USD", Decimal(101))}, self.connector._holds)
                self.assertEqual(Decimal(199), self.available)

    async def test_the_last_step_of_a_large_order_still_counts(self):
        self.stand_in.dialect.amount_step = "0.00000001"
        await self.connector._update_trading_rules()
        self.stand_in.set_balance("COIN", 100, 100)
        await self.connector._update_balances()
        self.limits["plain_polled"]["COIN"] = Decimal(21)
        order = await self.place(TradeType.SELL, "20")
        self.fill(order, "19.99999999")
        self.assertEqual((OrderState.OPEN, True), (order.current_state, order.is_done))  # it only seems to be done
        for has_hold in (True, False):
            with self.subTest(has_hold=has_hold):
                self.assertEqual(has_hold, order.client_order_id in self.connector._holds)
                self.assertEqual(Decimal(1), self.connector.get_available_balance("COIN"))
                refused = await self.place(TradeType.SELL, "1.00000001")
                self.assertEqual(OrderState.FAILED, refused.current_state)
                self.assertEqual([], self.sent_orders(refused.client_order_id))
                self.assertIn("The limit that is set for COIN", self.failed.event_log[-1].error_message)
                await self.connector._update_balances()
        self.assertEqual(OrderState.OPEN, (await self.place(TradeType.SELL, "1")).current_state)

    async def test_an_order_that_was_refused_here_uses_nothing_of_the_limit(self):
        """The second one is placed before the end of the first one is reported."""
        refused, placed = self.start_order(TradeType.SELL, "1.5"), self.start_order(TradeType.SELL, "1")
        self.assertEqual(OrderState.FAILED, (await self.outcome_of(refused)).current_state)
        self.assertEqual(OrderState.OPEN, (await self.outcome_of(placed)).current_state)

    async def test_a_limit_that_is_lowered_while_orders_wait_counts_for_them(self):
        waiting, may_go_on = self.hold_the_rate_limit()
        first, second = self.start_order(TradeType.SELL, "0.4"), self.start_order(TradeType.SELL, "0.4")
        await self.until(lambda: len(waiting) == 2)
        self.limits["plain_polled"]["COIN"] = Decimal("0.5")
        may_go_on.set()
        self.assertEqual(OrderState.OPEN, (await self.outcome_of(first)).current_state)
        self.assertEqual(OrderState.FAILED, (await self.outcome_of(second)).current_state)
        self.assertEqual([first], [body["client_order_id"] for body in self.sent_orders()])


class TestTheEndOfAHold(HoldsTestCase):
    async def test_the_hold_of_a_placed_order_ends_with_the_next_answer(self):
        await self.place()
        self.assertEqual(Decimal(799), self.available)
        self.stand_in.set_balance("USD", 1000, 799)  # the exchange has reserved the funds by now
        await self.connector._update_balances()
        self.assertEqual({}, self.connector._holds)
        self.assertEqual(Decimal(799), self.available)

    async def test_the_hold_of_a_refused_order_ends_with_the_next_answer(self):
        self.stand_in.refuse_next(PLACE_PATH, 400, "NOT_ENOUGH_FUNDS")
        order = await self.place()
        self.assertEqual(OrderState.FAILED, order.current_state)
        self.assertEqual(Decimal(799), self.available)
        await self.connector._update_balances()
        self.assertEqual({}, self.connector._holds)
        self.assertEqual(Decimal(900), self.available)

    async def test_a_failed_request_ends_no_hold(self):
        order = await self.place()
        self.stand_in.refuse_next(BALANCES_PATH, 500, "INTERNAL")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_balances()
        self.assertEqual({order.client_order_id: ("USD", Decimal(101))}, self.connector._holds)
        self.assertEqual(Decimal(799), self.available)
        await self.connector._update_balances()
        self.assertEqual({}, self.connector._holds)
        self.assertEqual(Decimal(900), self.available)

    async def test_an_answer_with_more_available_than_in_total_counts_for_nothing(self):
        """300 USD were available, and the order holds 101 of them. The next answer that can be used would end its hold."""
        self.stand_in.set_balance("USD", 1000, 300)
        await self.connector._update_balances()
        order = await self.place()
        for total, available in ((100, 900), ("899.99", 900), (0, "0.01"), (-5, 900)):
            with self.subTest(total=total, available=available):
                self.stand_in.set_balance("USD", total, available)
                with self.assertRaisesRegex(PolledAnswerIncompleteError, "more available"):
                    await self.connector._update_balances()
                self.assertFalse(self.connector._are_balances_good)
                self.assertEqual({order.client_order_id: ("USD", Decimal(101))}, self.connector._holds)
                self.assertEqual({"USD": Decimal(1000), "COIN": Decimal(3)}, self.connector.get_all_balances())
                self.assertEqual({"USD": Decimal(199), "COIN": Decimal(2)}, self.connector.available_balances)
                refused = await self.place(amount="5")  # 505 USD
                self.assertEqual(OrderState.FAILED, refused.current_state)
                self.assertEqual([], self.sent_orders(refused.client_order_id))
                self.assertIn("The available balance of USD is lower", self.failed.event_log[-1].error_message)
        # All of a token can be available. And if none is, it does not matter that the total is below zero.
        self.stand_in.set_balance("USD", 199, 199)
        self.stand_in.set_balance("COIN", -1, 0)
        await self.connector._update_balances()
        self.assertTrue(self.connector._are_balances_good)
        self.assertEqual({}, self.connector._holds)
        self.assertEqual({"USD": Decimal(199), "COIN": Decimal(0)}, self.connector.available_balances)
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_no_answer_ends_the_hold_of_an_order_of_unknown_outcome(self):
        order = await self.place_with_unknown_outcome()
        for _ in range(3):
            await self.connector._update_balances()
            self.assertEqual([order.client_order_id], list(self.connector._holds))
            self.assertEqual(Decimal(799), self.available)
        await self.update(order.client_order_id, OrderState.OPEN, "E-real")
        self.assertEqual(Decimal(799), self.available)
        await self.connector._update_balances()
        self.assertEqual({}, self.connector._holds)

    async def test_an_answer_asked_for_before_the_placing_does_not_end_the_hold(self):
        arrivals = self.hold_the_balances()
        asking = await self.ask_for_the_balances(arrivals)
        order = await self.place()
        arrivals[0].set()
        await asking
        self.assertEqual([order.client_order_id], list(self.connector._holds))
        self.assertEqual(Decimal(799), self.available)

    async def test_an_answer_asked_for_during_the_placing_does_not_end_the_hold(self):
        may_arrive, arrivals = self.hold_the_answers(), self.hold_the_balances()
        order_id = self.start_order()
        await self.until(lambda: self.answered)
        asking = await self.ask_for_the_balances(arrivals)
        may_arrive.set()
        await self.outcome_of(order_id)
        arrivals[0].set()
        await asking
        self.assertEqual([order_id], list(self.connector._holds))
        asking = await self.ask_for_the_balances(arrivals)
        arrivals[1].set()
        await asking
        self.assertEqual({}, self.connector._holds)

    async def test_an_answer_asked_for_before_the_outcome_was_known_does_not_end_the_hold(self):
        order = await self.place_with_unknown_outcome()
        arrivals = self.hold_the_balances()
        asking = await self.ask_for_the_balances(arrivals)
        await self.update(order.client_order_id, OrderState.CANCELED)
        arrivals[0].set()
        await asking
        self.assertEqual([order.client_order_id], list(self.connector._holds))

    async def test_an_older_answer_never_arrives_after_a_newer_one(self):
        """The later request waits for the answer to the one before. Then it still asks, because that one ended no hold."""
        arrivals = self.hold_the_balances()
        older = await self.ask_for_the_balances(arrivals)
        order = await self.place()
        self.stand_in.set_balance("USD", 1000, 799)
        newer = asyncio.ensure_future(self.connector._update_balances())
        arrivals[0].set()
        await older
        self.assertEqual([order.client_order_id], list(self.connector._holds))
        self.assertEqual(Decimal(799), self.available)  # the 900 from before the order, without its hold
        await self.until(lambda: len(arrivals) == 2)
        arrivals[1].set()
        await newer
        self.assertEqual({}, self.connector._holds)
        self.assertEqual(Decimal(799), self.available)
        self.assertEqual(1, self.most_at_once)

    async def test_an_older_answer_does_not_take_back_that_the_exchange_refuses_the_key(self):
        arrivals = self.hold_the_balances()
        worked, refused = await self.ask_at_the_same_time(arrivals, None, PlainDialect.BAD_SIGNATURE)
        self.assertIsNone(worked)
        self.assertIsInstance(refused, PolledAuthError)
        self.assertFalse(self.connector.status_dict["account_balance"])
        self.assertFalse(self.connector._are_balances_good)
        self.assertEqual(OrderState.FAILED, (await self.place()).current_state)
        self.assertEqual([], self.sent_orders())
        await self.ask_at_the_same_time(arrivals, None)
        self.assertTrue(self.connector.status_dict["account_balance"])
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_an_older_refusal_does_not_count_after_a_later_answer(self):
        refused, worked = await self.ask_at_the_same_time(self.hold_the_balances(), PlainDialect.BAD_SIGNATURE, None)
        self.assertIsInstance(refused, PolledAuthError)
        self.assertIsNone(worked)
        self.assertTrue(self.connector.status_dict["account_balance"])
        self.assertTrue(self.connector._are_balances_good)
        self.assertEqual(OrderState.OPEN, (await self.place()).current_state)

    async def test_an_error_of_the_server_says_nothing_about_the_key_whether_it_comes_before_or_after(self):
        arrivals, server_error = self.hold_the_balances(), (500, "INTERNAL")
        for faults in ((PlainDialect.BAD_SIGNATURE, server_error), (server_error, PlainDialect.BAD_SIGNATURE)):
            with self.subTest(faults=faults):
                await self.ask_at_the_same_time(arrivals, None)
                self.assertTrue(self.connector.status_dict["account_balance"])
                await self.ask_at_the_same_time(arrivals, *faults)
                self.assertFalse(self.connector.status_dict["account_balance"])
                self.assertEqual(OrderState.FAILED, (await self.place()).current_state)
                self.assertIn("refuses the key", self.failed.event_log[-1].error_message)
        self.assertEqual([], self.sent_orders())

    async def test_a_key_that_is_good_again_comes_with_the_balances_of_the_same_answer(self):
        """900 USD were available before the refusal. The next answer that can be used says 100, and then a request fails."""
        arrivals = self.hold_the_balances()
        await self.ask_at_the_same_time(arrivals, PlainDialect.BAD_SIGNATURE)
        self.stand_in.set_balance("USD", 1000, 100)
        await self.ask_at_the_same_time(arrivals, None, (500, "INTERNAL"))
        self.assertTrue(self.connector.status_dict["account_balance"])
        self.assertFalse(self.connector._are_balances_good)
        self.assertEqual(Decimal(100), self.available)
        self.assertEqual(OrderState.FAILED, (await self.place(amount="5")).current_state)
        self.assertIn("The available balance of USD is lower", self.failed.event_log[-1].error_message)
        self.assertEqual([], self.sent_orders())
        self.assertEqual(OrderState.OPEN, (await self.place(amount="0.9")).current_state)


class TestWhenTheBalancesAreAskedFor(HoldsTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.patch(PlainPolledExchange, "BALANCE_POLL_INTERVAL", CONSTANTS.BALANCE_POLL_INTERVAL)

    async def test_at_most_once_per_interval(self):
        self.assertEqual(30.0, PolledExchangeBase.BALANCE_POLL_INTERVAL)
        started = self.connector._balances_asked_at
        clock = self.patch(polled_exchange_base, "time", SimpleNamespace(monotonic=None))
        for seconds, requests in ((0, 0), (10, 0), (29.9, 0), (30.1, 1), (40, 1), (60, 1), (60.2, 2)):
            with self.subTest(seconds=seconds):
                clock.monotonic = lambda: started + seconds
                await self.connector._update_balances()
                self.assertEqual(1 + requests, self.balance_requests())  # the first one is from the setup

    async def test_at_once_when_a_hold_waits_for_its_end(self):
        await self.place()
        await self.connector._update_balances()
        self.assertEqual(2, self.balance_requests())
        self.assertEqual({}, self.connector._holds)
        await self.connector._update_balances()
        self.assertEqual(2, self.balance_requests())

    async def start_with_one_pass(self):
        """The loops run from now on. No other pass comes, because nothing moves the clock of the bot."""
        await self.connector.start_network()
        await self.one_status_pass()
        return self.balance_requests()

    async def test_two_orders_placed_together_lead_to_one_request_without_another_pass(self):
        asked, may_arrive = await self.start_with_one_pass(), self.hold_the_answers()
        for _ in range(2):
            self.start_order()
        await self.until(lambda: len(self.answered) == 2)
        self.assertEqual((2, asked), (len(self.connector._holds), self.balance_requests()))
        may_arrive.set()
        await self.until(lambda: not self.connector._holds, seconds=5)
        self.assertEqual(asked + 1, self.balance_requests())

    async def test_a_real_id_and_an_end_lead_to_a_request_without_another_pass(self):
        asked = await self.start_with_one_pass()
        for new_state, exchange_order_id in ((OrderState.OPEN, "E-real"), (OrderState.CANCELED, None)):
            with self.subTest(new_state):
                order = await self.place_with_unknown_outcome()
                self.assertEqual(asked, self.balance_requests())
                await self.update(order.client_order_id, new_state, exchange_order_id)
                await self.until(lambda: not self.connector._holds, seconds=5)
                asked += 1
                self.assertEqual(asked, self.balance_requests())

    async def test_an_order_without_an_answer_does_not_hold_up_the_request_for_another_one(self):
        """The answer to the sell order is still missing when the one to the buy order has long arrived."""
        asked, send_order, may_arrive = await self.start_with_one_pass(), self.connector._send_order, asyncio.Event()

        async def send(order):
            exchange_order_id = await send_order(order)
            if order.trade_type is TradeType.SELL:
                await may_arrive.wait()
            return exchange_order_id

        self.patch(self.connector, "_send_order", send)
        waiting = self.start_order(TradeType.SELL)
        await self.until(lambda: self.sent_orders(waiting))
        answered = await self.place(TradeType.BUY)
        await self.until(lambda: answered.client_order_id not in self.connector._holds, seconds=5)
        self.assertEqual({waiting}, self.connector._placing_in_progress)
        self.assertEqual({waiting: ("COIN", Decimal(1))}, self.connector._holds)
        self.assertEqual(asked + 1, self.balance_requests())
        may_arrive.set()
        await self.until(lambda: not self.connector._holds, seconds=5)
        self.assertEqual(asked + 2, self.balance_requests())

    async def test_holds_that_can_end_while_a_request_is_under_way_lead_to_one_more(self):
        asked, arrivals = await self.start_with_one_pass(), self.hold_the_balances()
        await self.place()
        await self.until(lambda: len(arrivals) == 1)
        later = [(await self.place()).client_order_id for _ in range(3)]
        arrivals[0].set()
        await self.until(lambda: len(arrivals) == 2, seconds=5)
        self.assertEqual(later, list(self.connector._holds))
        arrivals[1].set()
        await self.until(lambda: not self.connector._holds, seconds=5)
        self.assertEqual(asked + 2, self.balance_requests())

    async def test_so_does_one_that_can_end_while_a_pass_waits_for_that_request(self):
        asked, arrivals = await self.start_with_one_pass(), self.hold_the_balances()
        await self.place()
        await self.until(lambda: len(arrivals) == 1)
        passing = asyncio.ensure_future(self.one_status_pass())
        await self.until(lambda: self.connector._has_read_failed)  # the pass has begun: no order can be looked up here
        second = await self.place()
        arrivals[0].set()
        await self.until(lambda: len(arrivals) == 2, seconds=5)
        self.assertEqual([second.client_order_id], list(self.connector._holds))
        arrivals[1].set()
        await self.until(lambda: not self.connector._holds, seconds=5)
        await passing
        await self.until(self.connector._balance_task.done, seconds=5)
        self.assertEqual((asked + 2, 1), (self.balance_requests(), self.most_at_once))

    async def test_so_does_one_that_can_end_while_the_pass_after_a_failed_request_asks(self):
        asked = await self.start_with_one_pass()
        self.stand_in.refuse_next(BALANCES_PATH, 500, "INTERNAL")
        await self.place()
        await self.until(lambda: not self.connector._are_balances_good, seconds=5)
        arrivals = self.hold_the_balances()
        passing = asyncio.ensure_future(self.one_status_pass())
        await self.until(lambda: len(arrivals) == 1)
        second = await self.place()
        arrivals[0].set()
        await passing
        await self.until(lambda: len(arrivals) == 2, seconds=5)
        self.assertEqual([second.client_order_id], list(self.connector._holds))
        arrivals[1].set()
        await self.until(lambda: not self.connector._holds, seconds=5)
        self.assertEqual(asked + 3, self.balance_requests())

    async def test_after_a_failed_request_only_the_next_pass_asks_again(self):
        asked = await self.start_with_one_pass()
        self.stand_in.refuse_next(BALANCES_PATH, 500, "INTERNAL")
        order = await self.place()
        await self.until(lambda: not self.connector._are_balances_good, seconds=5)
        for _ in range(3):
            await self.update(order.client_order_id, OrderState.OPEN)
        await asyncio.sleep(0.2)
        self.assertEqual(asked + 1, self.balance_requests())
        self.assertEqual([order.client_order_id], list(self.connector._holds))
        await self.one_status_pass()
        self.assertEqual({}, self.connector._holds)
        self.assertEqual(asked + 2, self.balance_requests())

    async def test_an_order_of_unknown_outcome_does_not_make_it_ask_more_often(self):
        await self.place_with_unknown_outcome()
        await self.connector._update_balances()
        self.assertEqual(1, self.balance_requests())

    async def test_after_a_failed_request_the_balances_are_not_good_until_the_next_one(self):
        self.connector._balances_asked_at = -math.inf
        self.stand_in.refuse_next(BALANCES_PATH, 500, "INTERNAL")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_balances()
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._update_balances()
        self.assertEqual(2, self.balance_requests())
        self.connector._balances_asked_at = -math.inf
        await self.connector._update_balances()
        await self.connector._update_balances()
        self.assertEqual(3, self.balance_requests())

    async def test_another_request_does_not_make_up_for_the_failed_one_of_a_pass(self):
        order, may_end = await self.place(), asyncio.Event()

        async def ask_for_fills(order):
            await may_end.wait()
            return []

        self.patch(self.connector, "_all_trade_updates_for_order", ask_for_fills)
        self.patch(self.connector, "_request_order_status", AsyncMock(return_value=OrderUpdate(
            client_order_id=order.client_order_id, exchange_order_id=order.exchange_order_id, trading_pair=self.PAIR,
            update_timestamp=self.now, new_state=OrderState.OPEN)))
        self.stand_in.refuse_next(BALANCES_PATH, 500, "INTERNAL")
        passing = asyncio.ensure_future(self.connector._status_polling_loop_fetch_updates())
        await self.until(lambda: not self.connector._are_balances_good)
        await self.connector._update_balances()  # as for a hold that can end, while the pass still asks for the orders
        self.assertTrue(self.connector._are_balances_good)
        may_end.set()
        await passing
        self.assertTrue(self.connector.is_balance_settling)
        await self.connector._status_polling_loop_fetch_updates()
        self.assertFalse(self.connector.is_balance_settling)

    async def test_the_balance_is_settling_until_a_complete_pass_and_while_one_fails(self):
        async def is_settling_after_a_pass():
            self.connector._balances_asked_at = -math.inf
            await self.connector._status_polling_loop_fetch_updates()
            return self.connector.is_balance_settling

        self.assertTrue(self.connector.is_balance_settling)
        self.assertFalse(await is_settling_after_a_pass())
        self.stand_in.refuse_next(BALANCES_PATH, 500, "INTERNAL")
        self.assertTrue(await is_settling_after_a_pass())
        await self.connector._status_polling_loop_fetch_updates()  # the balances are not due yet, and still not good
        self.assertTrue(self.connector.is_balance_settling)
        self.assertFalse(await is_settling_after_a_pass())
        order = await self.place()
        ask_for_fills = self.patch(self.connector, "_all_trade_updates_for_order", AsyncMock(return_value=[]))
        ask = self.patch(self.connector, "_request_order_status", AsyncMock(side_effect=ConnectionError("made up")))
        self.assertTrue(await is_settling_after_a_pass())
        ask.side_effect = None
        ask.return_value = OrderUpdate(
            client_order_id=order.client_order_id, exchange_order_id=order.exchange_order_id, trading_pair=self.PAIR,
            update_timestamp=self.now, new_state=OrderState.OPEN)
        self.assertFalse(await is_settling_after_a_pass())
        ask_for_fills.side_effect = ConnectionError("made up")  # everything else can be read
        self.assertTrue(await is_settling_after_a_pass())
        ask_for_fills.side_effect = None
        self.assertFalse(await is_settling_after_a_pass())
        # A new start has to see one complete pass again, and it asks for the balances although they are not due.
        requests = self.balance_requests()
        await self.connector.start_network()
        self.assertTrue(self.connector.is_balance_settling)
        await self.one_status_pass()
        self.assertFalse(self.connector.is_balance_settling)
        self.assertEqual(requests + 1, self.balance_requests())


class TestHoldsAfterARestart(HoldsTestCase):
    async def test_an_order_of_unknown_outcome_has_its_hold_again(self):
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        await self.restart()
        for _ in range(2):
            self.assertEqual(UNKNOWN, self.connector.in_flight_orders[order_id].exchange_order_id)
            self.assertEqual({order_id: ("USD", Decimal(101))}, self.connector._holds)
            self.assertEqual(Decimal(799), self.available)
            await self.connector._update_balances()

    async def test_an_order_whose_placing_was_under_way_has_its_hold_again(self):
        may_arrive, stopped = self.hold_the_answers(), self.connector
        order_id = self.start_order()
        await self.until(lambda: self.answered)
        await self.restart()
        order = self.connector.in_flight_orders[order_id]
        self.assertEqual((OrderState.PENDING_CREATE, None), (order.current_state, order.exchange_order_id))
        self.assertEqual({order_id: ("USD", Decimal(101))}, self.connector._holds)
        self.assertEqual(Decimal(799), self.available)
        may_arrive.set()
        await self.until(lambda: not stopped.in_flight_orders[order_id].is_pending_create)

    async def test_an_order_that_the_exchange_has_named_keeps_its_hold_until_the_first_balance(self):
        order = await self.place()
        self.restore()
        self.assertEqual(
            order.exchange_order_id, self.connector.in_flight_orders[order.client_order_id].exchange_order_id)
        hold = {order.client_order_id: ("USD", Decimal(101))}
        self.assertEqual(hold, self.connector._holds)
        self.stand_in.refuse_next(BALANCES_PATH, 500, "INTERNAL")
        with self.assertRaises(PolledRefusalError):
            await self.connector._update_balances()
        self.assertEqual(hold, self.connector._holds)
        await self.connector._update_balances()
        self.assertEqual({}, self.connector._holds)
        self.assertEqual(Decimal(900), self.available)

    async def test_an_id_that_became_known_later_and_the_end_of_the_hold_are_saved(self):
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        await self.update(order_id, OrderState.OPEN, "E-real")
        self.restore()
        self.assertEqual("E-real", self.connector.in_flight_orders[order_id].exchange_order_id)
        self.assertEqual([order_id], list(self.connector._holds))
        await self.connector._update_balances()
        self.assertEqual({}, self.connector._holds)
        self.restore()
        self.assertEqual("E-real", self.connector.in_flight_orders[order_id].exchange_order_id)
        self.assertEqual({}, self.connector._holds)

    async def test_a_hold_that_cannot_be_used_is_worked_out_again(self):
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        saved = self.saved_orders()[order_id]
        for value in (None, 7, ["USD"], ["USD", None], ["USD", "no number"], ["USD", "-101"], ["USD", "0"],
                      ["USD", "NaN"], ["USD", "sNaN"], ["USD", "Infinity"], ["COIN", "101"], [None, "101"]):
            for exchange_order_id in (UNKNOWN, "E-real"):
                with self.subTest(value=value, exchange_order_id=exchange_order_id):
                    connector = self.new_connector([self.PAIR])
                    connector.restore_tracking_states({order_id: {
                        **saved, "exchange_order_id": exchange_order_id, "polled_hold": value}})
                    self.assertEqual({order_id: ("USD", Decimal(101))}, connector._holds)
                    await connector._update_balances()
                    self.assertEqual(
                        Decimal(799 if exchange_order_id == UNKNOWN else 900), connector.get_available_balance("USD"))
        del saved["polled_hold"]
        connector = self.new_connector([self.PAIR])
        connector.restore_tracking_states({order_id: saved})
        self.assertEqual({order_id: ("USD", Decimal(101))}, connector._holds)

    async def test_an_order_whose_cost_nobody_knows_holds_everything_until_its_outcome_is_known(self):
        """
        Neither its hold nor its price or amount can be used. That does not say that it was never sent: an order that was
        refused here is not saved. The owner has set no limit, 203 USD are there, and the order can have taken them all.
        """
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        saved = self.saved_orders()[order_id]
        del saved["polled_hold"]
        self.stand_in.set_balance("USD", 1000, 203)
        everything = {order_id: ("USD", Decimal("Infinity"))}
        for known in (
                {"exchange_order_id": UNKNOWN}, {"exchange_order_id": UNKNOWN, "polled_hold": ["USD", "NaN"]},
                {"exchange_order_id": None, "last_state": str(OrderState.PENDING_CREATE.value)},
                {"exchange_order_id": None, "last_state": str(OrderState.FAILED.value)}):
            for useless in ({"price": "NaN"}, {"price": "-100"}, {"price": "0"}, {"amount": "0"}):
                with self.subTest(**known, **useless):
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        await self.restart_with(saved, **known, **useless)
                    self.assertIn(f"Nobody can say what order {order_id} can cost", "\n".join(logs.output))
                    self.assertEqual(everything, self.connector._holds)
                    self.assertEqual({"USD": Decimal(0), "COIN": Decimal(2)}, self.connector.available_balances)
                    self.assertEqual(Decimal(0), self.available)
                    refused = await self.place(amount="0.1")
                    self.assertEqual(OrderState.FAILED, refused.current_state)
                    self.assertEqual([], self.sent_orders(refused.client_order_id))
                    self.assertIn("The available balance of USD is lower", self.failed.event_log[-1].error_message)
                    self.assertEqual(OrderState.OPEN, (await self.place(TradeType.SELL, "0.1")).current_state)
                    await self.restart()  # it was saved together with the sell order
                    self.assertEqual(everything, self.connector._holds)
                    self.assertEqual(Decimal(0), self.available)
                    await self.update(order_id, OrderState.CANCELED)
                    self.assertEqual(Decimal(0), self.available)
                    await self.connector._update_balances()
                    self.assertEqual({}, self.connector._holds)
                    self.assertEqual(Decimal(203), self.available)
        self.assertEqual(OrderState.OPEN, (await self.place(amount="2")).current_state)

    async def test_a_number_that_cannot_be_used_keeps_no_other_order_from_coming_back(self):
        """
        An order compares its amount as soon as it is made, and for most of these values that is an error. Here the wrong
        order comes first. It is kept with its hold, or holds everything without one. The other one is as it was.
        """
        wrong_id, good_id = [(await self.place_with_unknown_outcome()).client_order_id for _ in range(2)]
        saved = self.saved_orders()
        for name in ("amount", "price"):
            for value in ("NaN", "sNaN", "Infinity", "-1", "1E+30", "no number", None):
                for held, left, too_much in ((Decimal(101), 698, "7"), (Decimal("Infinity"), 0, "0.1")):
                    with self.subTest(name=name, value=value, held=held):
                        wrong = {**saved[wrong_id], name: value}
                        if not held.is_finite():
                            del wrong["polled_hold"]
                        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                            await self.restart_with_all({wrong_id: wrong, good_id: saved[good_id]})
                        self.assertIn(f"Order {wrong_id} was not saved as it should be", "\n".join(logs.output))
                        self.assertNotIn(f"Order {good_id} was not saved", "\n".join(logs.output))
                        self.assertEqual([wrong_id, good_id], list(self.connector.in_flight_orders))
                        good = self.connector.in_flight_orders[good_id]
                        self.assertEqual((Decimal(1), Decimal(100)), (good.amount, good.price))
                        self.assertEqual(
                            {wrong_id: ("USD", held), good_id: ("USD", Decimal(101))}, self.connector._holds)
                        self.assertEqual(Decimal(left), self.available)
                        refused = await self.place(amount=too_much)
                        self.assertEqual(OrderState.FAILED, refused.current_state)
                        self.assertEqual([], self.sent_orders(refused.client_order_id))
                        # Everybody hears of its end, and then it holds nothing any more.
                        await self.update(wrong_id, OrderState.FAILED)
                        self.assertEqual(wrong_id, self.failed.event_log[-1].order_id)
                        await self.connector._update_balances()
                        self.assertEqual({good_id: ("USD", Decimal(101))}, self.connector._holds)
                        self.assertEqual(Decimal(799), self.available)

    async def test_what_is_filled_is_the_sum_of_the_saved_fills_if_it_cannot_be_used(self):
        """Of the 300 USD that the owner allows, the part of the order that is still open can take its share of the 101."""
        self.limits = {"plain_polled": {"USD": Decimal(300)}}
        order = await self.place_with_unknown_outcome()
        order_id = order.client_order_id
        self.fill(order, "0.25")
        self.fill(order, "0.5")
        self.assertTrue(self.connector._commit_tracking_states())
        saved = self.saved_orders()[order_id]
        self.assertEqual({f"{order_id}-0.25", f"{order_id}-0.5"}, set(saved["order_fills"]))
        for name in ("executed_amount_base", "executed_amount_quote"):
            for value in ("NaN", "sNaN", "Infinity", "-1", "1E+30", "no number", None):
                with self.subTest(name=name, value=value):
                    await self.restart_with(saved, **{name: value})
                    order = self.connector.in_flight_orders[order_id]
                    self.assertEqual(
                        (Decimal("0.75"), Decimal(75)), (order.executed_amount_base, order.executed_amount_quote))
                    self.assertEqual({order_id: ("USD", Decimal(101))}, self.connector._holds)
                    self.assertEqual(Decimal("274.75"), self.available)
        # Without the saved fills there is no sum either, and zero would say that nothing is filled.
        del saved["order_fills"]
        await self.restart_with(saved, executed_amount_base="NaN")
        self.assertTrue(self.connector.in_flight_orders[order_id].executed_amount_base.is_nan())
        self.assertEqual(Decimal(199), self.available)

    async def test_a_part_of_what_is_filled_never_counts_as_all_of_it(self):
        """
        The saved total and the amount of the second fill cannot be used. The first fill alone would pass for the total, and
        nothing could put that right: the order has the second one already, so it does not count again. So nobody knows the
        total, also not after a new fill and another restart, and all of the order counts as open.
        """
        order = await self.place_with_unknown_outcome()
        order_id = order.client_order_id
        self.fill(order, "0.25")
        self.fill(order, "0.5")
        saved = self.saved_orders()[order_id]
        fills, damaged_id = saved["order_fills"], f"{order_id}-0.5"
        for number, (asset, value) in enumerate(product(("base", "quote"), ("NaN", "no number", None)), start=1):
            with self.subTest(asset=asset, value=value):
                new, other = f"0.0{number}", "quote" if asset == "base" else "base"
                known, more = (Decimal(75), Decimal(new) * 100) if other == "quote" else (Decimal("0.75"), Decimal(new))
                self.limits = {"plain_polled": {"USD": Decimal(300)}}
                await self.restart_with(saved, **{
                    f"executed_amount_{asset}": value,
                    "order_fills": {**fills, damaged_id: {**fills[damaged_id], f"fill_{asset}_amount": value}}})
                order, filled = self.connector.in_flight_orders[order_id], EventLogger()
                self.connector.add_listener(MarketEvent.OrderFilled, filled)
                self.assertTrue(getattr(order, f"executed_amount_{asset}").is_nan())
                self.assertEqual(known, getattr(order, f"executed_amount_{other}"))
                self.assertEqual(Decimal("199" if asset == "base" else "274.75"), self.available)
                self.fill(order, "0.5")  # once more, and now with all its numbers
                self.assertEqual([], filled.event_log)
                self.assertTrue(getattr(order, f"executed_amount_{asset}").is_nan())
                for _ in range(2):
                    self.fill(order, new)
                self.assertEqual([Decimal(new)], [event.amount for event in filled.event_log])
                self.assertEqual("NaN", self.saved_orders()[order_id][f"executed_amount_{asset}"])
                await self.restart()
                order = self.connector.in_flight_orders[order_id]
                self.assertTrue(getattr(order, f"executed_amount_{asset}").is_nan())
                self.assertEqual(known + more, getattr(order, f"executed_amount_{other}"))
                self.assertEqual({*fills, f"{order_id}-{new}"}, set(order.order_fills))

    async def test_an_order_of_unknown_quantity_is_not_complete_before_the_exchange_says_so(self):
        """
        With zero for its amount it would be complete from the start: no stop would cancel it, and nobody would wait for its
        last fill.
        """
        order = await self.place_with_unknown_outcome()
        order_id = order.client_order_id
        self.fill(order, "0.25")
        saved = self.saved_orders()[order_id]
        [(trade_id, fill)] = saved["order_fills"].items()
        self.patch(ClientOrderTracker, "TRADE_FILLS_WAIT_TIMEOUT", 0.5)
        for number, changes in enumerate((
                {"amount": "NaN"}, {"amount": None}, {"amount": "0"}, {"amount": "0.000000001"},
                {"executed_amount_base": "NaN", "order_fills": {trade_id: {**fill, "fill_base_amount": None}}}), start=1):
            with self.subTest(**changes):
                await self.restart_with(saved, **changes)
                order, filled, completed = self.connector.in_flight_orders[order_id], EventLogger(), EventLogger()
                self.connector.add_listener(MarketEvent.OrderFilled, filled)
                self.connector.add_listener(MarketEvent.BuyOrderCompleted, completed)

                def assert_open():
                    self.assertEqual(OrderState.OPEN, order.current_state)
                    self.assertEqual(
                        (False, False, False), (order.is_done, order.is_filled, order.completely_filled_event.is_set()))

                assert_open()
                place_cancel = self.patch(self.connector, "_place_cancel", AsyncMock(return_value=False))
                self.assertEqual([CancellationResult(order_id, False)], await self.connector.cancel_all(5))
                place_cancel.assert_awaited_once()
                ending = asyncio.ensure_future(self.update(order_id, OrderState.FILLED))
                await asyncio.sleep(0.05)
                assert_open()  # it waits for the last fill, and here that comes
                self.fill(order, f"0.0{number}")
                self.assertEqual([Decimal(f"0.0{number}")], [event.amount for event in filled.event_log])
                assert_open()
                await ending
                self.assertEqual((OrderState.FILLED, True, True), (order.current_state, order.is_done, order.is_filled))
                self.assertEqual([BuyOrderCompletedEvent], [type(event) for event in completed.event_log])
                self.assertNotIn(order_id, self.connector.in_flight_orders)
                await self.restart()
                self.assertEqual({}, self.connector._order_tracker.all_updatable_orders)

    async def test_an_order_without_its_amount_is_saved_but_not_reported_as_created(self):
        """The recorder could not write it. It would try that again at each stop, and none would be complete."""
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        saved = {**self.saved_orders()[order_id], "client_order_id": "an-id"}  # the recorder has not written this one yet
        await self.restart_with(
            saved, amount="NaN", exchange_order_id=None, last_state=str(OrderState.PENDING_CREATE.value))
        await self.update("an-id", OrderState.OPEN, "E-real")
        order = self.connector.in_flight_orders["an-id"]
        self.assertEqual((OrderState.OPEN, "E-real"), (order.current_state, order.exchange_order_id))
        self.assertEqual([], self.created.event_log)
        self.recorder.write_missed_records()  # an error if there is one
        self.assertEqual("E-real", self.saved_orders()["an-id"]["exchange_order_id"])
        await self.update("an-id", OrderState.CANCELED)
        self.recorder.write_missed_records()
        self.assertEqual({}, self.saved_orders())

    async def test_a_number_of_a_fill_that_cannot_be_used_keeps_no_other_order_from_coming_back(self):
        """Here too the wrong order comes first. How much of it is filled is known all the same, by its saved total."""
        wrong, good = [await self.place_with_unknown_outcome() for _ in range(2)]
        wrong_id, good_id = wrong.client_order_id, good.client_order_id
        self.fill(wrong, "0.25")
        saved = self.saved_orders()
        [(trade_id, fill)] = saved[wrong_id]["order_fills"].items()

        def damaged(name, value):
            if name == "fee percent":
                return {**fill, "fee": {**fill["fee"], "percent": value}}
            if name == "flat fee":
                return {**fill, "fee": {**fill["fee"], "flat_fees": [{"token": "USD", "amount": value}]}}
            return {**fill, name: value}

        for name in ("fill_price", "fill_base_amount", "fill_quote_amount", "fee percent", "flat fee"):
            for value in ("NaN", "sNaN", "Infinity", "1E+30", "no number", None, *(("-1",) if "fill" in name else ())):
                with self.subTest(name=name, value=value):
                    with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                        await self.restart_with_all({
                            wrong_id: {**saved[wrong_id], "order_fills": {trade_id: damaged(name, value)}},
                            good_id: saved[good_id]})
                    self.assertIn(
                        f"Order {wrong_id} was not saved as it should be. These numbers of it cannot be used: {name}.",
                        "\n".join(logs.output))
                    for is_again in (False, True):
                        if is_again:  # from what is saved now
                            self.assertTrue(self.connector._commit_tracking_states())
                            await self.restart()
                        self.assertEqual({wrong_id, good_id}, set(self.connector.in_flight_orders))
                        self.assertEqual(
                            {wrong_id: ("USD", Decimal(101)), good_id: ("USD", Decimal(101))}, self.connector._holds)
                        self.assertEqual(Decimal(698), self.available)
                        self.assertEqual(
                            Decimal("0.25"), self.connector.in_flight_orders[wrong_id].executed_amount_base)
                    self.assertEqual({trade_id: damaged(name, "NaN")}, self.saved_orders()[wrong_id]["order_fills"])

    async def test_a_fee_below_zero_is_a_number_like_any_other(self):
        order = await self.place_with_unknown_outcome()
        self.fill(order, "0.25")
        saved = self.saved_orders()[order.client_order_id]
        [(trade_id, fill)] = saved["order_fills"].items()
        fee = {**fill["fee"], "percent": "-0.001", "flat_fees": [{"token": "USD", "amount": "-1"}]}
        await self.restart_with(saved, order_fills={trade_id: {**fill, "fee": fee}})
        self.assertTrue(self.connector._commit_tracking_states())
        self.assertEqual(fee, self.saved_orders()[order.client_order_id]["order_fills"][trade_id]["fee"])

    async def test_a_saved_order_that_cannot_be_read_at_all_is_an_error_and_stays_saved(self):
        """
        The bot does not start then. If it did, its next save would lose an order that can be on the exchange. No other
        order is back either: the stop after such a start would cancel it, and that would be saved too.
        """
        good_id, wrong_id = [(await self.place_with_unknown_outcome()).client_order_id for _ in range(2)]
        saved = self.saved_orders()
        for error, changes in (
                (AttributeError, {"trade_type": "SIDEWAYS"}), (ValueError, {"last_state": "no number"}),
                (IndexError, {"trading_pair": "COIN"}), (AttributeError, {"order_fills": None})):
            with self.subTest(**changes):
                with self.assertRaises(error):
                    await self.restart_with_all({good_id: saved[good_id], wrong_id: {**saved[wrong_id], **changes}})
                self.assertEqual({}, self.connector._order_tracker.all_updatable_orders)
                self.assertEqual({}, self.connector._holds)
                self.assertEqual([], await self.connector.cancel_all(5))
                self.assertEqual(saved, self.saved_orders())

    async def test_a_sell_order_needs_no_usable_price_for_its_hold(self):
        """It has none only if its hold has ended: then the exchange has named the order."""
        self.stand_in.refuse_next(PLACE_PATH, 503, "BUSY", is_carried_out=True)
        order_id = (await self.place(TradeType.SELL)).client_order_id
        saved = self.saved_orders()[order_id]
        del saved["polled_hold"]
        useless = {"polled_hold": ["COIN", "NaN"]}
        for changes, has_hold in (
                ({"exchange_order_id": UNKNOWN}, True), ({"exchange_order_id": UNKNOWN, **useless}, True),
                ({"exchange_order_id": None, **useless}, True), ({"exchange_order_id": None}, True),
                ({"exchange_order_id": "E-real"}, False)):
            for price in ("NaN", "-100", "0"):
                with self.subTest(price=price, **changes):
                    connector = self.new_connector([self.PAIR])
                    connector.restore_tracking_states({order_id: {**saved, "price": price, **changes}})
                    self.assertEqual({order_id: ("COIN", Decimal(1))} if has_hold else {}, connector._holds)


class TestTheAmountStep(HoldsTestCase):
    async def test_a_step_that_is_too_fine_becomes_the_finest_one_only_if_it_divides_it(self):
        finest = CONSTANTS.MIN_AMOUNT_STEP
        for step, expected in (
                ("1", Decimal(1)), ("0.0001", Decimal("0.0001")), ("0.00000001", finest), ("0.00000003", Decimal("0.00000003")),
                ("0.000000001", finest), ("0.000000005", finest), ("1E-18", finest), ("0.000000003", None),
                ("1E-40", finest), ("8E-40", finest), ("3E-40", None), ("0", None), ("-1", None), ("NaN", None), ("Infinity", None)):
            with self.subTest(step):
                self.assertEqual(expected, PolledExchangeBase._amount_step(Decimal(step)))

    async def test_an_amount_is_rounded_down_to_the_step_in_use(self):
        self.stand_in.dialect.amount_step = "0.000000001"
        await self.connector._update_trading_rules()
        order = await self.place(TradeType.SELL, "1.000000019")
        self.assertEqual(["1.00000001"], [body["amount"] for body in self.sent_orders()])
        self.assertEqual(("COIN", Decimal("1.00000001")), self.connector._holds[order.client_order_id])

    async def test_a_pair_whose_step_cannot_be_used_has_no_rule_and_gets_no_order(self):
        self.stand_in.dialect.amount_step = "0.000000003"
        await self.connector._update_trading_rules()
        self.assertEqual({}, self.connector.trading_rules)
        self.assertEqual(OrderState.FAILED, (await self.place()).current_state)
        self.assertIn("There is no trading rule", self.failed.event_log[-1].error_message)
        self.assertEqual([], self.sent_orders())
