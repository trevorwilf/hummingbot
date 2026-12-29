"""Orders that Robinhood does not show: none of them ends by that. And how many requests twenty open orders cost."""

import asyncio
import time
from collections import Counter
from decimal import Decimal
from test.hummingbot.connector.exchange.robinhood.robinhood_dialect import RobinhoodDialect
from test.hummingbot.connector.exchange.robinhood.test_robinhood_cancelling import CancellingTestCase
from test.hummingbot.connector.exchange.robinhood.test_robinhood_unknown_outcome import BUYING_POWER
from test.hummingbot.connector.utilities.polled_exchange import polled_stand_in
from test.hummingbot.connector.utilities.polled_exchange.polled_stand_in import StandInRequest
from types import SimpleNamespace
from typing import Callable, Dict, List, Tuple
from urllib.parse import parse_qs

from hummingbot.connector.exchange.robinhood import robinhood_constants as CONSTANTS
from hummingbot.connector.exchange.robinhood.robinhood_exchange import RobinhoodExchange
from hummingbot.connector.utilities.polled_exchange import (
    polled_constants as POLLED_CONSTANTS,
    polled_exchange_base,
    polled_order_book_data_source,
)
from hummingbot.connector.utilities.polled_exchange.polled_errors import PolledAnswerIncompleteError, PolledRefusalError
from hummingbot.core.api_throttler import async_request_context_base, async_throttler
from hummingbot.core.data_type.cancellation_result import CancellationResult
from hummingbot.core.data_type.in_flight_order import InFlightOrder, OrderState
from hummingbot.core.web_assistant.rest_assistant import RESTAssistant
from hummingbot.logger.logger import HummingbotLogger

HOUR = 60 * 60


class TestMissingOrders(CancellingTestCase):
    def control_clocks(self) -> SimpleNamespace:
        """The time for which the stand-in hides an order counts by the same clock."""
        clock = super().control_clocks()
        self.patch(polled_stand_in, "time", SimpleNamespace(
            time=time.time, monotonic=polled_exchange_base.time.monotonic))
        return clock

    def hold_of(self, order: InFlightOrder) -> Tuple[str, Decimal]:
        return self.connector._holds.get(order.client_order_id)

    async def test_an_order_that_is_hidden_for_an_hour_is_still_tracked_with_its_hold(self):
        clock = self.control_clocks()
        order = await self.order_of_unknown_outcome()
        self.stand_in.hide_order(order.client_order_id, seconds=HOUR)
        with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
            for passed in (0, 301, 900, 1800, HOUR - 1):
                with self.subTest(passed):
                    clock.passed = passed
                    self.assertTrue(await self.read())
                    await self.connector._update_balances()
                    self.assert_unknown(order)
                    self.assertEqual(("USD", Decimal("100.95")), self.hold_of(order))
                    self.assertEqual(BUYING_POWER - Decimal("100.95"), self.available_usd)
                    self.assertEqual({}, self.connector._order_tracker.lost_orders)
        self.assertIn(f"does not show order {order.client_order_id}", "\n".join(logs.output))
        self.assertEqual([self.CREATED], self.event_names)

        clock.passed = HOUR + 1
        self.assertTrue(await self.read())
        self.assert_found(order)
        await self.connector._update_balances()
        self.assertEqual((None, BUYING_POWER), (self.hold_of(order), self.available_usd))
        self.assertEqual(1, len(self.sent_orders()))

    async def test_an_order_that_was_known_and_is_hidden_for_an_hour_goes_on(self):
        """What fills in this hour is booked as soon as the order is shown again."""
        clock = self.control_clocks()
        order = await self.new_order()
        self.fill(order, "0.4", "100", fee="0.38")
        self.assertTrue(await self.read())
        hold = self.hold_of(order)
        self.stand_in.hide_order(order.client_order_id, seconds=HOUR)
        self.fill(order, "0.6", "100", fee="0.57")
        for passed in (10, 301, 1800, HOUR - 1):
            with self.subTest(passed):
                clock.passed = passed
                self.assertTrue(await self.read())
                self.assert_open(order, OrderState.PARTIALLY_FILLED)
                self.assertEqual((Decimal("0.4"), hold), (order.executed_amount_base, self.hold_of(order)))
        clock.passed = HOUR + 1
        await self.assert_next_pass_ends(order, OrderState.FILLED)
        self.assertEqual([self.CREATED, self.FILL, self.FILL, self.COMPLETED], self.event_names)

    async def test_an_order_whose_request_was_dropped_never_ends_by_itself_and_is_named(self):
        """Also not by a cancel: none can be sent, because Robinhood has never given it an id."""
        clock = self.control_clocks()
        self.stand_in.drop_next_request(self.PLACE, is_closed=True)
        order = await self.new_order()
        order_id = order.client_order_id
        for passed in (0, 301, HOUR, 48 * HOUR):
            with self.subTest(passed):
                clock.passed = passed
                with self.assertLogs(self.connector.logger(), level="WARNING") as logs:
                    self.assertTrue(await self.read())
                (line,) = [record.getMessage() for record in logs.records]
                self.assertIn(f"The exchange does not show order {order_id}", line)
                self.assertIsNone(await self.cancel(order))
                self.assertEqual([CancellationResult(order_id, False)], await self.connector.cancel_all(10))
                self.assert_unknown(order)
                self.assertEqual(("USD", Decimal("100.95")), self.hold_of(order))
        self.assertEqual(([], frozenset()), (self.cancelled_ids(), self.connector.accepted_cancellations))
        self.assertEqual(({}, 1), (self.stand_in.orders, len(self.sent_orders())))
        self.assertEqual([self.CREATED], self.event_names)

    async def test_no_error_of_a_read_says_that_an_order_is_not_found(self):
        """More of them in a row than after which other connectors call an order lost."""
        self.assertIs(False, RobinhoodExchange.RECOGNIZES_NOT_FOUND_ORDERS)
        known, unknown = await self.new_order(amount="0.5"), await self.order_of_unknown_outcome(amount="0.5")
        before = [order.to_json() for order in (known, unknown)]
        self.assertLess(self.connector._order_tracker.lost_order_count_limit, 5)
        for _ in range(5):
            for _ in range(3):  # the list of the changes, and each of the two orders
                self.stand_in.refuse_next(self.LIST, 404, "client_error")
            self.assertFalse(await self.read())
            self.assertEqual([], self.stand_in._faults)
        self.assertEqual(before, [order.to_json() for order in (known, unknown)])
        self.assertEqual({}, self.connector._misses)
        for error in (PolledRefusalError(404, "client_error", "Not found"), PolledAnswerIncompleteError(), TimeoutError()):
            self.assertIs(False, self.connector._is_order_not_found_during_status_update_error(error))
            self.assertIs(False, self.connector._is_order_not_found_during_cancelation_error(error))
        self.assertTrue(await self.read())
        self.assert_open(known)
        self.assert_found(unknown)

    async def test_a_missing_order_goes_on_after_a_restart(self):
        hidden = await self.order_of_unknown_outcome(amount="0.5")
        known = await self.new_order(amount="0.5")
        for order in (hidden, known):
            self.stand_in.hide_order(order.client_order_id)
        self.restore()
        await self.prepare()
        hidden, known = [self.connector.in_flight_orders[order.client_order_id] for order in (hidden, known)]
        for _ in range(5):
            self.assertTrue(await self.read())
            self.assert_unknown(hidden)
            self.assert_open(known)
        self.assertEqual(("USD", Decimal("50.475")), self.hold_of(hidden))
        for order in (hidden, known):
            self.stand_in.hide_order(order.client_order_id, seconds=0)
        self.assertTrue(await self.read())
        for order in (hidden, known):
            self.assert_found(order)
        self.assertEqual(([], 2), (self.event_names, len(self.sent_orders())))

    async def test_no_order_ends_because_the_open_orders_lack_it(self):
        """If Robinhood has named the order before, the answer lacks a row and is not used at all."""
        unknown, known = await self.order_of_unknown_outcome(amount="0.5"), await self.new_order(amount="0.5")
        self.stand_in.hide_order(unknown.client_order_id)
        found = await self.connector._request_open_orders("BTC-USD")
        self.assertEqual([known.client_order_id], [snapshot.client_order_id for snapshot in found])
        self.stand_in.hide_order(known.client_order_id)
        with self.assertRaises(PolledAnswerIncompleteError):
            await self.connector._request_open_orders("BTC-USD")
        self.assertEqual([], await self.connector._request_open_orders("ETH-USD"))  # it is not one of this pair
        self.assert_unknown(unknown)
        self.assert_open(known)
        self.assertEqual([self.CREATED] * 2, self.event_names)


class TestTwentyOpenOrders(CancellingTestCase):
    """
    The limits count by a clock that only live moves on, second by second, and it stands still while a request is under way.
    So each request arrives in the second in which it was sent, and it makes no difference how fast this computer is.

    Nobody gives up here while a request waits for its limit. So everything that is wanted is sent at some time.
    """

    ACCOUNTS, HOLDINGS = f"GET {RobinhoodDialect.ACCOUNTS_PATH}", f"GET {RobinhoodDialect.HOLDINGS_PATH}"
    QUOTES = f"GET {RobinhoodDialect.QUOTES_PATH}"
    # Nine, as in the plan of the requests. Which ones they are makes no difference.
    PAIRS = [f"{coin}-USD" for coin in ("BTC", "ETH", "DOGE", "SOL", "XRP", "ADA", "LTC", "LINK", "AVAX")]

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dialect.pairs = self.PAIRS
        for trading_pair in self.PAIRS:
            self.stand_in.set_quote(trading_pair, 100, 101)
        self.patch(HummingbotLogger, "notify")  # it would start the application to show that a limit is reached
        self.patch(async_request_context_base.AsyncRequestContextBase, "_last_max_cap_warning_ts", 0.0)
        self.patch(self.connector._throttler, "_retry_interval", 0.01)
        self.started, self.passed, self.under_way = float(int(time.time())), 0, 0
        clock = SimpleNamespace(time=self.clock, monotonic=self.clock)
        for module in (
            async_request_context_base, async_throttler, polled_exchange_base, polled_order_book_data_source,
            polled_stand_in,
        ):
            self.patch(module, "time", clock)
        self.patch(self.connector, "_time", self.clock)
        self.first_request = len(self.stand_in.requests)
        self.count_what_is_under_way()
        self.give_orders_the_time_of_this_clock()

        self.loops: Dict[str, Tuple[float, Callable]] = {
            "prices": (RobinhoodExchange.QUOTE_POLL_INTERVAL, lambda: self.connector._update_quotes(self.PAIRS)),
            "status": (RobinhoodExchange.ORDER_POLL_INTERVAL, self.connector._status_polling_loop_fetch_updates),
            "network": (self.connector.check_network_interval, self.connector.check_network)}
        self.running: Dict[str, asyncio.Task] = {}
        self.due: Dict[str, float] = {}
        self.addAsyncCleanup(self.stop_the_loops)
        self.patch(RobinhoodExchange, "BALANCE_POLL_INTERVAL", self.balance_interval)
        self.patch(RobinhoodExchange, "ORDER_POLL_INTERVAL", 200.0)
        for name in ("QUOTE_REQUEST_TIMEOUT", "PLACE_ORDER_TIMEOUT", "CANCEL_REQUEST_TIMEOUT"):
            self.patch(POLLED_CONSTANTS, name, 100.0)
        # As if its loop was running. Then the connector also asks for the balances as soon as a hold can end.
        self.connector._status_polling_task = asyncio.ensure_future(asyncio.Event().wait())

    def clock(self) -> float:
        return self.started + self.passed

    def count_what_is_under_way(self):
        """From the moment on at which the limits let the request go."""
        call = RESTAssistant.call

        async def counted_call(assistant, *args, **kwargs):
            self.under_way += 1
            try:
                return await call(assistant, *args, **kwargs)
            finally:
                self.under_way -= 1

        self.patch(RESTAssistant, "call", counted_call)

    def give_orders_the_time_of_this_clock(self):
        place_order = self.stand_in.place_order

        def place_now(*args):
            order = place_order(*args)
            order.created_at = order.updated_at = self.clock()
            return order

        self.patch(self.stand_in, "place_order", place_now)

    async def stop_the_loops(self):
        for task in self.running.values():
            task.cancel()
        await asyncio.gather(*self.running.values(), return_exceptions=True)

    async def live(self, seconds: int, *others: asyncio.Task):
        """
        What the loops of the connector do in this time. None of them begins again before it is done.

        :param others: what else is at work and can wait for a limit
        """
        for _ in range(seconds):
            self.passed += 1
            self.connector._set_current_timestamp(self.clock())
            for name, (interval, action) in self.loops.items():
                if self.passed < self.due.get(name, 0) or (name in self.running and not self.running[name].done()):
                    continue
                if name in self.running:
                    self.running[name].result()  # so an error is seen
                self.running[name], self.due[name] = asyncio.ensure_future(action()), self.passed + interval
            await asyncio.wait({*self.running.values(), *others}, timeout=0.05)
            await self.until(lambda: not self.under_way)

    def arrived(self) -> List[Tuple[StandInRequest, float]]:
        """Each request that the stand-in has counted, and in which second it came."""
        moments = zip(self.stand_in.requests[self.first_request:], self.stand_in.moments[self.first_request:])
        return [(request, moment - self.started) for request, moment in moments]

    def most_in_a_minute(self, is_counted: Callable[[StandInRequest], bool]) -> int:
        moments = [moment for request, moment in self.arrived() if is_counted(request)]
        return max(sum(first <= moment <= first + 60 for moment in moments) for first in moments)

    def start_twenty_orders(self) -> List[asyncio.Task]:
        """On all nine pairs. Each task gives an order once its placing is over."""
        return [
            asyncio.ensure_future(self.outcome_of(
                self.start_order(amount="0.1", trading_pair=self.PAIRS[number % len(self.PAIRS)]))) for number in range(20)]

    async def test_no_more_requests_in_a_minute_than_the_pools_allow(self):
        await self.prepare()
        await self.connector._update_quotes(self.PAIRS)
        orders = await asyncio.gather(*self.start_twenty_orders())
        self.assertEqual(set(self.PAIRS), {order.trading_pair for order in orders})
        await self.live(180)
        self.assertEqual({order.client_order_id for order in orders}, set(self.connector.in_flight_orders))
        # In a quiet minute: 28 reads for the prices, the orders and the balances, and 6 for the network check of the bot.
        self.assertEqual(
            {self.QUOTES: 12, self.LIST: 12, self.ACCOUNTS: 2 + 6, self.HOLDINGS: 2},
            Counter(f"{request.method} {request.path}" for request, second in self.arrived() if 120 < second <= 180))

        # One more order, which never arrives. Each pass asks for it too, and that takes all that the pool of the reads has.
        self.stand_in.drop_next_request(self.PLACE, is_closed=True)
        missing = await self.new_order(amount="0.1")
        self.assert_unknown(missing)
        await self.live(130)
        window = RobinhoodExchange._time_text(missing.creation_timestamp - CONSTANTS.ROBINHOOD_LOOKUP_WINDOW)
        lookups = sum(request.parameters.get("created_at_start") == window for request, _ in self.arrived())
        self.assertIn(lookups, range(6, 14))  # one for each pass, and a pass can have to wait for the pool

        # Now each order is replaced, twice in a row, with a cancel of its own for each. That is more than the limits allow.
        replaced = []
        for _ in range(2):
            cancels = [asyncio.ensure_future(self.cancel(order)) for order in orders]
            placings = self.start_twenty_orders()
            while not all(task.done() for task in (*cancels, *placings)):
                await self.live(1, *cancels, *placings)
            replaced.extend(orders)
            orders = [placing.result() for placing in placings]
        while any(order.is_open for order in replaced):
            self.assertLess(self.passed, HOUR)
            await self.live(1)

        self.assertEqual([OrderState.CANCELED] * 40, [order.current_state for order in replaced])
        self.assertCountEqual([self.id_on_exchange(order) for order in replaced], self.cancelled_ids())
        self.assertEqual(
            {order.client_order_id for order in (*orders, missing)}, set(self.connector.in_flight_orders))
        self.assertEqual([OrderState.OPEN] * 20, [order.current_state for order in orders])
        self.assert_unknown(missing)
        self.assertEqual({1}, set(Counter(sent["client_order_id"] for sent in self.sent_orders()).values()))
        self.assertEqual(61, len(self.sent_orders()))
        # Each request for the prices is one for all nine pairs, also while the limits are reached.
        self.assertEqual({tuple(self.PAIRS)}, {
            tuple(parse_qs(request.query)["symbol"]) for request, second in self.arrived()
            if f"{request.method} {request.path}" == self.QUOTES and second > 0})
        placed = self.most_in_a_minute(lambda request: f"{request.method} {request.path}" == self.PLACE)
        self.assertEqual(20, placed)
        self.assertLessEqual(self.most_in_a_minute(lambda request: request.method == "GET"), 40)
        self.assertLessEqual(self.most_in_a_minute(lambda request: True), 90)
