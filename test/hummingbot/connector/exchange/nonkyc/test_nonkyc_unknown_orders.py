"""HB-5.2 and HB-5.2c: orders whose outcome is unknown.

A creation can end without an answer that says what became of the order, and the exchange can say "Order not found" of an
order that is live. The connector under test is the real one, with the fake exchange of test_nonkyc_fill_recovery.
"""
import asyncio
import json
import time
from collections import deque
from decimal import Decimal
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_fill_recovery import (
    NOW,
    PAIR,
    SYMBOL,
    _FakeNonkyc,
    _FillRecoveryTestCase,
    order_not_found,
)
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from bidict import bidict
from sqlalchemy import text as sql_text
from sqlalchemy.exc import OperationalError

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS, nonkyc_web_utils as web_utils
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import MarketEvent
from hummingbot.model.order import Order
from hummingbot.model.order_status import OrderStatus
from hummingbot.model.trade_fill import TradeFill

UNKNOWN = NonkycExchange.UNKNOWN_EXCHANGE_ORDER_ID
STATE_KEY = NonkycExchange._PROCESSED_TRADE_IDS_STATE_KEY
HOLD_KEY = NonkycExchange._CREATION_HOLD_STATE_KEY


def error_answer(code, message="Some text"):
    return {"error": {"code": code, "message": message}}


def http_error(status, answer="N/A", path=CONSTANTS.CREATE_ORDER_PATH_URL):
    """The error that RESTAssistant raises for an answer with this status."""
    text = answer if isinstance(answer, str) else json.dumps(answer)
    return IOError(f"Error executing request POST https://exchange.test/api/v2{path}. HTTP status is {status}. "
                   f"Error: {text}")


class _FakeNonkycWithCreations(_FakeNonkyc):

    def __init__(self):
        super().__init__()
        self.creations = []  # the data of every creation that was sent
        self.creation_answers = deque()  # an answer, an exception, or a future with one of them
        self.cancels = []  # the id in every cancel that was sent
        self.cancel_answer = None
        self.list_requests = []
        self.list_answer = None  # instead of the active orders: an answer or an exception
        self.before_list_answer = None  # called before the active orders are answered
        self.trades_answer = None  # like list_answer, for the trades of the account
        self.balances = {"USDT": ("1000", "0")}  # available and held
        self.hold_back_next_balances = None  # an event the next balance answer waits for, with the balances of before

    async def get(self, path_url, params=None, **kwargs):
        if path_url == CONSTANTS.USER_BALANCES_PATH_URL:
            answer = [{"asset": asset, "available": available, "held": held}
                      for asset, (available, held) in self.balances.items()]
            event, self.hold_back_next_balances = self.hold_back_next_balances, None
            if event is not None:
                await event.wait()
            return answer
        if path_url == CONSTANTS.ACCOUNT_ORDERS_PATH_URL:
            self.list_requests.append(dict(params))
            if self.before_list_answer is not None:
                await self.before_list_answer()
            if self.list_answer is not None:
                return self._answer(self.list_answer)
        if path_url == CONSTANTS.ACCOUNT_TRADES_PATH_URL and self.trades_answer is not None:
            return self._answer(self.trades_answer)
        return await super().get(path_url, params, **kwargs)

    async def post(self, path_url, data=None, **kwargs):
        if path_url == CONSTANTS.CANCEL_ORDER_PATH_URL:
            self.cancels.append(data["id"])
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

    async def create(self, answer, client_id="c-1", trade_type=TradeType.BUY):
        """Creates an order for 10 at a price of 10."""
        self.exchange.creation_answers.append(answer)
        await self.ex._create_order(
            trade_type=trade_type, order_id=client_id, trading_pair=PAIR, amount=Decimal("10"),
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
        misses = self.ex._misses.get(client_id)
        return 0 if misses is None else misses.count

    def assert_kept(self, client_id="c-1"):
        self.assertIn(client_id, self.ex.in_flight_orders)
        self.assertTrue(self.ex.in_flight_orders[client_id].is_open)
        self.assertEqual([], self.failed.event_log)

    def assert_failed_once(self, client_id="c-1"):
        self.assertEqual([client_id], [event.order_id for event in self.failed.event_log])
        self.assertNotIn(client_id, self.ex.in_flight_orders)
        self.assertNotIn(client_id, self.ex._order_tracker.lost_orders)
        self.assertNotIn(client_id, self.ex._misses)

    async def assert_it_ends_after_three_misses(self, first_after=150):
        """The next look is the first miss that counts. The third one comes five minutes later and is the last."""
        for count, after in ((1, first_after), (2, 150)):
            await self.look(after=after)
            self.assertEqual(count, self.misses())
            self.assert_kept()
        await self.look(after=150)
        self.assert_failed_once()


class TestCreation(_UnknownOrdersTestCase):
    """What the end of a creation says: not sent, refused, or unknown."""

    async def test_an_unknown_outcome_keeps_the_order_and_its_hold(self):
        for answer in (
                # Errors after the request was sent.
                asyncio.TimeoutError(),
                aiohttp.ServerDisconnectedError(),
                aiohttp.ClientOSError(104, "Connection reset by peer"),
                aiohttp.ClientPayloadError("Response payload is not completed"),
                ValueError("Expecting value: line 1 column 1 (char 0)"),
                # The exchange says of 500 and 504 "check your orders before retrying".
                http_error(500), http_error(502), http_error(504), http_error(503, error_answer(503)),
                http_error(500, error_answer(500)), http_error(500, error_answer(20001, "Insufficient funds")),
                # An error without a code that is known as a refusal. Texts are not read.
                http_error(400), http_error(400, ""), http_error(400, "Insufficient funds"), http_error(403),
                http_error(429, "Too many requests"), http_error(400, {"error": "Bad Request"}),
                http_error(400, {"error": {"message": "Insufficient funds"}}), http_error(400, error_answer(None)),
                http_error(400, error_answer(20002)), http_error(400, error_answer(99999)),
                http_error(408, error_answer(408)), http_error(409, error_answer(409)),
                http_error(499, error_answer(499, "20001")),
                # The same with HTTP 200, and answers that name no order.
                None, [], "OK", {}, {"createdAt": 1}, {"id": None, "createdAt": 1}, {"id": "", "createdAt": 1},
                {"error": "try again"}, {"error": {"message": "Insufficient funds"}}, error_answer(500),
                error_answer(503), error_answer(504), error_answer(401), error_answer(409), error_answer(99999)):
            with self.subTest(answer=answer):
                self.start_over()
                self.ex._poll_notifier.clear()

                order = await self.create(answer)

                self.assert_kept()
                self.assertEqual(OrderState.OPEN, order.current_state)
                self.assertEqual(UNKNOWN, order.exchange_order_id)
                self.assertEqual(1, len(self.created.event_log))
                self.assertLessEqual(self.ex._account_available_balances["USDT"], Decimal("900"))
                self.assertIn("c-1", self.ex._creation_holds)
                self.assertEqual(["c-1"], [creation["userProvidedId"] for creation in self.exchange.creations])
                self.assertTrue(self.ex._poll_notifier.is_set())  # the status is asked for without a delay

    async def test_an_order_that_was_not_sent_or_was_refused_fails_at_once(self):
        host = SimpleNamespace(host="exchange.test", port=443, ssl=True, is_ssl=True)
        cases = [
            (aiohttp.ClientConnectorError(host, ConnectionRefusedError(111, "Connection refused")), None),
            (ConnectionRefusedError(111, "Connection refused"), None),
            (web_utils.RequestNotSentError("The order was not sent"), None),
            (http_error(401), None),
            (http_error(401, "Not authorized"), None),
            (http_error(401, error_answer(99999)), None),
            (http_error(403, error_answer(403)), 403),
            (http_error(429, error_answer(429)), 429),
            (http_error(422, error_answer(10001)), 10001),
        ]
        for code in (400, 2001, 10001, 20001, 403, 1002, 1034, 429):
            for form in (code, str(code)):
                cases += [(http_error(400, error_answer(form)), code), (error_answer(form), code)]
        for answer, code in cases:
            with self.subTest(answer=answer):
                self.start_over()

                await self.create(answer)

                self.assert_failed_once()
                self.assertEqual([], self.created.event_log)
                self.assertEqual(Decimal("1000"), self.ex._account_available_balances["USDT"])
                self.assertEqual({}, self.ex._creation_holds)
                counter = "order_reject_insufficient" if code == 20001 else "order_reject_other"
                self.assertEqual(1, self.ex._error_counters[counter])
                self.assertEqual(1, len(self.exchange.creations))

    async def test_a_lost_connection_still_holds_back_the_next_order(self):
        await self.create(aiohttp.ServerDisconnectedError())
        self.assert_kept()

        await self.create({"id": "EX-2", "createdAt": 1}, client_id="c-2")

        self.assertEqual(1, len(self.exchange.creations))
        self.assert_failed_once("c-2")
        self.assertIn("c-1", self.ex.in_flight_orders)

    def answer_through_the_real_request(self, *answers):
        """The creations go through the request method of the connector here, which looks at the errors, too."""
        del self.ex._api_post
        self.ex._update_time_synchronizer = AsyncMock()
        assistant = SimpleNamespace(execute_request=AsyncMock(side_effect=answers))
        self.ex._web_assistants_factory = MagicMock()
        self.ex._web_assistants_factory.get_rest_assistant = AsyncMock(return_value=assistant)
        return assistant

    async def assert_the_next_order_is_sent_at_once(self, assistant):
        sent = assistant.execute_request.await_count
        creation = asyncio.ensure_future(self.create(None, client_id="c-2"))
        await self.let_the_tracker_finish()  # no timer is waited for here
        self.assertEqual(sent + 1, assistant.execute_request.await_count)
        await creation

    async def test_the_text_of_a_refusal_does_not_hold_back_the_next_order(self):
        for text in ("Server disconnected", "ServerDisconnectedError", "Invalid nonce", "Your timestamp is too old",
                     "Check the time of your clock"):
            for refusal in (http_error(400, error_answer(10001, text)), error_answer(10001, text)):
                with self.subTest(refusal=refusal):
                    self.start_over()
                    assistant = self.answer_through_the_real_request(refusal, {"id": "EX-2", "createdAt": 1})

                    await self.create(None)
                    self.assert_failed_once()
                    self.assertEqual(0, self.ex._last_server_disconnect_time)

                    await self.assert_the_next_order_is_sent_at_once(assistant)
                    self.assertEqual(2, assistant.execute_request.await_count)
                    self.assertEqual("EX-2", self.ex.in_flight_orders["c-2"].exchange_order_id)

    async def test_a_creation_is_sent_only_once(self):
        # Whatever an error says about the time, the request is not sent again.
        for error, is_kept in (
                (http_error(500, "Please try again another time"), True),
                (aiohttp.ClientOSError(10060, "The host did not properly respond after a period of time"), True),
                # Neither the word "timeout" nor the path of the request is in this one.
                (TimeoutError("response time limit exceeded"), True),
                (http_error(408, "Response time limit exceeded"), True),
                (http_error(400, "Invalid nonce"), True),
                (http_error(400, error_answer(10001, "Invalid nonce")), False),
                (http_error(401, "Invalid nonce"), False)):
            with self.subTest(error=error):
                self.start_over()
                assistant = self.answer_through_the_real_request(error, error)

                await self.create(None)

                self.assertEqual(1, assistant.execute_request.await_count)
                self.assertEqual(is_kept, "c-1" in self.ex.in_flight_orders)
                await self.assert_the_next_order_is_sent_at_once(assistant)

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
        self.assertEqual(1, self.ex._update_balances.await_count)


class TestTheHoldOfAnUnknownCreation(_UnknownOrdersTestCase):
    """The hold ends once the exchange has named the order, because its balance has the hold then, or once the order has
    ended, and a balance that was asked for after that has come. A balance answer alone does not end it."""

    def start_connector(self, saved_states=None):
        super().start_connector(saved_states)
        del self.ex._update_balances  # here it is the real one
        self.ex._balance_recheck_in_progress = True  # no second request two seconds after a large difference

    async def create_unknown(self, trade_type=TradeType.BUY, client_id="c-1"):
        order = await self.create(asyncio.TimeoutError(), client_id=client_id, trade_type=trade_type)
        # A balance answer that was requested before the order was sent is ignored. The next request comes later here,
        # also if the clock of the PC has not moved in between.
        self.ex._pre_adjusted_assets.clear()
        return order

    def assert_available(self, amount, asset="USDT"):
        self.assertEqual(Decimal(amount), self.ex.get_available_balance(asset))

    def assert_held_back(self):
        hold = Decimal("100") * (1 + self.ex.estimate_fee_pct(is_maker=False))
        self.assert_available(Decimal("1000") - hold)
        self.assertEqual(Decimal("1000"), self.ex.get_balance("USDT"))

    async def start_creation(self, client_id="c-1", trade_type=TradeType.BUY):
        """A creation that the exchange has not answered yet."""
        answer = asyncio.get_running_loop().create_future()
        creation = asyncio.ensure_future(self.create(answer, client_id=client_id, trade_type=trade_type))
        await self.let_the_tracker_finish()
        return answer, creation

    @staticmethod
    def balance_messages(available, held):
        entry = {"ticker": "USDT", "available": available, "held": held}
        return ({"method": "balanceUpdate", "params": entry},
                {"method": "currentBalances", "result": [entry]},
                {"id": 8, "result": [entry]})  # the answer to the subscription

    async def test_balance_generation_is_the_start_of_the_applied_request(self):
        clock = SimpleNamespace(time=lambda: self.now, monotonic=time.monotonic)
        with patch("hummingbot.connector.exchange.nonkyc.nonkyc_exchange.time", clock):
            generation = self.ex.balance_generation
            release = self.exchange.hold_back_next_balances = asyncio.Event()
            reading = asyncio.create_task(self.ex._update_balances())
            await self.let_the_tracker_finish()
            self.assertIsNone(self.exchange.hold_back_next_balances)
            self.assertIsNone(generation("USDT"))
            self.advance(1)
            release.set()
            await reading
            self.assertEqual(NOW, generation("USDT"))

            # The later answer ends a hold. The connector discards the earlier answer altogether.
            await self.create_unknown()
            release = self.exchange.hold_back_next_balances = asyncio.Event()
            older = asyncio.create_task(self.ex._update_balances())
            await self.let_the_tracker_finish()
            self.assertIsNone(self.exchange.hold_back_next_balances)
            await self.receive(self.report("Active", "0"))
            self.advance(1)
            self.exchange.balances["USDT"] = ("899.85", "100.15")
            await self.ex._update_balances()
            release.set()
            await older
            self.assertEqual(NOW + 2, generation("USDT"))
            self.assert_available("899.85")

    async def test_a_late_answer_without_a_creation_hold_cannot_keep_a_newer_generation(self):
        clock = SimpleNamespace(time=lambda: self.now, monotonic=time.monotonic)
        for case in ("ordinary", "reconnect", "incomplete", "pre-adjusted"):
            with self.subTest(case=case), patch("hummingbot.connector.exchange.nonkyc.nonkyc_exchange.time", clock):
                self.start_over()
                self.exchange.balances["XMR"] = ("2", "0")
                await self.ex._update_balances()
                self.advance(1)
                started = self.now
                if case == "incomplete":
                    del self.exchange.balances["XMR"]
                release = self.exchange.hold_back_next_balances = asyncio.Event()
                older = asyncio.create_task(self.ex._update_balances())
                await self.let_the_tracker_finish()
                self.assertIsNone(self.exchange.hold_back_next_balances)
                if case == "pre-adjusted":
                    self.ex._pre_adjusted_assets["USDT"] = self.now
                if case != "ordinary":
                    # Drive the reconnect's balance read ourselves while the first poll is still waiting.
                    with patch.object(self.ex, "_start_settling"):
                        self.ex._settle_after_reconnect()
                self.advance(1)
                self.exchange.balances = {"USDT": ("999.5", "0"), "XMR": ("2.25", "0")}
                if case == "ordinary":
                    await self.ex._update_balances()
                else:
                    await self.ex._refresh_balances_after_reconnect()
                self.assertEqual(Decimal("999.5"), self.ex.get_balance("USDT"))
                self.assert_available("999.5")
                for asset in ("USDT", "XMR"):
                    self.assertEqual(self.now, self.ex.balance_generation(asset))

                release.set()
                await older
                self.assertEqual(Decimal("1000"), self.ex.get_balance("USDT"))
                self.assert_available("999.5" if case == "pre-adjusted" else "1000")
                expected = started if case == "ordinary" else None
                self.assertEqual(expected, self.ex.balance_generation("USDT"))
                if case == "incomplete":
                    self.assertTrue(self.ex.is_balance_settling)
                    self.assertEqual({"XMR"}, self.ex._missing_nonzero_balance_assets)
                    self.assertEqual(Decimal("2.25"), self.ex.get_balance("XMR"))
                    self.assertEqual(self.now, self.ex.balance_generation("XMR"))
                else:
                    self.assertEqual(Decimal("2"), self.ex.get_balance("XMR"))
                    self.assertEqual(expected, self.ex.balance_generation("XMR"))

    async def test_incomplete_and_skipped_balances_do_not_get_a_new_generation(self):
        clock = SimpleNamespace(time=lambda: self.now, monotonic=time.monotonic)
        with patch("hummingbot.connector.exchange.nonkyc.nonkyc_exchange.time", clock):
            self.exchange.balances["XMR"] = ("2", "0")
            await self.ex._update_balances()
            self.advance(1)
            self.exchange.balances["XMR"] = ("NaN", "0")
            with self.assertRaises(ValueError):
                await self.ex._update_balances()
            self.assertEqual(NOW, self.ex.balance_generation("USDT"))
            del self.exchange.balances["XMR"]
            await self.ex._update_balances()
            self.assertTrue(self.ex.is_balance_settling)
            self.assertEqual(NOW, self.ex.balance_generation("XMR"))
            self.assertEqual(NOW, self.ex.balance_generation("USDT"))

            self.exchange.balances["XMR"] = ("2", "0")
            self.exchange.balances["USDT"] = ("999", "2")
            self.ex._pre_adjusted_assets["USDT"] = self.now
            await self.ex._update_balances()
            self.assertEqual(Decimal("1001"), self.ex.get_balance("USDT"))
            self.assert_available("1000")
            self.assertEqual(NOW, self.ex.balance_generation("USDT"))
            self.assertEqual(self.now, self.ex.balance_generation("XMR"))
            self.advance(1)
            self.ex._outdated_balance_requests["XMR"] = self.ex._balance_requests + 1
            await self.ex._update_balances()
            self.assertEqual(self.now, self.ex.balance_generation("USDT"))
            self.assertEqual(NOW + 1, self.ex.balance_generation("XMR"))

    async def test_a_stream_balance_has_no_request_time(self):
        for message in self.balance_messages("930", "20"):
            await self.ex._update_balances()
            self.assertIsNotNone(self.ex.balance_generation("USDT"))
            await self.receive(message)
            self.assert_available("930")
            self.assertIsNone(self.ex.balance_generation("USDT"))

    async def test_the_buy_reserve_uses_the_rate_of_the_creation_hold(self):
        self.assertFalse(getattr(self.ex, "SELL_FEE_CAN_BE_IN_BASE", False))
        self.assertEqual(Decimal("0.0015"), self.ex.buy_reserve_rate(PAIR))
        with patch.object(self.ex, "estimate_fee_pct", side_effect=LookupError()):
            self.assertIsNone(self.ex.buy_reserve_rate(PAIR))
            for rate in (Decimal("0"), Decimal("0.003")):
                self.ex._trading_fees = {"maker_fee": Decimal("0.001"), "taker_fee": rate}
                hold = self.ex._new_creation_hold(PAIR, TradeType.BUY, Decimal(10), Decimal(10))
                self.assertEqual(rate, self.ex.buy_reserve_rate(PAIR))
                self.assertEqual(hold.amount, 100 * (1 + self.ex.buy_reserve_rate(PAIR)))
        self.assertEqual(0, self.ex._balance_requests)
        self.assertEqual([], self.exchange.creations)

    async def test_no_balance_answer_ends_it(self):
        await self.create_unknown()
        await self.look()
        self.assert_held_back()

        for message in self.balance_messages("1000", "0"):
            with self.subTest(message=message):
                await self.receive(message)
                self.assert_held_back()

    async def test_it_begins_when_the_order_is_sent(self):
        for answer, left in (
                ({"id": "EX-1", "createdAt": 1}, "899.7"),
                (asyncio.TimeoutError(), "899.7"),
                (http_error(400, error_answer(20001)), "1000"),
                (error_answer(20001), "1000"),
                (web_utils.RequestNotSentError("The order was not sent"), "1000")):
            with self.subTest(answer=answer):
                self.start_over()
                self.ex._trading_fees = {"maker_fee": Decimal("0.001"), "taker_fee": Decimal("0.003")}
                pending, creation = await self.start_creation()
                self.assertEqual(1, len(self.exchange.creations))
                self.assert_available("899.7")

                # The exchange answers these before it has the order.
                await self.ex._update_balances()
                self.assert_available("899.7")
                for message in self.balance_messages("1000", "0"):
                    await self.receive(message)
                    self.assert_available("899.7")

                if isinstance(answer, Exception):
                    pending.set_exception(answer)
                else:
                    pending.set_result(answer)
                await creation
                self.assert_available(left)
                self.assertEqual({}, self.ex._creations_in_progress)

    async def test_a_refusal_gives_back_no_more_than_was_taken(self):
        self.exchange.balances["USDT"] = ("50", "0")
        await self.ex._update_balances()
        for client_id, has_new_balance in (("c-1", False), ("c-2", True)):
            with self.subTest(has_new_balance=has_new_balance):
                pending, creation = await self.start_creation(client_id)
                self.assert_available("0")
                if has_new_balance:
                    await self.ex._update_balances()
                    self.assert_available("0")
                pending.set_exception(http_error(400, error_answer(20001)))
                await creation
                self.assert_available("50")

    async def test_two_creations_at_the_same_time(self):
        first, first_creation = await self.start_creation()
        self.assert_available("899.85")
        second, second_creation = await self.start_creation("c-2")
        self.assert_available("799.7")

        first.set_exception(http_error(400, error_answer(20001)))
        await first_creation
        self.assert_available("899.85")
        second.set_result({"id": "EX-2", "createdAt": 1})
        await second_creation
        self.assert_available("899.85")

        for message in self.balance_messages("899.85", "100.15"):
            await self.receive(message)
            self.assert_available("899.85")

    async def test_the_stream_names_the_order_before_its_creation_is_answered(self):
        pending, creation = await self.start_creation()
        self.exchange.balances["USDT"] = ("899.85", "100.15")
        balance_update = self.balance_messages("899.85", "100.15")[0]
        await self.receive(self.report("Active", "0"), balance_update)
        self.assert_available("799.7")  # counted twice, but only until a balance is asked for after that

        await self.ex._update_balances()
        self.assert_available("899.85")
        await self.receive(balance_update)
        self.assert_available("899.85")
        pending.set_result({"id": "EX-1", "createdAt": 1})
        await creation
        self.assert_available("899.85")

    async def test_an_order_that_has_ended_before_its_creation_is_answered_gives_back_what_it_has_not_spent(self):
        # The stream brings the fill and the end. A balance that knows the fill can come before the creation is
        # answered. One that was asked for before the order was sent does not know it, and is answered last.
        paid_in_another_asset = {"alternateFeeAsset": "NKC", "alternateFee": "0.5"}
        for trade_type, filled, fee, asset, left in (
                (TradeType.BUY, "10", {}, "USDT", "899.98"),
                (TradeType.BUY, "4", {}, "USDT", "959.98"),
                (TradeType.BUY, "10", paid_in_another_asset, "USDT", "900"),
                (TradeType.BUY, "10", {"tradeFee": "0.2"}, "USDT", "899.8"),  # it holds only 0.15 for the fee
                (TradeType.SELL, "10", {}, "XMR", "40"),
                (TradeType.SELL, "10", {"alternateFeeAsset": "XMR", "alternateFee": "0.5"}, "XMR", "39.5"),
                (TradeType.SELL, "4", {}, "XMR", "46")):
            for answer in ({"id": "EX-1", "createdAt": 1}, asyncio.TimeoutError()):
                for has_new_balance in (False, True):
                    with self.subTest(trade_type=trade_type, filled=filled, fee=fee, answer=answer,
                                      has_new_balance=has_new_balance):
                        self.start_over()
                        self.exchange.balances["XMR"] = ("50", "0")
                        await self.ex._update_balances()
                        event = self.exchange.hold_back_next_balances = asyncio.Event()
                        old_request = asyncio.ensure_future(self.ex._update_balances())
                        await self.let_the_tracker_finish()

                        pending, creation = await self.start_creation(trade_type=trade_type)
                        fill = self.report("Active", filled, trade_id="t-1", quantity=filled)
                        fill["params"].update(fee)
                        await self.receive(fill, self.report("Filled" if filled == "10" else "Cancelled", filled))
                        self.assertNotIn("c-1", self.ex.in_flight_orders)
                        self.assert_recorded_once(["t-1"])
                        if has_new_balance:
                            self.exchange.balances[asset] = (left, "0")
                            await self.ex._update_balances()
                            self.assert_available(left, asset)

                        self.ex._poll_notifier.clear()
                        if isinstance(answer, Exception):
                            pending.set_exception(answer)
                        else:
                            pending.set_result(answer)
                        await creation
                        self.assert_available(left, asset)
                        # Only the exchange knows what is really left, so it is asked at once.
                        self.assertEqual(not has_new_balance, self.ex._poll_notifier.is_set())
                        self.assertEqual(({}, {}), (self.ex._creations_in_progress, self.ex._creation_holds))

                        self.assertFalse(old_request.done())
                        event.set()
                        await old_request
                        self.assert_available(left, asset)

                        self.ex._pre_adjusted_assets.clear()  # the next request comes later, see create_unknown
                        self.exchange.balances[asset] = ("33", "0")
                        await self.ex._update_balances()
                        self.assert_available("33", asset)

    async def test_a_message_of_the_stream_lets_no_older_balance_answer_through(self):
        # The balance is asked for before the order is sent, and answered last. In between the creation is answered, and
        # the stream brings the right balance.
        for has_filled, available, held in ((True, "899.98", "0"), (False, "899.85", "100.15")):
            for message in self.balance_messages(available, held)[:2]:
                with self.subTest(has_filled=has_filled, message=message):
                    self.start_over()
                    event = self.exchange.hold_back_next_balances = asyncio.Event()
                    old_request = asyncio.ensure_future(self.ex._update_balances())
                    await self.let_the_tracker_finish()

                    pending, creation = await self.start_creation()
                    if has_filled:
                        await self.receive(self.report("Filled", "10", trade_id="t-1", quantity="10"))
                        self.assertNotIn("c-1", self.ex.in_flight_orders)
                    pending.set_result({"id": "EX-1", "createdAt": 1})
                    await creation
                    await self.receive(message)
                    self.assert_available(available)

                    self.assertFalse(old_request.done())
                    event.set()
                    await old_request
                    self.assert_available(available)
                    self.assertEqual(Decimal(available) + Decimal(held), self.ex.get_balance("USDT"))

                    self.exchange.balances["USDT"] = ("33", "0")
                    await self.ex._update_balances()
                    self.assert_available("33")

    async def test_fills_that_cost_more_than_the_order_holds(self):
        # The rates of the account are not known, so the order holds the default of 0.15 percent. The exchange takes 0.2.
        fill = self.report("Active", "10", trade_id="t-1", quantity="10")
        fill["params"]["tradeFee"] = "0.2"
        for answer, fills_first in (
                ({"id": "EX-1", "createdAt": 1}, True), (asyncio.TimeoutError(), True), (asyncio.TimeoutError(), False)):
            with self.subTest(answer=answer, fills_first=fills_first):
                self.start_over()
                pending, creation = await self.start_creation()
                if not fills_first:
                    pending.set_exception(answer)
                    await creation
                self.assert_available("899.85")

                await self.receive(fill)
                self.assert_available("899.8")
                for message in self.balance_messages("1000", "0"):  # nobody can say from when they are
                    await self.receive(message)
                    self.assert_available("899.8")

                if fills_first:
                    if isinstance(answer, Exception):
                        pending.set_exception(answer)
                    else:
                        pending.set_result(answer)
                    await creation
                await self.receive(fill)  # the same fill costs nothing more
                self.assert_available("899.8")

                self.ex._pre_adjusted_assets.clear()  # the next request comes later, see create_unknown
                self.exchange.balances["USDT"] = ("899.8", "0")
                await self.ex._update_balances()
                self.assert_available("899.8")
                self.assertEqual({}, self.ex._creation_holds)

    async def test_a_fill_is_not_taken_off_a_balance_that_has_the_hold(self):
        pending, creation = await self.start_creation()
        await self.receive(self.report("Active", "0"))
        self.exchange.balances["USDT"] = ("899.8", "100.2")
        await self.ex._update_balances()
        self.assert_available("899.8")

        before = self.ex.balance_generation("USDT")
        self.assertIsNotNone(before)
        await self.receive(self.report("Filled", "10", trade_id="t-1", quantity="10"))
        self.assertEqual(before, self.ex.balance_generation("USDT"))
        self.assert_available("899.8")
        pending.set_result({"id": "EX-1", "createdAt": 1})
        await creation
        self.assert_available("899.8")

    async def test_a_market_buy_holds_what_its_fills_have_cost(self):
        # It has no price, so nothing is held when it is sent. That it is sent at all needs the setting.
        self.ex._allow_market_buys = True
        self.ex.start_tracking_order(
            order_id="c-1", exchange_order_id=None, trading_pair=PAIR, order_type=OrderType.MARKET,
            trade_type=TradeType.BUY, price=Decimal("NaN"), amount=Decimal("10"))
        pending = asyncio.get_running_loop().create_future()
        self.exchange.creation_answers.append(pending)
        placement = asyncio.ensure_future(self.ex._place_order_and_process_update(self.ex.in_flight_orders["c-1"]))
        await self.let_the_tracker_finish()
        self.assert_available("1000")

        await self.receive(self.report("Filled", "10", trade_id="t-1", quantity="10"))
        self.assert_available("899.98")
        pending.set_result({"id": "EX-1", "createdAt": 1})
        await placement
        await self.let_the_tracker_finish()
        self.assert_available("899.98")

    async def test_the_creation_is_interrupted(self):
        # The task that waits for the answer is cancelled. Nobody can say then whether the exchange has the order.
        _, creation = await self.start_creation()
        creation.cancel()
        await asyncio.gather(creation, return_exceptions=True)
        self.assert_held_back()
        self.ex._pre_adjusted_assets.clear()
        await self.look()
        self.assert_kept()
        self.assert_held_back()

        self.exchange.balances["USDT"] = ("899.85", "100.15")
        self.set_order_status("Active", "0")
        await self.look(after=120)
        self.assertEqual("EX-1", self.ex.in_flight_orders["c-1"].exchange_order_id)
        self.assert_available("899.85")
        self.assertEqual({}, self.ex._creation_holds)

    async def test_it_stays_as_it_was_when_the_order_was_sent(self):
        # The rates of the account change afterwards, and after the restart they are not known at all.
        self.ex._trading_fees = {"maker_fee": Decimal("0.001"), "taker_fee": Decimal("0.003")}
        await self.create_unknown()
        self.assert_available("899.7")  # the first hold, before any balance answer

        self.ex._trading_fees = {"maker_fee": Decimal("0.004"), "taker_fee": Decimal("0.005")}
        await self.look()
        self.assert_available("899.7")
        await self.receive({"method": "balanceUpdate", "params": {"ticker": "USDT", "available": "1000", "held": "0"}})
        self.assert_available("899.7")

        self.start_connector(self.ex.tracking_states)
        self.assertEqual({}, self.ex._trading_fees)
        await self.look()
        self.assert_available("899.7")

    async def test_the_rates_change_before_the_creation_is_answered(self):
        self.ex._trading_fees = {"maker_fee": Decimal("0.001"), "taker_fee": Decimal("0.003")}
        pending = asyncio.get_running_loop().create_future()
        creation = asyncio.ensure_future(self.create(pending))
        await self.let_the_tracker_finish()
        self.ex._trading_fees = {"maker_fee": Decimal("0.004"), "taker_fee": Decimal("0.005")}
        pending.set_exception(asyncio.TimeoutError())
        await creation

        self.assert_available("899.7")
        self.ex._pre_adjusted_assets.clear()
        await self.look()
        self.assert_available("899.7")

    async def test_a_taker_rate_of_zero_is_a_rate(self):
        self.assertGreater(self.ex.estimate_fee_pct(is_maker=False), 0)  # the default, if no rate is known
        self.ex._trading_fees = {"maker_fee": Decimal("0"), "taker_fee": Decimal("0")}
        await self.create_unknown()
        self.assert_available("900")
        await self.look()
        self.assert_available("900")

        self.start_connector(self.ex.tracking_states)
        await self.look()
        self.assert_available("900")

    async def test_it_is_saved_while_the_creation_is_not_answered(self):
        self.ex._trading_fees = {"maker_fee": Decimal("0.001"), "taker_fee": Decimal("0.003")}
        pending = asyncio.get_running_loop().create_future()
        creation = asyncio.ensure_future(self.create(pending))
        await self.let_the_tracker_finish()
        states = self.ex.tracking_states
        pending.set_exception(asyncio.TimeoutError())
        await creation

        self.start_connector(states)
        await self.look()
        self.assert_available("899.7")

    async def test_a_saved_hold_that_cannot_be_read(self):
        for saved in ("text", 5, {}, [], ["USDT"], ["USDT", "abc"], ["USDT", "NaN"], ["USDT", "-1"], ["USDT", None],
                      ["XRP", "5"], [["USDT"], "5"]):
            with self.subTest(saved=saved):
                self.start_over()
                await self.create_unknown()
                states = self.ex.tracking_states
                states["c-1"][HOLD_KEY] = saved
                with self.assertLogs(self.ex.logger(), level="WARNING") as logs:
                    self.start_connector(states)
                self.assertEqual(1, sum("cannot be read from the saved state" in line for line in logs.output))
                self.assertIn("c-1", self.ex.in_flight_orders)
                await self.look()
                self.assert_held_back()

    async def test_the_build_of_today_can_read_the_saved_state(self):
        # It hands every key but its reserved one to the order tracker, which reads each of them as an order.
        await self.create_unknown()
        states = json.loads(json.dumps(self.ex.tracking_states))
        asset, amount = states["c-1"][HOLD_KEY]
        self.assertEqual(("USDT", Decimal("100.15")), (asset, Decimal(amount)))
        del states[STATE_KEY]
        tracker = ClientOrderTracker(connector=self.ex)
        tracker.restore_tracking_states(states)
        self.assertEqual({"c-1": UNKNOWN}, {order_id: order.exchange_order_id
                                            for order_id, order in tracker.active_orders.items()})

    async def test_an_answer_from_before_the_order_was_found_does_not_end_it(self):
        # The balance is asked for while the exchange does not have the order yet. Its answer comes after the order was
        # found, either before or after the answer to the next request.
        for found_by in ("stream", "poll"):
            for comes_last in (False, True):
                with self.subTest(found_by=found_by, comes_last=comes_last):
                    self.start_over()
                    order = await self.create_unknown()
                    event = self.exchange.hold_back_next_balances = asyncio.Event()
                    old_request = asyncio.ensure_future(self.ex._update_balances())
                    await self.let_the_tracker_finish()

                    self.exchange.balances["USDT"] = ("899.85", "100.15")
                    self.set_order_status("Active", "0")
                    if found_by == "stream":
                        await self.receive(self.report("Active", "0"))
                    else:
                        await self.ex._update_orders()
                        await self.let_the_tracker_finish()
                    self.assertEqual("EX-1", order.exchange_order_id)

                    if comes_last:
                        await self.look()
                        self.assert_available("899.85")
                    self.assertFalse(old_request.done())
                    event.set()
                    await old_request
                    self.assert_held_back()

                    if not comes_last:
                        # Nobody can say from when the balance in a message is.
                        entry = {"ticker": "USDT", "available": "1000", "held": "0"}
                        await self.receive({"method": "balanceUpdate", "params": entry})
                        self.assert_held_back()
                        await self.look()
                        self.assert_available("899.85")
                    self.assertEqual({}, self.ex._creation_holds)

    async def test_a_failed_balance_request_does_not_end_it(self):
        order = await self.create_unknown()
        await self.receive(self.report("Active", "0"))
        self.assertEqual("EX-1", order.exchange_order_id)
        get = self.ex._api_get
        self.ex._api_get = AsyncMock(side_effect=http_error(500, path=CONSTANTS.USER_BALANCES_PATH_URL))
        await self.ex._update_all_balances()
        await self.receive({"method": "balanceUpdate", "params": {"ticker": "USDT", "available": "1000", "held": "0"}})
        self.assert_held_back()

        self.ex._api_get = get
        self.exchange.balances["USDT"] = ("899.85", "100.15")
        await self.ex._update_all_balances()
        self.assert_available("899.85")
        self.assertEqual({}, self.ex._creation_holds)

    async def test_it_ends_with_the_order(self):
        await self.create_unknown()
        await self.look()
        await self.look(after=300)
        await self.look(after=150)
        self.assert_kept()
        self.assert_held_back()

        await self.look(after=150)
        self.assert_failed_once()
        self.assert_available("1000")
        self.assertEqual({}, self.ex._creation_holds)

    async def test_it_is_not_counted_twice_when_the_order_is_found(self):
        for found_by in ("poll", "stream"):
            with self.subTest(found_by=found_by):
                self.start_over()
                order = await self.create_unknown()
                await self.look()
                self.assert_held_back()

                self.exchange.balances["USDT"] = ("899.85", "100.15")  # the order has arrived
                self.set_order_status("Active", "0")
                if found_by == "stream":
                    # The balance comes first. Until the order is named, nobody can tell that it has the hold.
                    entry = {"ticker": "USDT", "available": "899.85", "held": "100.15"}
                    await self.receive({"method": "balanceUpdate", "params": entry})
                    self.ex._poll_notifier.clear()
                    await self.receive(self.report("Active", "0"))
                    self.assertTrue(self.ex._poll_notifier.is_set())

                # It is too early for the next bulk poll, so the balance is asked for before the order is found.
                await self.look(after=5)
                self.assertEqual("EX-1", order.exchange_order_id)
                self.assert_available("899.85")

    async def test_two_ladders_use_one_balance(self):
        # Both orders have an unknown outcome. The exchange has only the first one.
        first = await self.create_unknown()
        second = await self.create_unknown(client_id="c-2")
        await self.look()
        self.assert_available("799.7")

        self.exchange.balances["USDT"] = ("899.85", "100.15")
        self.set_order_status("Active", "0")
        await self.look(after=120)
        self.assertEqual(("EX-1", UNKNOWN), (first.exchange_order_id, second.exchange_order_id))
        self.assertEqual(["c-2"], list(self.ex._creation_holds))
        self.assert_available("799.7")

        await self.look(after=180)
        await self.look(after=150)
        self.assert_available("799.7")
        await self.look(after=150)
        self.assert_failed_once("c-2")
        self.assertIn("c-1", self.ex.in_flight_orders)
        self.assert_available("899.85")

    async def test_it_outlives_a_restart(self):
        # The state is one of a build that does not save the hold. The fork took an empty id as it came.
        for exchange_id in (UNKNOWN, None, ""):
            with self.subTest(exchange_id=exchange_id):
                self.start_over()
                self.track(exchange_id=exchange_id, amount="10")
                states = self.ex.tracking_states
                self.assertNotIn(HOLD_KEY, states["c-1"])
                self.start_connector(states)
                await self.look()
                self.assert_held_back()

                # The order is live after all.
                self.set_order_status("Active", "0")
                self.exchange.balances["USDT"] = ("899.85", "100.15")
                await self.look(after=120)
                self.assertEqual("EX-1", self.ex.in_flight_orders["c-1"].exchange_order_id)
                self.assertEqual({}, self.ex._creation_holds)
                self.assert_available("899.85")

    async def test_a_sale_holds_the_base_asset(self):
        self.exchange.balances["XMR"] = ("50", "0")
        await self.look()
        await self.create_unknown(trade_type=TradeType.SELL)
        self.assert_available("40", "XMR")

        await self.look(after=120)
        self.assert_available("40", "XMR")
        self.assert_available("1000")

    async def test_an_order_that_the_exchange_has_confirmed_gets_none(self):
        await self.create({"id": "EX-1", "createdAt": 1})
        self.ex._pre_adjusted_assets.clear()
        self.set_order_status("Active", "0")
        self.exchange.balances["USDT"] = ("899.85", "100.15")
        await self.look()
        self.assert_available("899.85")


class TestAnUnknownCreation(_UnknownOrdersTestCase):
    """What becomes of an order whose creation has timed out."""

    async def test_it_is_live(self):
        order = await self.create(asyncio.TimeoutError())
        self.set_order_status("Active", "0")

        await self.look()

        self.assert_kept()
        self.assertEqual("EX-1", order.exchange_order_id)
        self.assertEqual(["c-1"], self.exchange.order_requests)
        self.assertEqual(1, len(self.exchange.creations))

    async def test_it_is_live_and_fills_before_it_is_found(self):
        order = await self.create(asyncio.TimeoutError())
        self.exchange.trades += [self.row("t-1", quantity="4"), self.row("t-2", quantity="6", fee="0.07", age=-5)]
        self.set_order_status("Filled", "10")

        await self.look(after=20)

        self.assert_recorded_once(["t-1", "t-2"])
        self.assertTrue(order.is_filled)
        self.assertEqual(Decimal("10"), self.completed.event_log[0].base_asset_amount)
        self.assertEqual([], self.failed.event_log)
        self.assertEqual(1, len(self.exchange.creations))
        # Each fill has the time of its own trade, not the one of the order, of the request or of the last change.
        self.assertAlmostEqual(self.now - 20, order.order_fills["t-1"].fill_timestamp, places=2)
        fill = order.order_fills["t-2"]
        self.assertAlmostEqual(self.now - 15, fill.fill_timestamp, places=2)
        self.assertEqual([("USDT", Decimal("0.07"))], [(fee.token, fee.amount) for fee in fill.fee.flat_fees])

    async def test_it_never_arrived(self):
        await self.create(asyncio.TimeoutError())
        await self.look()
        await self.look(after=100, times=2)
        await self.look(after=99)
        self.assertEqual(0, self.misses())  # none of these is five minutes after the creation

        await self.assert_it_ends_after_three_misses(first_after=1)
        self.assertEqual({"status": "active", "limit": CONSTANTS.ACCOUNT_ORDERS_LIMIT}, self.exchange.list_requests[0])
        self.assertEqual({"c-1"}, set(self.exchange.order_requests))
        self.assertEqual(1, len(self.exchange.creations))

    async def test_it_is_not_found_at_first_and_found_later(self):
        order = await self.create(asyncio.TimeoutError())
        await self.look()
        await self.look(after=300)
        await self.look(after=150)
        self.assertEqual(2, self.misses())
        self.set_order_status("Active", "0")
        await self.look(after=150)
        self.assert_kept()
        self.assertEqual("EX-1", order.exchange_order_id)
        self.assertEqual(0, self.misses())

        # What was not found before that counts no more.
        self.exchange.orders.clear()
        await self.assert_it_ends_after_three_misses()

    async def test_a_restart_does_not_forget_it(self):
        await self.create(asyncio.TimeoutError())
        await self.look()
        await self.look(after=300)
        await self.look(after=150)

        self.start_connector(self.ex.tracking_states)
        order = self.ex.in_flight_orders["c-1"]
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        await self.look(after=150)
        self.assert_kept()
        self.assertEqual(1, self.misses())

        self.exchange.trades.append(self.row("t-1", quantity="4"))
        self.set_order_status("Active", "4")
        await self.look(after=150)
        self.assert_kept()
        self.assertEqual("EX-1", order.exchange_order_id)
        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.exchange.creations))

    async def test_a_restart_before_its_creation_was_answered(self):
        self.track(exchange_id=None, amount="10")
        self.start_connector(self.ex.tracking_states)
        self.assertIsNone(self.ex.in_flight_orders["c-1"].exchange_order_id)

        await self.look()
        self.assertEqual(0, self.misses())
        await self.assert_it_ends_after_three_misses(first_after=300)

    async def test_the_creation_is_still_waiting_for_its_answer(self):
        # An order that the exchange has confirmed can be missing from now on. One of unknown outcome gets five minutes.
        for answer, exchange_id, misses in (
                ({"id": "EX-1", "createdAt": 1}, "EX-1", 3), (asyncio.TimeoutError(), UNKNOWN, 0)):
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
                self.assertEqual(misses, self.misses())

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
        self.assertEqual({}, self.ex._creation_holds)

    async def test_it_has_ended_before_its_creation_is_answered(self):
        for state, answer, available in (
                (OrderState.CANCELED, aiohttp.ServerDisconnectedError(), "1000"),
                (OrderState.CANCELED, {"id": "EX-1", "createdAt": 1}, "1000"),
                (OrderState.FILLED, aiohttp.ServerDisconnectedError(), "899.98"),  # it has cost 100 and the fee of 0.02
                (OrderState.FILLED, {"id": "EX-1", "createdAt": 1}, "899.98")):
            with self.subTest(state=state, answer=answer):
                self.start_over()
                pending = asyncio.get_running_loop().create_future()
                creation = asyncio.ensure_future(self.create(pending))
                await self.let_the_tracker_finish()
                if state == OrderState.CANCELED:
                    self.exchange.cancel_answer = {"success": True, "id": "EX-1"}
                    self.set_order_status("Cancelled", "0")
                    self.assertEqual("c-1", await self.ex._execute_cancel(PAIR, "c-1"))
                    self.assertEqual(["c-1"], self.exchange.cancels)
                    await self.let_the_tracker_finish()
                else:
                    await self.receive(self.report("Filled", "10", trade_id="t-1", quantity="10"))
                self.assertNotIn("c-1", self.ex.in_flight_orders)

                if isinstance(answer, Exception):
                    pending.set_exception(answer)
                else:
                    pending.set_result(answer)
                order = await creation

                self.assertEqual(state, order.current_state)
                self.assertEqual("EX-1", order.exchange_order_id)
                self.assertNotIn("c-1", self.ex.in_flight_orders)
                self.assertEqual(1, len(self.created.event_log))
                self.assertEqual(1, len(self.cancelled.event_log) + len(self.completed.event_log))
                self.assertEqual([], self.failed.event_log)
                self.assertEqual(Decimal(available), self.ex._account_available_balances["USDT"])
                self.assertEqual({}, self.ex._creation_holds)

    async def test_a_cancel_overtakes_its_creation(self):
        # The exchange gets the cancel first and knows no such order. Then the creation arrives, and the order is live.
        order = await self.create(asyncio.TimeoutError())
        self.exchange.cancel_answer = http_error(400, error_answer(20002), path=CONSTANTS.CANCEL_ORDER_PATH_URL)
        self.assertIsNone(await self.ex._execute_cancel(PAIR, "c-1"))
        await self.look()
        self.assert_kept()

        self.set_order_status("Active", "0")
        await self.look(after=10)
        self.assert_kept()
        self.assertEqual("EX-1", order.exchange_order_id)

        self.exchange.cancel_answer = {"success": True, "id": "EX-1"}
        self.set_order_status("Cancelled", "0")
        self.assertEqual("c-1", await self.ex._execute_cancel(PAIR, "c-1"))
        await self.let_the_tracker_finish()
        self.assertEqual(["c-1", "EX-1"], self.exchange.cancels)
        self.assertEqual(1, len(self.cancelled.event_log))
        self.assertEqual([], self.failed.event_log)
        self.assertNotIn("c-1", self.ex.in_flight_orders)

    async def test_its_partial_fill_is_seen_again(self):
        order = await self.create(asyncio.TimeoutError())
        self.exchange.trades.append(self.row("t-1", quantity="4"))
        self.set_order_status("Active", "4")
        await self.look()  # it comes with the order
        self.advance(5)
        await self.receive(self.report("Active", "4", trade_id="t-1", quantity="4"))  # then as a report
        await self.look(after=120)  # and then in the trades of the account
        self.assert_recorded_once(["t-1"])
        self.assertEqual(Decimal("4"), order.executed_amount_base)
        self.assertAlmostEqual(NOW, order.order_fills["t-1"].fill_timestamp, places=2)

        self.start_connector(self.ex.tracking_states)
        await self.look(after=120)
        self.assertEqual([], self.recorded())
        order = self.ex.in_flight_orders["c-1"]
        self.assertEqual(Decimal("4"), order.executed_amount_base)
        self.assertAlmostEqual(NOW, order.order_fills["t-1"].fill_timestamp, places=2)

    async def test_its_fill_comes_as_a_report_first(self):
        order = await self.create(asyncio.TimeoutError())
        self.exchange.trades.append(self.row("t-1", quantity="4", age=-3))
        self.set_order_status("Active", "4")
        self.advance(5)
        await self.receive(self.report("Active", "4", trade_id="t-1", quantity="4"))
        for _ in range(2):  # then it comes with the order and in the trades of the account
            # `updatedAt` of the report is the time of the fill, see upgrade/NONKYC_CONTRACT.md about `tradeTime`.
            self.assertAlmostEqual(NOW + 5, order.order_fills["t-1"].fill_timestamp, places=2)
            self.assert_recorded_once(["t-1"])
            await self.look(after=120)

    async def test_the_recorder_has_it_before_it_is_sent(self):
        # The bot stops while the creation is not answered. Nothing but the database of the recorder is left then.
        self.create_database()
        self.start_recorder()
        self.ex._trading_fees = {"maker_fee": Decimal("0.001"), "taker_fee": Decimal("0.003")}
        creation = asyncio.ensure_future(self.create(asyncio.get_running_loop().create_future()))
        await self.let_the_tracker_finish()
        self.assertEqual(1, len(self.exchange.creations))
        self.assertEqual([], self.created.event_log)
        creation.cancel()
        await asyncio.gather(creation, return_exceptions=True)

        self.start_connector()
        del self.ex._update_balances  # here it is the real one
        self.ex._balance_recheck_in_progress = True
        self.start_recorder()
        self.recorder.restore_market_states("fills.yml", self.ex)
        order = self.ex.in_flight_orders["c-1"]
        await self.look()
        self.assert_kept()
        self.assertEqual(Decimal("899.7"), self.ex.get_available_balance("USDT"))

        self.set_order_status("Active", "0")
        await self.look(after=10)
        self.assert_kept()
        self.assertEqual("EX-1", order.exchange_order_id)
        self.assertEqual(1, len(self.exchange.creations))
        self.assertEqual(1, len(self.created.event_log))
        with self.sql.get_new_session() as session:
            row = session.query(Order).one()
            self.assertEqual(("c-1", "EX-1"), (row.id, row.exchange_order_id))

    async def test_it_is_sent_also_if_the_recorder_cannot_save_it(self):
        self.create_database()
        self.start_recorder()
        save_market_states = self.recorder.save_market_states

        def fail_before_the_creation(*args, **kwargs):
            if not self.exchange.creations:
                raise OperationalError("INSERT", {}, Exception("database is locked"))
            save_market_states(*args, **kwargs)

        with patch.object(self.recorder, "save_market_states", fail_before_the_creation), \
                self.assertLogs(self.ex.logger(), level="WARNING") as logs:
            order = await self.create({"id": "EX-1", "createdAt": 1})

        self.assertEqual(1, sum("could not be saved before it is sent" in line for line in logs.output))
        self.assertEqual(1, len(self.exchange.creations))
        self.assert_kept()
        self.assertEqual("EX-1", order.exchange_order_id)

    async def test_the_recorder_forgets_it_when_it_has_ended(self):
        # The state was saved before the order was sent, so whatever ends the order has to save it again. A restart
        # would bring the order back otherwise, as an open or as a lost one, and with it what it held.
        for end in ("refused", "not sent", "cancelled", "missing"):
            with self.subTest(end=end):
                self.start_over()
                self.create_database()
                self.start_recorder()
                creation = None
                if end == "refused":
                    await self.create(http_error(400, error_answer(20001)))
                elif end == "not sent":
                    await self.create(web_utils.RequestNotSentError("The order was not sent"))
                elif end == "cancelled":  # and the bot stops before the creation is answered
                    creation = asyncio.ensure_future(self.create(asyncio.get_running_loop().create_future()))
                    await self.let_the_tracker_finish()
                    self.exchange.cancel_answer = {"success": True, "id": "EX-1"}
                    self.set_order_status("Cancelled", "0")
                    self.assertEqual("c-1", await self.ex._execute_cancel(PAIR, "c-1"))
                    await self.let_the_tracker_finish()
                    self.assertEqual(1, len(self.cancelled.event_log))
                else:
                    await self.create(asyncio.TimeoutError())
                    await self.look()
                    await self.assert_it_ends_after_three_misses(first_after=300)
                self.assertEqual(0 if end == "cancelled" else 1, len(self.failed.event_log))

                self.start_connector()
                self.start_recorder()
                self.recorder.restore_market_states("fills.yml", self.ex)
                self.assertEqual({}, self.ex._order_tracker.all_updatable_orders)
                self.assertEqual({}, self.ex._creation_holds)
                if creation is not None:
                    creation.cancel()
                    await asyncio.gather(creation, return_exceptions=True)

    async def test_it_ends_also_if_the_recorder_cannot_save_that(self):
        self.create_database()
        self.start_recorder()
        save_market_states = self.recorder.save_market_states

        def fail_after_the_creation(*args, **kwargs):
            if self.exchange.creations:
                raise OperationalError("INSERT", {}, Exception("database is locked"))
            save_market_states(*args, **kwargs)

        with patch.object(self.recorder, "save_market_states", fail_after_the_creation), \
                self.assertLogs(self.ex.logger(), level="WARNING") as logs:
            await self.create(http_error(400, error_answer(20001)))

        self.assertEqual(1, sum("has ended, but that could not be saved" in line for line in logs.output))
        self.assert_failed_once()

    async def test_a_suspended_order_is_not_created_a_second_time(self):
        # The status puts the order back to the state it had before its creation was answered.
        order = await self.create({"id": "EX-1", "createdAt": 1})
        await self.receive(self.report("Suspended", "0"))
        self.assertEqual(OrderState.PENDING_CREATE, order.current_state)

        await self.receive(self.report("Suspended", "4", trade_id="t-1", quantity="4"), self.report("Cancelled", "4"))

        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.cancelled.event_log))
        self.assertEqual(1, len(self.created.event_log))


class TestTheRecordOfAnUnknownCreation(_UnknownOrdersTestCase):
    """The exchange can name an order before its creation is answered, or after a restart in between. The recorder has
    to know the order before its first fill and before its end. The database checks every reference here, which the one
    of the bot does not do, so the fill of an order that it does not have is refused."""

    def start_over(self):
        super().start_over()
        self.create_database()
        with self.sql.get_new_session() as session:
            session.execute(sql_text("PRAGMA foreign_keys = ON"))
        with self.sql.get_new_session() as session:
            self.assertEqual(1, session.execute(sql_text("PRAGMA foreign_keys")).scalar())
        self.start_recorder()

    def restart(self):
        """Nothing but the database is left of the bot."""
        self.start_connector()
        self.start_recorder()
        self.recorder.restore_market_states("fills.yml", self.ex)

    def assert_record(self, *events, trade_ids=()):
        """The recorder has the only order with these events, in this order, and with these trades."""
        with self.sql.get_new_session() as session:
            order = session.query(Order).one()
            self.assertEqual(("c-1", "EX-1", events[-1]), (order.id, order.exchange_order_id, order.last_status))
            self.assertEqual(list(events), [row.status for row in session.query(OrderStatus).order_by(OrderStatus.id)])
            self.assertEqual([("c-1", trade_id) for trade_id in trade_ids],
                             [(fill.order_id, fill.exchange_trade_id) for fill in session.query(TradeFill)])

    async def test_it_has_ended_when_it_is_found_after_a_restart(self):
        for status, executed, end in (
                ("Cancelled", "4", "OrderCancelled"), ("Cancelled", "0", "OrderCancelled"),
                ("Rejected", "4", "OrderFailure"), ("Rejected", "0", "OrderFailure"),
                ("Filled", "10", "BuyOrderCompleted")):
            with self.subTest(status=status, executed=executed):
                self.start_over()
                creation = asyncio.ensure_future(self.create(asyncio.get_running_loop().create_future()))
                await self.let_the_tracker_finish()
                self.assertEqual(1, len(self.exchange.creations))
                creation.cancel()
                await asyncio.gather(creation, return_exceptions=True)
                self.restart()
                self.assertIn("c-1", self.ex.in_flight_orders)

                trade_ids = [] if executed == "0" else ["t-1"]
                self.exchange.trades += [self.row(trade_id, quantity=executed) for trade_id in trade_ids]
                self.set_order_status(status, executed)
                await self.look()

                self.assertNotIn("c-1", self.ex.in_flight_orders)
                self.assertEqual(1, len(self.created.event_log))
                self.assert_record("BuyOrderCreated", *(["OrderFilled"] * len(trade_ids)), end, trade_ids=trade_ids)

                self.restart()
                self.assertEqual({}, self.ex._order_tracker.all_updatable_orders)
                await self.look(after=120)
                self.assert_record("BuyOrderCreated", *(["OrderFilled"] * len(trade_ids)), end, trade_ids=trade_ids)

    async def test_it_fills_before_its_creation_is_answered(self):
        for source in ("stream", "poll"):
            for answer in ({"id": "EX-1", "createdAt": 1}, asyncio.TimeoutError()):
                with self.subTest(source=source, answer=answer):
                    self.start_over()
                    pending = asyncio.get_running_loop().create_future()
                    creation = asyncio.ensure_future(self.create(pending))
                    await self.let_the_tracker_finish()
                    if source == "stream":
                        await self.receive(self.report("Active", "4", trade_id="t-1", quantity="4"))
                    else:
                        self.exchange.trades.append(self.row("t-1", quantity="4"))
                        self.set_order_status("Active", "4")
                        await self.look()
                    self.assert_record("BuyOrderCreated", "OrderFilled", trade_ids=["t-1"])

                    if isinstance(answer, Exception):
                        pending.set_exception(answer)
                    else:
                        pending.set_result(answer)
                    await creation
                    self.assert_kept()
                    self.assertEqual(1, len(self.created.event_log))
                    self.assert_record("BuyOrderCreated", "OrderFilled", trade_ids=["t-1"])

    async def test_the_placeholder_for_an_unknown_id_is_not_recorded(self):
        # HB-8.1: the recorder has a constant of its own for it, because it does not import the connector.
        self.assertEqual(UNKNOWN, MarketsRecorder._UNKNOWN_EXCHANGE_ORDER_ID)
        order = await self.create(asyncio.TimeoutError())
        self.assertEqual(UNKNOWN, order.exchange_order_id)
        with self.sql.get_new_session() as session:
            self.assertIsNone(session.query(Order).one().exchange_order_id)
            self.assertIsNone(session.query(OrderStatus).one().exchange_order_id)
        self.assertNotIn(UNKNOWN, self.ex._exchange_order_ids)

        self.exchange.trades.append(self.row("t-1", quantity="4"))
        self.set_order_status("Cancelled", "4")
        await self.look()

        self.assert_record("BuyOrderCreated", "OrderFilled", "OrderCancelled", trade_ids=["t-1"])
        self.assertEqual("c-1", self.ex._exchange_order_ids["EX-1"])

    async def test_the_event_log_does_not_have_the_placeholder_as_an_id(self):
        # HB-8.1: the connector writes this event itself, when the creation is answered.
        for answer, exchange_id in (({}, None), ({"createdAt": 1}, None), ({"id": "EX-1", "createdAt": 1}, "EX-1")):
            with self.subTest(answer=answer):
                self.start_over()
                with patch("hummingbot.logger.structured_event_logger.get_structured_logger") as get_logger:
                    order = await self.create(answer)
                self.assertEqual([exchange_id], [
                    call.kwargs["exchange_order_id"] for call in get_logger.return_value.emit.call_args_list
                    if call.args[0] == "order_submit_requested"])
                self.assertEqual(exchange_id or UNKNOWN, order.exchange_order_id)

    async def test_a_suspended_order_is_not_created_a_second_time_after_a_restart(self):
        await self.create({"id": "EX-1", "createdAt": 1})
        await self.receive(self.report("Suspended", "0"))
        self.start_connector(self.ex.tracking_states)
        self.start_recorder()
        self.assertEqual(OrderState.PENDING_CREATE, self.ex.in_flight_orders["c-1"].current_state)

        self.exchange.trades.append(self.row("t-1", quantity="4"))
        self.set_order_status("Cancelled", "4")
        await self.look(after=120)

        self.assertEqual([], self.created.event_log)
        self.assertEqual(1, len(self.cancelled.event_log))
        self.assert_record("BuyOrderCreated", "OrderFilled", "OrderCancelled", trade_ids=["t-1"])


class TestOrderNotFound(_UnknownOrdersTestCase):
    """What becomes of an order of which the exchange says "Order not found"."""

    async def test_neither_many_misses_nor_a_long_time_is_enough(self):
        self.track(amount="10")
        await self.look(after=300)
        await self.look(after=5, times=20)
        self.assertEqual(21, self.misses())
        self.assert_kept()

        self.start_over()
        self.track(amount="10")
        await self.look(after=300)
        await self.look(after=1000)
        self.assertEqual(2, self.misses())
        self.assert_kept()
        await self.look(after=5)
        self.assert_failed_once()

    async def test_no_miss_counts_in_the_first_five_minutes(self):
        self.track(amount="10")
        await self.look()
        await self.look(after=100, times=2)
        await self.look(after=99)
        self.assertEqual(0, self.misses())
        await self.assert_it_ends_after_three_misses(first_after=1)

    async def test_the_answer_can_have_http_200(self):
        self.track(amount="10")
        self.exchange.next_order_answers.append(error_answer(20002, "Order not found"))
        await self.look(after=300)
        self.assertEqual(1, self.misses())

    async def test_only_misses_in_a_row_count(self):
        # In between, one request has an answer that says nothing about the order.
        for failure in ("order", "list"):
            for answer in (http_error(500, path="/ID"), http_error(400, error_answer(10001), path="/ID"),
                           http_error(429, error_answer(429), path="/ID"), asyncio.TimeoutError(),
                           error_answer(503), "text", {"id": "EX-1"}):
                with self.subTest(failure=failure, answer=answer):
                    self.start_over()
                    self.track(amount="10")
                    await self.look(after=300)
                    await self.look(after=150)
                    self.assertEqual(2, self.misses())

                    if failure == "order":
                        self.exchange.next_order_answers.append(answer)
                    else:
                        self.exchange.list_answer = answer
                    await self.look(after=150)
                    self.assertEqual(0, self.misses())
                    self.assert_kept()

                    self.exchange.list_answer = None
                    await self.assert_it_ends_after_three_misses()

    async def test_a_message_between_two_misses_starts_the_count_over(self):
        # It counts also if it says nothing new: the order can be open under the same exchange id before.
        for source in ("report", "active orders", "list of orders", "cancel"):
            for is_open in (False, True):
                with self.subTest(source=source, is_open=is_open):
                    self.start_over()
                    order = self.track(amount="10")
                    if is_open:
                        await self.receive(self.report("Active", "0"))
                    self.assertEqual(OrderState.OPEN if is_open else OrderState.PENDING_CREATE, order.current_state)
                    await self.look(after=300)
                    await self.look(after=150)
                    self.assertEqual(2, self.misses())

                    if source == "report":
                        await self.receive(self.report("Active", "0"))
                    elif source == "active orders":
                        await self.receive({"method": "activeOrders", "result": [self.entry()]})
                    elif source == "list of orders":
                        self.exchange.active_orders = [self.entry()]
                        await self.ex._reconcile_active_orders_after_reconnect()
                        self.exchange.active_orders = []
                    else:
                        self.exchange.cancel_answer = {"success": True, "id": "EX-1"}
                        self.assertIsNone(await self.ex._execute_cancel(PAIR, "c-1"))
                    self.assertEqual(0, self.misses())
                    await self.assert_it_ends_after_three_misses()

    async def test_a_message_that_cannot_be_used_starts_the_count_over_too(self):
        # One of the two ids is enough, whatever else is wrong with the message.
        report = self.report("Active", "0")["params"]
        without_market = {key: value for key, value in self.entry().items() if key != "symbol"}
        for name, message in (
                ("report without exchange id", {"method": "report", "params": {**report, "id": None}}),
                ("report without client id", {"method": "report", "params": {**report, "userProvidedId": None}}),
                ("report of another market", {"method": "report", "params": {**report, "symbol": "DASH/USDT"}}),
                ("report without status", {"method": "report", "params": {**report, "status": None}}),
                ("list with a damaged entry", {"method": "activeOrders", "result": [None, self.entry()]}),
                ("list without client id", {"method": "activeOrders", "result": [self.entry(client_id=None)]}),
                ("list without exchange id", {"method": "activeOrders", "result": [self.entry(exchange_id=None)]}),
                ("list without market", {"method": "activeOrders", "params": [without_market]})):
            with self.subTest(name=name):
                self.start_over()
                self.ex._sleep = AsyncMock()  # the listener makes a pause after an error
                self.ex._set_trading_pair_symbol_map(bidict({SYMBOL: PAIR, "DASH/USDT": "DASH-USDT"}))
                self.track(amount="10")
                await self.look(after=300)
                await self.look(after=150)
                self.assertEqual(2, self.misses())

                await self.receive(message)

                self.assertEqual(0, self.misses())
                await self.assert_it_ends_after_three_misses()

    async def test_the_text_of_an_error_hides_no_answer(self):
        # An error that mentioned the time had the request sent again at once. Only the second answer was seen then, and
        # a miss after an error counted as the next one in a row.
        for text in ("Server time error", "Invalid nonce", "Your timestamp is too old", "Check your clock"):
            for error in (http_error(500, text, path="/ID"), http_error(400, error_answer(10001, text), path="/ID"),
                          http_error(401, text, path="/ID")):
                with self.subTest(error=error):
                    self.start_over()
                    self.ask_through_the_real_request()
                    self.track(amount="10")
                    await self.look(after=300)
                    await self.look(after=150)
                    self.assertEqual(2, self.misses())

                    self.exchange.order_requests.clear()
                    self.exchange.next_order_answers.append(error)
                    await self.look(after=150)

                    self.assertEqual(["EX-1"], self.exchange.order_requests)
                    self.assertEqual(0, self.misses())
                    self.assert_kept()
                    await self.assert_it_ends_after_three_misses()

                    # And it holds back no order.
                    creation = asyncio.ensure_future(self.create({"id": "EX-2", "createdAt": 1}, client_id="c-2"))
                    await self.let_the_tracker_finish()  # no timer is waited for here
                    self.assertEqual(1, len(self.exchange.creations))
                    await creation

    def ask_through_the_real_request(self):
        """What the connector reads goes through its own request method here, which looks at the errors, too."""
        async def execute_request(url, params, **kwargs):
            return await self.exchange.get(url[len(web_utils.private_rest_url("")):], params)

        del self.ex._api_get
        self.ex._update_time_synchronizer = AsyncMock()
        self.ex._web_assistants_factory = MagicMock()
        self.ex._web_assistants_factory.get_rest_assistant = AsyncMock(
            return_value=SimpleNamespace(execute_request=execute_request))

    async def test_a_message_during_the_last_request_starts_the_count_over(self):
        self.track(amount="10")
        await self.look(after=300)
        await self.look(after=150)
        self.assertEqual(2, self.misses())

        self.exchange.before_list_answer = lambda: self.receive(self.report("Active", "0"))
        await self.look(after=150)
        self.assert_kept()
        self.assertEqual(0, self.misses())

        self.exchange.before_list_answer = None
        await self.assert_it_ends_after_three_misses()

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

                await self.look(after=300)
                await self.look(after=150, times=5)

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
            await self.look(after=300)
            await self.look(after=150, times=9)
            self.assert_kept()
            self.assertEqual(0, self.misses())
            self.assertEqual({3}, {request["limit"] for request in self.exchange.list_requests})

            self.exchange.active_orders.pop()
            await self.assert_it_ends_after_three_misses()

    async def test_a_list_that_fails_or_cannot_be_read_does_not_count(self):
        list_entry = self.entry("c-other", "EX-other")
        for answer in (
                http_error(500, path=CONSTANTS.ACCOUNT_ORDERS_PATH_URL),
                asyncio.TimeoutError(),
                {},
                ["unreadable"],
                [{key: value for key, value in list_entry.items() if key != "id"}],
                [{key: value for key, value in list_entry.items() if key != "userProvidedId"}]):
            with self.subTest(answer=answer):
                self.start_over()
                self.track(amount="10")
                self.exchange.list_answer = answer
                await self.look(after=300)
                await self.look(after=150, times=5)
                self.assert_kept()
                self.assertEqual(0, self.misses())

                self.exchange.list_answer = None
                await self.assert_it_ends_after_three_misses()

    async def test_it_does_not_end_before_the_trades_of_the_account_were_read(self):
        # Without them nobody knows whether they show the order. They were read before the first miss, which is too early.
        for answer in (http_error(500, path=CONSTANTS.ACCOUNT_TRADES_PATH_URL), asyncio.TimeoutError(), {}):
            with self.subTest(answer=answer):
                self.start_over()
                self.track(amount="10")
                await self.look(after=300)
                self.exchange.trades_answer = answer
                await self.look(after=150, times=5)
                self.assert_kept()
                self.assertEqual(6, self.misses())

                self.exchange.trades_answer = None
                await self.look(after=150)
                self.assert_failed_once()

    async def test_the_trades_of_the_account_show_that_it_has_filled(self):
        order = self.track(amount="10")
        await self.look(after=300)
        self.exchange.trades += [self.row("t-1", quantity="4"), self.row("t-2", quantity="6")]

        await self.look(after=150)

        self.assert_recorded_once(["t-1", "t-2"])
        self.assertTrue(order.is_filled)
        self.assertEqual(1, len(self.completed.event_log))
        self.assertEqual([], self.failed.event_log)
        self.assertNotIn("c-1", self.ex.in_flight_orders)

    async def test_the_trades_of_others_are_not_taken_for_its_own(self):
        # Nobody can see in a row which client order id its order has. The orders of others are not asked for.
        await self.create(asyncio.TimeoutError())
        self.set_order_status("Filled", "3", client_id=None, exchange_id="EX-MANUAL")
        self.exchange.trades += [
            self.row("t-1", order_id="EX-MANUAL", quantity="3"), self.row("t-2", order_id="EX-SELL", side="Sell")]
        await self.look()
        await self.assert_it_ends_after_three_misses(first_after=300)
        self.assertEqual([], self.recorded())
        self.assertEqual({"c-1"}, set(self.exchange.order_requests))

    async def test_it_does_not_end_while_fills_are_missing(self):
        order = self.track(amount="10")
        await self.receive(self.report("Active", "5"))
        await self.look(after=300)
        await self.look(after=150, times=5)
        self.assert_kept()
        self.assertEqual(0, self.misses())

        self.exchange.trades.append(self.row("t-1", quantity="5"))
        await self.look(after=150)
        self.assert_recorded_once(["t-1"])

        # The trade proves that the order existed. What became of the rest is known only when the exchange says it.
        await self.look(after=150, times=5)
        self.assert_kept()
        self.assertEqual(0, self.misses())
        self.set_order_status("Cancelled", "5")
        await self.look(after=150)
        self.assertEqual(1, len(self.cancelled.event_log))
        self.assertEqual([], self.failed.event_log)
        self.assertNotIn("c-1", self.ex.in_flight_orders)
        self.assertEqual(Decimal("5"), order.executed_amount_base)
        self.assert_recorded_once(["t-1"])

    async def test_a_trade_that_cannot_be_recorded_shows_the_order_too(self):
        self.track(amount="10")
        await self.look(after=300)
        await self.look(after=150)
        self.assertEqual(2, self.misses())

        self.exchange.trades.append(self.row("t-1", quantity="10", fee=None))
        await self.look(after=150)
        self.assert_kept()
        self.assertEqual(1, self.misses())  # the count has started over with the status request after that

        self.exchange.trades[0]["fee"] = "0.02"
        await self.look(after=150)
        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.completed.event_log))

    async def test_a_trade_without_a_readable_id_shows_the_order_too(self):
        for changes in ({"id": None}, {"id": ""}, {"id": ["t-1"]}, {}):
            with self.subTest(changes=changes):
                self.start_over()
                self.track(amount="10")
                await self.look(after=300)
                await self.look(after=150)
                self.assertEqual(2, self.misses())

                trade = self.row("t-1", quantity="4")
                del trade["id"]
                self.exchange.trades.append({**trade, **changes})
                await self.look(after=150)
                self.assert_kept()
                self.assertEqual(1, self.misses())  # the count has started over with the status request after that

    async def test_a_trade_that_does_not_name_its_order_can_be_one_of_this_order(self):
        # So nobody can say that the trades of the account do not show the order.
        for changes in ({"orderid": None}, {"orderid": ""}, {"orderid": ["EX-1"]}, {}):
            with self.subTest(changes=changes):
                self.start_over()
                await self.create(asyncio.TimeoutError())
                await self.look(after=300)
                trade = self.row("t-1", quantity="4")
                del trade["orderid"]
                self.exchange.trades.append({**trade, **changes})
                await self.look(after=150, times=5)
                self.assert_kept()
                self.assertEqual(6, self.misses())

                self.exchange.trades.clear()
                await self.look(after=150)
                self.assert_failed_once()

    async def test_the_list_that_is_asked_for_one_order_shows_another_one(self):
        # Neither order is found. The list has the second one, but only when it is asked for because of the first.
        self.track(amount="10")
        self.track("c-2", "EX-2", amount="10")
        await self.look(after=300)
        await self.look(after=150)
        self.assertEqual((2, 2), (self.misses("c-1"), self.misses("c-2")))

        lists = deque([[self.entry("c-2", "EX-2")], []])

        async def next_list():
            self.exchange.active_orders = lists.popleft()

        self.exchange.before_list_answer = next_list
        await self.look(after=150)

        self.assertEqual(0, len(lists))
        self.assert_failed_once("c-1")
        self.assertIn("c-2", self.ex.in_flight_orders)
        self.assertEqual(1, self.misses("c-2"))  # its count has started over

    async def test_an_entry_of_that_list_that_cannot_be_read_shows_the_other_order_too(self):
        for field in ("id", "userProvidedId"):
            with self.subTest(field=field):
                self.start_over()
                self.track(amount="10")
                self.track("c-2", "EX-2", amount="10")
                await self.look(after=300)
                await self.look(after=150)
                self.assertEqual((2, 2), (self.misses("c-1"), self.misses("c-2")))

                entry = self.entry("c-2", "EX-2")
                del entry[field]
                lists = deque([[entry], []])

                async def next_list():
                    self.exchange.active_orders = lists.popleft()

                self.exchange.before_list_answer = next_list
                await self.look(after=150)

                self.assertEqual(0, len(lists))
                self.assertEqual([], self.failed.event_log)
                self.assertEqual((0, 1), (self.misses("c-1"), self.misses("c-2")))

    async def test_a_partial_fill_between_two_misses_keeps_it(self):
        order = self.track(amount="10")
        await self.look(after=300)
        await self.look(after=150)
        self.assertEqual(2, self.misses())

        self.exchange.trades.append(self.row("t-1"))
        for _ in range(6):
            await self.look(after=150)
            self.assert_recorded_once(["t-1"])
            self.assert_kept()
            self.assertEqual(0, self.misses())

        self.exchange.trades.append(self.row("t-2", quantity="9"))
        await self.look(after=150)
        self.assert_recorded_once(["t-1", "t-2"])
        self.assertTrue(order.is_filled)
        self.assertEqual(1, len(self.completed.event_log))
        self.assertEqual([], self.failed.event_log)

    async def lose(self, client_id="c-1"):
        for _ in range(self.ex._order_tracker.lost_order_count_limit + 1):
            await self.ex._order_tracker.process_order_not_found(client_id)
        self.assertIn(client_id, self.ex._order_tracker.lost_orders)

    async def look_for_the_lost_orders(self, after, times=1):
        for _ in range(times):
            self.advance(after)
            self.assertTrue(await self.poll())
            await self.ex._update_lost_orders_status()
            await self.let_the_tracker_finish()

    async def test_a_lost_order_needs_three_misses_too(self):
        self.track(amount="10")
        await self.lose()
        self.exchange.active_orders = [self.entry()]
        await self.look_for_the_lost_orders(after=300)
        await self.look_for_the_lost_orders(after=150, times=5)
        self.assertIn("c-1", self.ex._order_tracker.lost_orders)

        self.exchange.active_orders = []
        await self.look_for_the_lost_orders(after=150, times=2)
        self.assertEqual(2, self.misses())
        self.assertIn("c-1", self.ex._order_tracker.lost_orders)
        await self.look_for_the_lost_orders(after=150)
        self.assert_failed_once()

    async def test_a_cancel_that_does_not_find_the_order_ends_nothing(self):
        self.exchange.cancel_answer = http_error(
            400, error_answer(20002, "Active order not found for cancellation"), path=CONSTANTS.CANCEL_ORDER_PATH_URL)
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

    async def test_only_the_code_says_that_an_order_is_not_found(self):
        for error, is_not_found in (
                (order_not_found(), True),
                (http_error(400, error_answer("20002")), True),
                (http_error(400, "Order not found"), False),
                (http_error(400, error_answer(10001, "Order 20002 not found")), False),
                (http_error(500, "20002"), False),
                (asyncio.TimeoutError(), False)):
            with self.subTest(error=error):
                self.assertEqual(is_not_found, self.ex._is_order_not_found_during_status_update_error(error))
                self.assertEqual(is_not_found, self.ex._is_order_not_found_during_cancelation_error(error))
