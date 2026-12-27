"""What an order holds until a balance of the exchange has it, when the balances are asked for, and the amount steps."""

import asyncio
import math
from decimal import Decimal
from test.hummingbot.connector.utilities.polled_exchange.plain_polled_exchange import (
    PlacingTestCase,
    PlainPolledExchange,
)
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import PlainDialect
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hummingbot.connector.utilities.polled_exchange import polled_constants as CONSTANTS, polled_exchange_base
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledRefusalError
from hummingbot.connector.utilities.polled_exchange.polled_exchange_base import PolledExchangeBase
from hummingbot.core.data_type.common import TradeType
from hummingbot.core.data_type.in_flight_order import OrderState, OrderUpdate
from hummingbot.core.data_type.trade_fee import AddedToCostTradeFee

UNKNOWN = CONSTANTS.UNKNOWN_EXCHANGE_ORDER_ID
BALANCES_PATH = PlainDialect.BALANCES_PATH
PLACE_PATH = PlainDialect.PLACE_PATH


class HoldsTestCase(PlacingTestCase):
    """The exchange has 900 USD and 2 COIN available. A buy order for 1 COIN at 100 USD holds 101 USD."""

    @property
    def available(self):
        return self.connector.get_available_balance("USD")

    def balance_requests(self):
        return len(self.stand_in.requests_for(BALANCES_PATH))

    async def place_with_unknown_outcome(self):
        self.stand_in.refuse_next(PLACE_PATH, 503, "BUSY", is_carried_out=True)
        order = await self.place()
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        return order

    def hold_the_balances(self):
        """The exchange answers each request for the balances at once, but the answer arrives only after its own event."""
        request_balances, arrivals = self.connector._request_balances, []

        async def request():
            answer, may_arrive = await request_balances(), asyncio.Event()
            arrivals.append(may_arrive)
            await may_arrive.wait()
            return answer

        self.patch(self.connector, "_request_balances", request)
        return arrivals

    async def ask_for_the_balances(self, arrivals):
        """The exchange has answered when this returns. The answer is still under way."""
        asked = len(arrivals)
        asking = asyncio.ensure_future(self.connector._update_balances())
        await self.until(lambda: len(arrivals) > asked)
        return asking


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
        send_order, seen = self.connector._send_order, []

        async def send(order):
            seen.append(self.available)
            return await send_order(order)

        self.patch(self.connector, "_send_order", send)
        first, second = self.start_order(amount="5"), self.start_order(amount="5")
        await self.outcome_of(first)
        await self.outcome_of(second)
        self.assertEqual([Decimal(395), Decimal(0)], seen)  # each order holds 505, and 900 were there
        self.assertEqual(Decimal(0), self.available)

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

    async def test_an_older_answer_that_arrives_later_is_not_used(self):
        arrivals = self.hold_the_balances()
        older = await self.ask_for_the_balances(arrivals)
        await self.place()
        self.stand_in.set_balance("USD", 1000, 799)
        newer = await self.ask_for_the_balances(arrivals)
        arrivals[1].set()
        await newer
        self.assertEqual({}, self.connector._holds)
        arrivals[0].set()
        await older
        self.assertEqual(Decimal(799), self.available)  # and not the 900 from before the order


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
        self.patch(self.connector, "_all_trade_updates_for_order", AsyncMock(return_value=[]))
        ask = self.patch(self.connector, "_request_order_status", AsyncMock(side_effect=ConnectionError("made up")))
        self.assertTrue(await is_settling_after_a_pass())
        ask.side_effect = None
        ask.return_value = OrderUpdate(
            client_order_id=order.client_order_id, exchange_order_id=order.exchange_order_id, trading_pair=self.PAIR,
            update_timestamp=self.now, new_state=OrderState.OPEN)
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

    async def test_an_order_that_the_exchange_has_named_has_no_hold_after_a_restart(self):
        order = await self.place()
        self.assertIn("polled_hold", self.saved_orders()[order.client_order_id])
        await self.restart()
        self.assertIn(order.client_order_id, self.connector.in_flight_orders)
        self.assertEqual({}, self.connector._holds)

    async def test_a_hold_that_cannot_be_read_is_worked_out_again(self):
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        saved = self.saved_orders()[order_id]
        for value in (None, 7, ["USD"], ["USD", None], ["USD", "no number"]):
            with self.subTest(value=value):
                connector = self.new_connector([self.PAIR])
                connector.restore_tracking_states({order_id: {**saved, "polled_hold": value}})
                self.assertEqual({order_id: ("USD", Decimal(101))}, connector._holds)
        del saved["polled_hold"]
        connector = self.new_connector([self.PAIR])
        connector.restore_tracking_states({order_id: saved})
        self.assertEqual({order_id: ("USD", Decimal(101))}, connector._holds)

    async def test_a_saved_order_without_a_price_holds_nothing(self):
        """It was refused before it was sent, and its end could not be saved."""
        order_id = (await self.place_with_unknown_outcome()).client_order_id
        saved = self.saved_orders()[order_id]
        del saved["polled_hold"]
        connector = self.new_connector([self.PAIR])
        connector.restore_tracking_states({order_id: {
            **saved, "price": "NaN", "exchange_order_id": None, "last_state": str(OrderState.FAILED.value)}})
        self.assertEqual({}, connector._holds)


class TestTheAmountStep(HoldsTestCase):
    async def test_a_step_that_is_too_fine_becomes_the_finest_one_only_if_it_divides_it(self):
        finest = CONSTANTS.MIN_AMOUNT_STEP
        for step, expected in (
                ("1", Decimal(1)), ("0.0001", Decimal("0.0001")), ("0.00000001", finest), ("0.00000003", Decimal("0.00000003")),
                ("0.000000001", finest), ("0.000000005", finest), ("1E-18", finest), ("0.000000003", None),
                ("0", None), ("-1", None), ("NaN", None), ("Infinity", None)):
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
