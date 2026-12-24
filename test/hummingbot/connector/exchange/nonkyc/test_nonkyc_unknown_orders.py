"""HB-5.2: orders whose outcome is unknown.

A creation can end without an answer that says what became of the order, and the exchange can say "Order not found" of an
order that is live. The connector under test is the real one, with the fake exchange of test_nonkyc_fill_recovery.
"""
import asyncio
from collections import deque
from decimal import Decimal
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_fill_recovery import (
    PAIR,
    SYMBOL,
    _FakeNonkyc,
    _FillRecoveryTestCase,
)
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from bidict import bidict

from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import MarketEvent

UNKNOWN = NonkycExchange.UNKNOWN_EXCHANGE_ORDER_ID


def http_error(status, text="N/A", path=CONSTANTS.CREATE_ORDER_PATH_URL):
    """The error that RESTAssistant raises for an answer with this status."""
    return IOError(f"Error executing request POST https://exchange.test/api/v2{path}. HTTP status is {status}. "
                   f"Error: {text}")


class _FakeNonkycWithCreations(_FakeNonkyc):

    def __init__(self):
        super().__init__()
        self.creations = []  # the data of every creation that was sent
        self.creation_answers = deque()  # an answer, an exception, or a future with one of them
        self.cancel_answer = None
        self.list_requests = []
        self.list_answer = None  # instead of the active orders: an answer or an exception
        self.trades_answer = None  # the same for the trades

    async def get(self, path_url, params=None, **kwargs):
        if path_url == CONSTANTS.ACCOUNT_ORDERS_PATH_URL:
            self.list_requests.append(dict(params))
            if self.list_answer is not None:
                return self._answer(self.list_answer)
        if path_url == CONSTANTS.ACCOUNT_TRADES_PATH_URL and self.trades_answer is not None:
            return self._answer(self.trades_answer)
        return await super().get(path_url, params, **kwargs)

    async def post(self, path_url, data=None, **kwargs):
        if path_url == CONSTANTS.CANCEL_ORDER_PATH_URL:
            return self._answer(self.cancel_answer)
        assert path_url == CONSTANTS.CREATE_ORDER_PATH_URL, path_url
        self.creations.append(dict(data))
        answer = self.creation_answers.popleft()
        if isinstance(answer, asyncio.Future):
            answer = await answer
        return self._answer(answer)

    @staticmethod
    def _answer(answer):
        if isinstance(answer, Exception):
            raise answer
        return answer


class _UnknownOrdersTestCase(_FillRecoveryTestCase):

    def setUp(self):
        super().setUp()
        self.start_over()

    def start_over(self):
        self.exchange = _FakeNonkycWithCreations()
        self.start_connector()

    def start_connector(self, saved_states=None):
        super().start_connector(saved_states)

        async def post(*args, **kwargs):
            return await self.exchange.post(*args, **kwargs)

        self.ex._api_post = post
        self.ex._trading_rules[PAIR] = TradingRule(
            PAIR, min_price_increment=Decimal("0.01"), min_base_amount_increment=Decimal("0.0001"))
        self.ex._account_balances["USDT"] = self.ex._account_available_balances["USDT"] = Decimal("1000")
        self.created, self.failed = EventLogger(), EventLogger()
        self.ex.add_listener(MarketEvent.BuyOrderCreated, self.created)
        self.ex.add_listener(MarketEvent.OrderFailure, self.failed)

    async def create(self, answer, client_id="c-1"):
        """Creates an order for 10 at a price of 10."""
        self.exchange.creation_answers.append(answer)
        await self.ex._create_order(
            trade_type=TradeType.BUY, order_id=client_id, trading_pair=PAIR, amount=Decimal("10"),
            order_type=OrderType.LIMIT, price=Decimal("10"))
        await self.let_the_tracker_finish()
        return self.ex._order_tracker.all_fillable_orders[client_id]

    async def look(self, after=0, times=1):
        """Polling cycles, each of them so many seconds after the one before."""
        for _ in range(times):
            self.advance(after)
            await self.status_cycle()

    def entry(self, client_id="c-1", exchange_id="EX-1", executed="0"):
        """An entry of the list of active orders."""
        return {
            "id": exchange_id, "userProvidedId": client_id, "symbol": SYMBOL, "side": "buy", "status": "Active",
            "quantity": "10", "price": "10", "executedQuantity": executed, "isActive": True,
            "timestamp": int(self.now * 1e3), "updatedAt": int(self.now * 1e3),
        }

    def misses(self, client_id="c-1"):
        look = self.ex._second_looks.get(client_id)
        return 0 if look is None else look.misses

    def assert_kept(self, client_id="c-1"):
        self.assertIn(client_id, self.ex.in_flight_orders)
        self.assertTrue(self.ex.in_flight_orders[client_id].is_open)
        self.assertEqual([], self.failed.event_log)

    def assert_failed_once(self, client_id="c-1"):
        self.assertEqual([client_id], [event.order_id for event in self.failed.event_log])
        self.assertNotIn(client_id, self.ex.in_flight_orders)
        self.assertNotIn(client_id, self.ex._order_tracker.lost_orders)
        self.assertNotIn(client_id, self.ex._second_looks)


class TestCreation(_UnknownOrdersTestCase):
    """What the end of a creation says: not sent, rejected, or unknown."""

    async def test_an_unknown_outcome_keeps_the_order_and_its_hold(self):
        for answer in (
                # Errors after the request was sent.
                asyncio.TimeoutError(),
                aiohttp.ServerDisconnectedError(),
                aiohttp.ClientOSError(104, "Connection reset by peer"),
                aiohttp.ClientPayloadError("Response payload is not completed"),
                http_error(500), http_error(502), http_error(504), http_error(408),
                http_error(503, "Unknown error, please check your request or try again later."),
                ValueError("Expecting value: line 1 column 1 (char 0)"),
                # Answers that name no order, and do not say either that it was rejected.
                None, [], "OK", {}, {"createdAt": 1}, {"id": None, "createdAt": 1}, {"id": "", "createdAt": 1},
                {"error": "try again"}, {"error": {"message": "try again"}},
                {"error": {"code": 500, "message": "Internal error"}}):
            with self.subTest(answer=answer):
                self.start_over()
                self.ex._poll_notifier.clear()

                order = await self.create(answer)

                self.assert_kept()
                self.assertEqual(OrderState.OPEN, order.current_state)
                self.assertEqual(UNKNOWN, order.exchange_order_id)
                self.assertEqual(1, len(self.created.event_log))
                self.assertLessEqual(self.ex._account_available_balances["USDT"], Decimal("900"))
                self.assertEqual(["c-1"], [creation["userProvidedId"] for creation in self.exchange.creations])
                self.assertTrue(self.ex._poll_notifier.is_set())  # the status is asked for without a delay

    async def test_an_order_that_was_not_sent_or_was_rejected_fails_at_once(self):
        host = SimpleNamespace(host="exchange.test", port=443, ssl=True, is_ssl=True)
        insufficient_funds = {"error": {"code": 20001, "message": "Insufficient funds"}}
        for answer, counter in (
                (aiohttp.ClientConnectorError(host, ConnectionRefusedError(111, "Connection refused")),
                 "order_reject_other"),
                (ConnectionRefusedError(111, "Connection refused"), "order_reject_other"),
                (http_error(400, insufficient_funds), "order_reject_insufficient"),
                (http_error(400, ""), "order_reject_other"),
                (http_error(401, "Not authorized"), "order_reject_other"),
                (http_error(429, "Too many requests"), "order_reject_other"),
                (insufficient_funds, "order_reject_insufficient")):
            with self.subTest(answer=answer):
                self.start_over()

                await self.create(answer)

                self.assert_failed_once()
                self.assertEqual([], self.created.event_log)
                self.assertEqual(Decimal("1000"), self.ex._account_available_balances["USDT"])
                self.assertEqual(1, self.ex._error_counters[counter])
                self.assertEqual(1, len(self.exchange.creations))

    async def test_a_lost_connection_still_holds_back_the_next_order(self):
        await self.create(aiohttp.ServerDisconnectedError())
        self.assert_kept()

        await self.create({"id": "EX-2", "createdAt": 1}, client_id="c-2")

        self.assertEqual(1, len(self.exchange.creations))
        self.assert_failed_once("c-2")
        self.assertIn("c-1", self.ex.in_flight_orders)

    async def test_a_creation_is_sent_a_second_time_only_if_the_first_one_was_rejected(self):
        # An error that mentions the time counts as a wrong clock. The clock is set then, and the request sent again.
        for error, requests in (
                (http_error(500, "Please try again another time"), 1),
                (aiohttp.ClientOSError(10060, "The host did not properly respond after a period of time"), 1),
                (http_error(401, "Invalid nonce"), 2)):
            with self.subTest(error=error):
                self.start_over()
                del self.ex._api_post
                self.ex._update_time_synchronizer = AsyncMock()
                assistant = SimpleNamespace(execute_request=AsyncMock(side_effect=error))
                self.ex._web_assistants_factory = MagicMock()
                self.ex._web_assistants_factory.get_rest_assistant = AsyncMock(return_value=assistant)

                await self.create(None)

                self.assertEqual(requests, assistant.execute_request.await_count)
                self.assertEqual(requests == 1, "c-1" in self.ex.in_flight_orders)

    async def test_an_answer_without_a_time_does_not_lose_the_id(self):
        for changes in ({}, {"createdAt": None}, {"createdAt": "yesterday"}):
            with self.subTest(changes=changes):
                self.start_over()
                order = await self.create({"id": "EX-1", **changes})
                self.assert_kept()
                self.assertEqual("EX-1", order.exchange_order_id)

    async def test_the_log_does_not_show_the_headers_of_the_request(self):
        request = SimpleNamespace(
            real_url="https://exchange.test/api/v2/createorder", headers={"X-API-KEY": "throwaway-key"})
        error = aiohttp.ContentTypeError(request, (), status=200, message="unexpected mimetype: text/html")
        self.assertIn("throwaway-key", repr(error))

        with self.assertLogs(self.ex.logger(), level="DEBUG") as logs:
            await self.create(error)

        self.assert_kept()
        self.assertIn("c-1", "\n".join(logs.output))
        self.assertNotIn("throwaway-key", "\n".join(logs.output))

    async def test_the_normal_path_asks_for_nothing_more(self):
        order = await self.create({"id": "EX-1", "createdAt": int(self.now * 1e3)})
        self.set_order_status("Active", "0")
        await self.look()

        self.assertEqual("EX-1", order.exchange_order_id)
        self.assertEqual(1, len(self.exchange.creations))
        self.assertEqual(["EX-1"], self.exchange.order_requests)
        self.assertEqual(1, len(self.exchange.trade_requests))
        self.assertEqual([], self.exchange.list_requests)


class TestAnUnknownCreation(_UnknownOrdersTestCase):
    """What becomes of an order whose creation has timed out."""

    async def test_it_is_live(self):
        order = await self.create(asyncio.TimeoutError())
        self.set_order_status("Active", "0")

        await self.look()

        self.assert_kept()
        self.assertEqual("EX-1", order.exchange_order_id)
        self.assertEqual("c-1", self.exchange.order_requests[0])
        self.assertEqual(1, len(self.exchange.creations))

    async def test_it_is_live_and_fills_before_it_is_found(self):
        order = await self.create(asyncio.TimeoutError())
        self.exchange.trades += [self.row("t-1", quantity="4"), self.row("t-2", quantity="6")]
        self.set_order_status("Filled", "10")

        await self.look()

        self.assert_recorded_once(["t-1", "t-2"])
        self.assertTrue(order.is_filled)
        self.assertEqual(Decimal("10"), self.completed.event_log[0].base_asset_amount)
        self.assertEqual([], self.failed.event_log)
        self.assertEqual(1, len(self.exchange.creations))

    async def test_it_never_arrived(self):
        await self.create(asyncio.TimeoutError())
        await self.look()
        await self.look(after=120, times=2)
        self.assert_kept()

        await self.look(after=120)

        self.assert_failed_once()
        self.assertEqual({"status": "active", "limit": CONSTANTS.ACCOUNT_ORDERS_LIMIT}, self.exchange.list_requests[0])
        self.assertEqual(1, len(self.exchange.creations))

    async def test_it_is_not_found_at_first_and_found_later(self):
        order = await self.create(asyncio.TimeoutError())
        await self.look()
        await self.look(after=120, times=2)
        self.set_order_status("Active", "0")
        await self.look(after=120)
        self.assert_kept()
        self.assertEqual("EX-1", order.exchange_order_id)

        # What was not found before that counts no more.
        self.exchange.orders.clear()
        await self.look(after=120, times=3)
        self.assert_kept()
        await self.look(after=120)
        self.assert_failed_once()

    async def test_a_restart_does_not_forget_it(self):
        await self.create(asyncio.TimeoutError())
        await self.look()
        await self.look(after=120, times=2)

        self.start_connector(self.ex.tracking_states)
        order = self.ex.in_flight_orders["c-1"]
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        await self.look(after=120)
        self.assert_kept()

        self.exchange.trades.append(self.row("t-1", quantity="4"))
        self.set_order_status("Active", "4")
        await self.look(after=120)
        self.assert_kept()
        self.assertEqual("EX-1", order.exchange_order_id)
        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.exchange.creations))

    async def test_a_restart_before_its_creation_was_answered(self):
        self.track(exchange_id=None, amount="10")
        self.start_connector(self.ex.tracking_states)
        self.assertIsNone(self.ex.in_flight_orders["c-1"].exchange_order_id)

        await self.look()
        await self.look(after=120, times=2)
        self.assert_kept()
        await self.look(after=120)
        self.assert_failed_once()

    async def test_the_creation_is_still_waiting_for_its_answer(self):
        for answer, exchange_id in (({"id": "EX-1", "createdAt": 1}, "EX-1"), (asyncio.TimeoutError(), UNKNOWN)):
            with self.subTest(answer=answer):
                self.start_over()
                pending = asyncio.get_running_loop().create_future()
                creation = asyncio.ensure_future(self.create(pending))
                await self.let_the_tracker_finish()

                await self.look()
                await self.look(after=120, times=4)
                self.assert_kept()
                self.assertEqual([], self.exchange.list_requests)

                if isinstance(answer, Exception):
                    pending.set_exception(answer)
                else:
                    pending.set_result(answer)
                order = await creation
                self.assertEqual(exchange_id, order.exchange_order_id)
                await self.look()
                await self.look(after=120, times=2)
                self.assert_kept()

    async def test_the_stream_finds_it_before_the_creation_times_out(self):
        pending = asyncio.get_running_loop().create_future()
        creation = asyncio.ensure_future(self.create(pending))
        await self.let_the_tracker_finish()
        await self.receive(self.report("Active", "0"))

        pending.set_exception(asyncio.TimeoutError())
        order = await creation

        self.assert_kept()
        self.assertEqual("EX-1", order.exchange_order_id)
        self.assertEqual(1, len(self.created.event_log))


class TestOrderNotFound(_UnknownOrdersTestCase):
    """The second look at an order of which the exchange says "Order not found"."""

    async def test_neither_many_looks_nor_a_long_time_is_enough(self):
        self.track(amount="10")
        await self.look()
        await self.look(after=5, times=20)
        self.assert_kept()

        self.start_over()
        self.track(amount="10")
        await self.look()
        await self.look(after=1000)
        self.assert_kept()
        await self.look(after=5)
        self.assert_failed_once()

    async def test_it_is_in_the_list_of_active_orders(self):
        for exchange_id, entry in (
                (UNKNOWN, self.entry()),
                (None, self.entry()),
                ("EX-1", self.entry()),
                ("EX-1", self.entry(client_id=None)),  # found by its exchange id
                ("EX-WRONG", self.entry())):  # the id counts as unknown then, and is looked up again
            with self.subTest(exchange_id=exchange_id, client_id=entry["userProvidedId"]):
                self.start_over()
                order = self.track(exchange_id=exchange_id, amount="10")
                self.exchange.active_orders = [self.entry("c-other", "EX-other"), entry]

                await self.look()
                await self.look(after=120, times=5)

                self.assert_kept()
                self.assertEqual("EX-1", order.exchange_order_id)
                self.assertEqual(0, self.misses())

    async def test_an_incomplete_list_can_show_the_order_too(self):
        order = self.track(exchange_id=UNKNOWN, amount="10")
        self.exchange.list_answer = ["unreadable", self.entry()]
        await self.look()
        self.assert_kept()
        self.assertEqual("EX-1", order.exchange_order_id)

    async def test_a_list_as_long_as_the_limit_proves_nothing(self):
        with patch.object(CONSTANTS, "ACCOUNT_ORDERS_LIMIT", 3):
            self.track(amount="10")
            self.exchange.active_orders = [self.entry(None, f"EX-M{number}") for number in range(3)]
            await self.look()
            await self.look(after=120, times=9)
            self.assert_kept()
            self.assertEqual(0, self.misses())
            self.assertEqual({3}, {request["limit"] for request in self.exchange.list_requests})

            self.exchange.active_orders.pop()
            await self.look(after=120, times=3)
            self.assert_kept()
            await self.look(after=120)
            self.assert_failed_once()

    async def test_a_check_that_fails_or_cannot_be_read_does_not_count(self):
        list_entry = self.entry("c-other", "EX-other")
        for check, answer in (
                ("list_answer", http_error(500, path=CONSTANTS.ACCOUNT_ORDERS_PATH_URL)),
                ("list_answer", asyncio.TimeoutError()),
                ("list_answer", {}),
                ("list_answer", ["unreadable"]),
                ("list_answer", [{key: value for key, value in list_entry.items() if key != "id"}]),
                ("list_answer", [{key: value for key, value in list_entry.items() if key != "userProvidedId"}]),
                ("trades_answer", http_error(500, path=CONSTANTS.ACCOUNT_TRADES_PATH_URL)),
                ("trades_answer", asyncio.TimeoutError()),
                ("trades_answer", {}),
                ("trades_answer", ["unreadable"]),
                ("trades_answer", [self.row("t-1", order_id=None)])):
            with self.subTest(check=check, answer=answer):
                self.start_over()
                self.track(amount="10")
                setattr(self.exchange, check, answer)
                await self.look()
                await self.look(after=120, times=5)
                self.assert_kept()
                self.assertEqual(0, self.misses())

                setattr(self.exchange, check, None)
                await self.look(after=120, times=3)
                self.assert_kept()
                await self.look(after=120)
                self.assert_failed_once()

    async def test_its_trades_show_that_it_has_filled(self):
        # Neither its status nor the list knows the order, and its exchange id is not known either. Only the order that
        # a trade names can be asked for, and that answer names the client order id.
        order = await self.create(asyncio.TimeoutError())
        self.set_order_status("Filled", "10", exchange_id="EX-9")
        del self.exchange.orders["c-1"]
        self.exchange.trades += [
            self.row("t-1", order_id="EX-9", quantity="4"), self.row("t-2", order_id="EX-9", quantity="6")]

        await self.look()

        self.assertEqual("EX-9", order.exchange_order_id)
        self.assert_recorded_once(["t-1", "t-2"])
        self.assertEqual(1, len(self.completed.event_log))
        self.assertEqual([], self.failed.event_log)
        self.assertNotIn("c-1", self.ex.in_flight_orders)

    async def test_the_trades_of_others_are_not_taken_for_its_own(self):
        self.ex._set_trading_pair_symbol_map(bidict({SYMBOL: PAIR, "DASH/USDT": "DASH-USDT"}))
        await self.create(asyncio.TimeoutError())
        self.set_order_status("Filled", "3", client_id=None, exchange_id="EX-MANUAL")
        self.exchange.trades += [
            self.row("t-1", order_id="EX-MANUAL", quantity="3"),
            self.row("t-2", order_id="EX-SELL", side="Sell"),
            self.row("t-3", order_id="EX-DASH", market={"symbol": "DASH/USDT"}),
        ]

        await self.look()
        await self.look(after=120, times=3)

        self.assert_failed_once()
        self.assertEqual([], self.recorded())
        # The orders of the other side and of the other market cannot be the one, and one answer is enough.
        self.assertEqual({"c-1", "EX-MANUAL"}, set(self.exchange.order_requests))
        self.assertEqual(1, self.exchange.order_requests.count("EX-MANUAL"))

    async def test_a_trade_whose_order_cannot_be_asked_for_keeps_it(self):
        await self.create(asyncio.TimeoutError())
        self.exchange.trades.append(self.row("t-1", order_id="EX-NOT-FOUND-EITHER"))
        await self.look()
        await self.look(after=120, times=5)
        self.assert_kept()
        self.assertEqual(0, self.misses())

    async def test_only_some_orders_of_others_are_asked_for_in_one_look(self):
        await self.create(asyncio.TimeoutError())
        manual_orders = [f"EX-M{number}" for number in range(5)]
        for exchange_id in manual_orders:
            self.set_order_status("Filled", "1", client_id=None, exchange_id=exchange_id)
            self.exchange.trades.append(self.row(f"t-{exchange_id}", order_id=exchange_id))

        with patch.object(CONSTANTS, "ORDER_NOT_FOUND_MAX_LOOKUPS", 3):
            await self.look()
            asked = [request for request in self.exchange.order_requests if request in manual_orders]
            self.assertEqual(3, len(asked))
            self.assertEqual(0, self.misses())

            await self.look(after=120)
            asked = [request for request in self.exchange.order_requests if request in manual_orders]
            self.assertEqual(sorted(manual_orders), sorted(asked))
            self.assertEqual(1, self.misses())

    async def test_the_walk_through_its_trades_goes_on_after_the_page_bound(self):
        order = self.track(amount="10")
        self.add_trades(7, prefix="other", order_id="EX-SOMEONE")
        self.exchange.trades.append(self.row("mine", age=30, quantity="10"))

        with patch.object(CONSTANTS, "ACCOUNT_TRADES_PAGE_LIMIT", 3), \
                patch.object(CONSTANTS, "ACCOUNT_TRADES_MAX_PAGES_PER_CYCLE", 2):
            for expected_skips in ([None, 3], [6]):
                self.assert_kept()
                self.assertEqual(0, self.misses())
                self.exchange.trade_requests.clear()
                self.ex._cycle_page_budget = type(self.ex._cycle_page_budget)()  # as at the start of each cycle
                await self.ex._update_orders()
                await self.let_the_tracker_finish()
                self.assertEqual(expected_skips, [request.get("skip") for request in self.exchange.trade_requests])

        self.assert_recorded_once(["mine"])
        self.assertTrue(order.is_filled)
        self.assertEqual(1, len(self.completed.event_log))

    async def test_it_does_not_end_while_fills_are_missing(self):
        order = self.track(amount="10")
        await self.receive(self.report("Active", "5"))
        await self.look()
        await self.look(after=120, times=5)
        self.assert_kept()
        self.assertEqual(0, self.misses())

        self.exchange.trades.append(self.row("t-1", quantity="5"))
        await self.look(after=120)
        self.assert_recorded_once(["t-1"])
        await self.look(after=120, times=2)
        self.assert_kept()
        await self.look(after=120, times=2)
        self.assert_failed_once()
        self.assertEqual(Decimal("5"), order.executed_amount_base)

    async def test_it_does_not_end_while_one_of_its_trades_cannot_be_recorded(self):
        self.track(amount="10")
        self.exchange.trades.append(self.row("t-1", quantity="10", fee=None))
        await self.look()
        await self.look(after=120, times=5)
        self.assert_kept()
        self.assertEqual(0, self.misses())

        self.exchange.trades[0]["fee"] = "0.02"
        await self.look(after=120)
        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.completed.event_log))

    async def test_a_fill_between_two_looks_starts_the_count_over(self):
        self.track(amount="10")
        await self.look()
        await self.look(after=120, times=2)
        self.assertEqual(3, self.misses())

        self.exchange.trades.append(self.row("t-1"))
        await self.look(after=120)
        self.assert_recorded_once(["t-1"])
        self.assertEqual(0, self.misses())
        await self.look(after=120, times=3)
        self.assert_kept()
        await self.look(after=120)
        self.assert_failed_once()

    async def lose(self, client_id="c-1"):
        for _ in range(self.ex._order_tracker.lost_order_count_limit + 1):
            await self.ex._order_tracker.process_order_not_found(client_id)
        self.assertIn(client_id, self.ex._order_tracker.lost_orders)

    async def look_for_the_lost_orders(self, after=0, times=1):
        for _ in range(times):
            self.advance(after)
            await self.ex._update_lost_orders_status()
            await self.let_the_tracker_finish()

    async def test_a_lost_order_gets_the_second_look_too(self):
        self.track(amount="10")
        await self.lose()
        self.exchange.active_orders = [self.entry()]
        await self.look_for_the_lost_orders()
        await self.look_for_the_lost_orders(after=120, times=5)
        self.assertIn("c-1", self.ex._order_tracker.lost_orders)

        self.exchange.active_orders = []
        await self.look_for_the_lost_orders(after=120, times=3)
        self.assertIn("c-1", self.ex._order_tracker.lost_orders)
        await self.look_for_the_lost_orders(after=120)
        self.assert_failed_once()

    async def test_a_cancel_that_does_not_find_the_order_ends_nothing(self):
        self.exchange.cancel_answer = http_error(
            400, {"error": {"code": 20002, "message": "Active order not found for cancellation"}},
            path=CONSTANTS.CANCEL_ORDER_PATH_URL)
        order = self.track(amount="10")
        self.ex._poll_notifier.clear()
        for _ in range(10):
            self.assertIsNone(await self.ex._execute_cancel(PAIR, "c-1"))
        self.assert_kept()
        self.assertTrue(self.ex._poll_notifier.is_set())

        await self.lose()
        for _ in range(10):
            self.assertIsNone(await self.ex._execute_order_cancel(order))
        self.assertIn("c-1", self.ex._order_tracker.lost_orders)
