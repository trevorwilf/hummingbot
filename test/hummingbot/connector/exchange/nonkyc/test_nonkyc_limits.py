"""HB-5.2c: the pauses that NonKYC asks for (upgrade/NONKYC_CONTRACT.md, "Limits").

After HTTP 429 the requests wait as long as `Retry-After` says. After code 1034 the API key is blocked: for five minutes
nothing is sent but cancellations, and one request per minute for the status of an order. A creation, the network check
and the request for the time of the exchange never wait: they are not sent in either pause.

HB-8.1: a creation that has waited for the rate limit is not sent if the user stream was lost meanwhile.
"""
import asyncio
import json
import unittest
from decimal import Decimal
from email.utils import formatdate
from functools import partial
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_fill_recovery import NOW, PAIR, SYMBOL
from test.hummingbot.connector.exchange.nonkyc.test_nonkyc_unknown_orders import (
    _UnknownOrdersTestCase,
    error_answer,
    http_error,
)
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
from aioresponses import aioresponses
from bidict import bidict

from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS, nonkyc_web_utils as web_utils
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.connector.time_synchronizer import TimeSynchronizer
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import MarketEvent
from hummingbot.core.network_iterator import NetworkStatus
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest

BALANCES = CONSTANTS.USER_BALANCES_PATH_URL
INFO = CONSTANTS.PING_PATH_URL
SERVER_TIME = CONSTANTS.SERVER_TIME_PATH_URL
TICKERS = CONSTANTS.TICKER_BOOK_PATH_URL
CREATE = CONSTANTS.CREATE_ORDER_PATH_URL
CANCEL = CONSTANTS.CANCEL_ORDER_PATH_URL
ONE_ORDER = CONSTANTS.ORDER_WITH_TRADES_PATH_URL


class TestReadingAnswers(unittest.TestCase):

    def test_the_code_of_an_error(self):
        for answer, code in (
                (error_answer(20002, "Order not found"), "20002"),
                (error_answer("1034"), "1034"),
                (json.dumps(error_answer(429)), "429"),
                (http_error(400, error_answer(20001)), "20001"),
                ({"code": 1034, "message": "Some text"}, "1034"),
                # No code that can be read. Texts are not searched for one.
                (error_answer(None), None), (error_answer(True), None), (error_answer([1034]), None),
                ({"error": {"message": "1034"}}, None), ({"error": "1034"}, None), ({"error": None}, None),
                ({"id": "1034", "status": "Active"}, None), ([error_answer(1034)], None), (None, None), (1034, None),
                ("1034", None), ("", None), ("<html>1034</html>", None),
                (http_error(400), None), (http_error(400, ""), None), (http_error(400, "code 1034"), None),
                (IOError("1034"), None), (asyncio.TimeoutError(), None)):
            with self.subTest(answer=answer):
                self.assertEqual(code, web_utils.read_error_code(answer))

    def test_the_time_to_wait(self):
        for value, seconds in (("30", 30), ("1.5", 1.5), ("0", 0), ("-5", 0), ("", 0), ("soon", 0), ("nan", 0),
                               ("inf", 0), ("Wed, 21 Oct 2015 07:28:00 GMT", 0)):
            with self.subTest(value=value):
                self.assertEqual(seconds, web_utils.read_retry_after({"Retry-After": value}))
        self.assertEqual(0, web_utils.read_retry_after({}))
        self.assertEqual(0, web_utils.read_retry_after(None))
        in_a_minute = web_utils.read_retry_after({"Retry-After": formatdate(time() + 60, usegmt=True)})
        self.assertAlmostEqual(60, in_a_minute, delta=5)


class TestRequestGate(IsolatedAsyncioWrapperTestCase):

    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.sleeps = []
        self.answers_while_waiting = []
        self.signed_at = []
        self.gate = web_utils.RequestGate(clock=lambda: self.now)

        async def sleep(seconds):
            self.sleeps.append(seconds)
            self.now += seconds
            if self.answers_while_waiting:
                await self.receive(**self.answers_while_waiting.pop(0))

        async def sign(request):
            self.signed_at.append(self.now)
            return request

        no_wait = patch.object(web_utils, "asyncio", SimpleNamespace(sleep=sleep))
        no_wait.start()
        self.addCleanup(no_wait.stop)
        self.time_synchronizer = TimeSynchronizer()
        self.time_synchronizer.add_time_offset_ms_sample(0)
        self.factory = web_utils.build_api_factory(
            time_synchronizer=self.time_synchronizer, auth=SimpleNamespace(rest_authenticate=sign),
            request_gate=self.gate)

    async def request(self, path=BALANCES):
        """Sends a request through the whole chain. The answer comes from aioresponses."""
        assistant = await self.factory.get_rest_assistant()
        return await assistant.execute_request(
            url=web_utils.private_rest_url(path), throttler_limit_id=path, is_auth_required=True)

    async def receive(self, status, answer="", retry_after=None):
        """Shows the gate an answer."""
        response = SimpleNamespace(
            status=status, headers={} if retry_after is None else {"Retry-After": retry_after},
            text=AsyncMock(return_value=answer if isinstance(answer, str) else json.dumps(answer)))
        self.assertIs(response, await self.gate.post_process(response))

    async def passes(self, path, is_auth_required=True):
        """Whether the gate lets a request through. It can wait before that."""
        request = RESTRequest(
            method=RESTMethod.GET, url="https://exchange.test", is_auth_required=is_auth_required,
            throttler_limit_id=path)
        try:
            self.assertIs(request, await self.gate.pre_process(request))
        except web_utils.RequestNotSentError:
            return False
        return True

    async def test_after_429_the_requests_wait_as_long_as_the_exchange_asks(self):
        url = web_utils.private_rest_url(BALANCES)
        with aioresponses() as mock_api, self.assertLogs(web_utils.__name__, level="WARNING") as logs:
            mock_api.get(url, status=429, headers={"Retry-After": "7"}, payload=error_answer(429))
            for _ in range(2):
                mock_api.get(url, payload=[{"asset": "USDT"}])

            with self.assertRaises(IOError) as raised:
                await self.request()
            # Whoever has sent the request can still read the answer.
            self.assertEqual("429", web_utils.read_error_code(raised.exception))
            self.assertEqual([], self.sleeps)

            self.now += 2
            self.assertEqual([{"asset": "USDT"}], await self.request())
            self.assertEqual([5], self.sleeps)
            self.assertEqual([1000, 1007], self.signed_at)  # a signature has its time, so it is made after the wait

            await self.request()
            self.assertEqual([5], self.sleeps)
        self.assertEqual(1, len(logs.output))

    async def test_without_a_time_to_wait_no_request_waits(self):
        for status, retry_after in ((429, None), (429, "0"), (429, "soon"), (503, "30"), (200, "30")):
            with self.subTest(status=status, retry_after=retry_after):
                await self.receive(status, retry_after=retry_after)
                self.assertTrue(await self.passes(BALANCES))
                self.assertTrue(await self.passes(CREATE))
                self.assertEqual([], self.sleeps)

    async def test_what_waits_after_429(self):
        await self.receive(429, retry_after="30")

        # The price of an order would be old after the wait, the clock would be measured wrong, and the network check
        # needs an answer soon.
        self.assertFalse(await self.passes(CREATE))
        for path in (INFO, SERVER_TIME):
            self.assertFalse(await self.passes(path, is_auth_required=False), path)
        self.assertEqual([], self.sleeps)

        self.assertTrue(await self.passes(CANCEL))
        self.assertEqual([30], self.sleeps)
        self.assertTrue(await self.passes(CREATE))
        for path in (INFO, SERVER_TIME, TICKERS):
            self.assertTrue(await self.passes(path, is_auth_required=False), path)
        self.assertEqual([30], self.sleeps)

        await self.receive(429, retry_after="10")
        self.assertTrue(await self.passes(TICKERS, is_auth_required=False))
        self.assertEqual([30, 10], self.sleeps)

    async def test_a_429_for_the_time_of_the_exchange_counts_too(self):
        # The request for the time has its own chain. The connector sends it in every polling cycle, and before its first
        # request.
        self.time_synchronizer.clear_time_offset_ms_samples()
        time_url = web_utils.public_rest_url(SERVER_TIME)
        with aioresponses() as mock_api:
            mock_api.get(time_url, status=429, headers={"Retry-After": "7"}, payload=error_answer(429))
            mock_api.get(web_utils.private_rest_url(BALANCES), payload=[])
            mock_api.get(time_url, payload={"serverTime": 1_790_000_000_000})

            with self.assertLogs(web_utils.__name__, level="WARNING") as logs:
                await self.request()
            self.assertEqual(1, len(logs.output))
            self.assertEqual([7], self.sleeps)

            await self.receive(429, retry_after="5")
            with self.assertRaises(web_utils.RequestNotSentError):
                await web_utils.get_current_server_time(request_gate=self.gate)
            self.now += 5
            self.assertEqual(1_790_000_000_000, await web_utils.get_current_server_time(request_gate=self.gate))
            self.assertEqual([7], self.sleeps)

    async def test_the_longest_wait_counts(self):
        await self.receive(429, retry_after="30")
        await self.receive(429, retry_after="10")
        self.assertTrue(await self.passes(BALANCES))
        self.assertEqual([30], self.sleeps)

        await self.receive(429, retry_after="10")
        self.answers_while_waiting.append({"status": 429, "retry_after": "20"})
        self.assertTrue(await self.passes(BALANCES))
        self.assertEqual([30, 10, 20], self.sleeps)

    async def test_the_key_is_blocked_after_code_1034(self):
        for status in (200, 400, 403, 429):
            for answer in (error_answer(1034), error_answer("1034")):
                with self.subTest(status=status, answer=answer):
                    self.now += 1000
                    self.assertFalse(self.gate.is_key_blocked)
                    with self.assertLogs(web_utils.__name__, level="ERROR") as logs:
                        await self.receive(status, answer)
                    self.assertEqual(1, len(logs.output))
                    self.assertEqual(300, self.gate.seconds_key_blocked)
        self.now += 1000
        for answer in (error_answer(1002, "1034"), {"id": "1034"}, [error_answer(1034)], "1034", "", "code 1034"):
            with self.subTest(answer=answer):
                await self.receive(400, answer)
                self.assertFalse(self.gate.is_key_blocked)

    async def test_what_is_sent_while_the_key_is_blocked(self):
        self.gate.block_key()

        for path in (BALANCES, CREATE, CONSTANTS.ACCOUNT_TRADES_PATH_URL, CONSTANTS.ACCOUNT_ORDERS_PATH_URL,
                     CONSTANTS.TRADING_FEES_PATH_URL):
            self.assertFalse(await self.passes(path), path)
        self.assertTrue(await self.passes(CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL))
        for path in (INFO, SERVER_TIME):
            self.assertFalse(await self.passes(path, is_auth_required=False), path)

        asked_at = []
        for second in range(0, 300, 5):
            self.now = 1000.0 + second
            self.assertTrue(await self.passes(CANCEL))
            self.assertFalse(await self.passes(BALANCES))
            for _ in range(2):
                if await self.passes(ONE_ORDER):
                    asked_at.append(second)
        self.assertEqual([60, 120, 180, 240], asked_at)

        self.now = 1300.0
        for path in (BALANCES, CREATE, ONE_ORDER, ONE_ORDER):
            self.assertTrue(await self.passes(path), path)
        for path in (INFO, SERVER_TIME, TICKERS):
            self.assertTrue(await self.passes(path, is_auth_required=False), path)
        self.assertEqual([], self.sleeps)

    async def test_only_a_creation_is_refused_while_the_connector_allows_no_new_order(self):
        is_creation_stopped = True
        self.gate = web_utils.RequestGate(clock=lambda: self.now, is_creation_stopped=lambda: is_creation_stopped)

        self.assertFalse(await self.passes(CREATE))
        for path in (CANCEL, CONSTANTS.CANCEL_ALL_ORDERS_PATH_URL, BALANCES, ONE_ORDER,
                     CONSTANTS.ACCOUNT_ORDERS_PATH_URL, CONSTANTS.ACCOUNT_TRADES_PATH_URL):
            self.assertTrue(await self.passes(path), path)
        for path in (INFO, SERVER_TIME, TICKERS):
            self.assertTrue(await self.passes(path, is_auth_required=False), path)

        is_creation_stopped = False
        self.assertTrue(await self.passes(CREATE))
        self.assertEqual([], self.sleeps)

    async def test_a_public_request_waits_until_the_key_is_free(self):
        self.gate.block_key()
        self.now += 100
        self.assertTrue(await self.passes(TICKERS, is_auth_required=False))
        self.assertEqual([200], self.sleeps)

        # While it waits, the answer to a cancellation starts the five minutes again.
        self.gate.block_key()
        self.answers_while_waiting.append({"status": 400, "answer": error_answer(1034)})
        self.assertTrue(await self.passes(TICKERS, is_auth_required=False))
        self.assertEqual([200, 300, 300], self.sleeps)

    async def test_every_code_1034_starts_the_five_minutes_again(self):
        self.gate.block_key()
        self.now += 60
        self.assertTrue(await self.passes(ONE_ORDER))
        self.now += 10
        await self.receive(400, error_answer(1034))  # the answer to a cancellation

        self.now += 40
        self.assertFalse(await self.passes(ONE_ORDER))
        self.now += 10
        self.assertTrue(await self.passes(ONE_ORDER))  # the request per minute does not wait longer for that
        self.now += 249
        self.assertFalse(await self.passes(BALANCES))
        self.now += 1
        self.assertTrue(await self.passes(BALANCES))

    def test_the_new_requests_leave_the_room_for_creations_alone(self):
        limits = {limit.limit_id: limit for limit in CONSTANTS.RATE_LIMITS}
        for path in (ONE_ORDER, CONSTANTS.TRADING_FEES_PATH_URL):
            pools = {pool.limit_id for pool in limits[path].linked_limits}
            self.assertEqual({CONSTANTS.REQUEST_WEIGHT, CONSTANTS.RAW_REQUESTS}, pools)


class TestTheConnector(_UnknownOrdersTestCase):
    """The requests of the connector pass its gate here before the fake exchange answers them."""

    def start_connector(self, saved_states=None):
        super().start_connector(saved_states)
        gate = self.ex._request_gate
        gate._clock = lambda: self.now
        self.sent = []

        async def send(answer, path_url, is_auth_required=False, limit_id=None, **kwargs):
            await gate.pre_process(RESTRequest(
                method=RESTMethod.GET, url=path_url, is_auth_required=is_auth_required,
                throttler_limit_id=limit_id or path_url))
            self.sent.append((self.now - NOW, path_url))
            return await answer(path_url, **kwargs)

        self.ex._api_get = partial(send, self.ex._api_get)
        self.ex._api_post = partial(send, self.ex._api_post)

    async def test_one_status_request_per_minute_while_the_key_is_blocked(self):
        for number in (1, 2):
            self.track(f"c-{number}", f"EX-{number}", amount="10")
            self.set_order_status("Active", "0", client_id=f"c-{number}", exchange_id=f"EX-{number}")
        self.ex._request_gate.block_key()

        for _ in range(30):
            await self.status_cycle()
            self.advance(10)

        # Nothing else is asked for, and the orders take turns.
        self.assertEqual([60, 120, 180, 240], [seconds for seconds, _ in self.sent])
        paths = [path for _, path in self.sent]
        self.assertEqual({f"{ONE_ORDER}/EX-1", f"{ONE_ORDER}/EX-2"}, set(paths[:2]))
        self.assertEqual(paths[:2], paths[2:])
        self.ex._update_balances.assert_not_awaited()

        self.sent.clear()
        await self.status_cycle()
        self.assertEqual({CONSTANTS.ACCOUNT_TRADES_PATH_URL, f"{ONE_ORDER}/EX-1", f"{ONE_ORDER}/EX-2"},
                         {path for _, path in self.sent})
        self.assertEqual(1, self.ex._update_balances.await_count)

    async def test_the_polling_loop_keeps_to_the_minute(self):
        # The stream has just brought a message, so the loop looks for something to do only every two minutes otherwise.
        self.track(amount="10")
        self.set_order_status("Active", "0")
        self.ex._user_stream_tracker = SimpleNamespace(last_recv_time=self.now + 3600)
        self.assertEqual(self.ex.LONG_POLL_INTERVAL, self.ex._get_poll_interval(self.now))
        self.ex.tick(self.now)
        self.ex._request_gate.block_key()

        polling = asyncio.ensure_future(self.ex._status_polling_loop())
        for _ in range(299):
            await self.let_the_tracker_finish()
            self.advance(1)
            self.ex.tick(self.now)
        await self.let_the_tracker_finish()
        polling.cancel()
        await asyncio.gather(polling, return_exceptions=True)

        self.assertEqual([(second, f"{ONE_ORDER}/EX-1") for second in (60, 120, 180, 240)], self.sent)
        self.advance(1)
        self.assertEqual(self.ex.LONG_POLL_INTERVAL, self.ex._get_poll_interval(self.now))

    async def test_the_status_request_finds_the_end_of_an_order(self):
        self.track(amount="10")
        self.set_order_status("Filled", "10")
        self.exchange.trades.append(self.row("t-1", quantity="10"))
        self.ex._request_gate.block_key()

        await self.look(after=60)

        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.completed.event_log))
        self.assertNotIn("c-1", self.ex.in_flight_orders)

    async def test_an_order_is_cancelled_while_the_key_is_blocked(self):
        order = self.track(amount="10")
        self.set_order_status("Cancelled", "0")
        self.exchange.cancel_answer = {"success": True, "id": "EX-1"}
        self.ex._request_gate.block_key()

        # The cancellation is sent. What became of the order is asked for when the next status request may be sent.
        self.assertFalse(await self.ex._place_cancel("c-1", order))
        self.assertEqual([(0, CANCEL)], self.sent)
        self.assertIn("c-1", self.ex.in_flight_orders)

        await self.look(after=60)
        self.assertEqual(1, len(self.cancelled.event_log))
        self.assertNotIn("c-1", self.ex.in_flight_orders)

    async def test_no_miss_counts_while_the_key_is_blocked(self):
        # The list of the active orders has to confirm a miss, and it is not asked for then.
        await self.create(asyncio.TimeoutError())
        self.advance(400)
        self.ex._request_gate.block_key()

        await self.look(after=60, times=4)

        self.assertEqual(["c-1"] * 4, self.exchange.order_requests)
        self.assertEqual([], self.exchange.list_requests)
        self.assertEqual(0, self.misses())
        self.assert_kept()

        await self.look(after=60)
        self.assertEqual(1, self.misses())

    async def test_a_creation_is_not_sent_in_a_pause(self):
        async def wait():
            await self.ex._request_gate.post_process(SimpleNamespace(
                status=429, headers={"Retry-After": "30"}, text=AsyncMock(return_value="")))

        async def block():
            self.ex._request_gate.block_key()

        for pause in (wait, block):
            with self.subTest(pause=pause.__name__):
                self.start_over()
                await pause()

                await self.create({"id": "EX-1", "createdAt": 1})

                # It has failed for certain, so nothing is held for it and nobody looks for it.
                self.assert_failed_once()
                self.assertEqual([], self.exchange.creations)
                self.assertEqual({}, self.ex._creation_holds)


class TestTheGateIsInPlace(IsolatedAsyncioWrapperTestCase):

    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.start_connector()

    def start_connector(self):
        self.ex = NonkycExchange(
            nonkyc_api_key="k", nonkyc_api_secret="s", trading_pairs=[PAIR], trading_required=False)
        self.ex._set_trading_pair_symbol_map(bidict({SYMBOL: PAIR}))
        self.ex._time_synchronizer.add_time_offset_ms_sample(0)
        self.ex._request_gate._clock = lambda: self.now

    @staticmethod
    def count_requests(mock_api):
        return sum(len(calls) for calls in mock_api.requests.values())

    async def test_a_pause_is_no_lost_connection(self):
        # The connector would be stopped otherwise. The exchange can be reached: it has just asked for the pause.
        url = web_utils.public_rest_url(INFO)
        with aioresponses() as mock_api:
            mock_api.get(url, status=429, headers={"Retry-After": "30"}, payload=error_answer(429))
            for _ in range(2):
                self.assertEqual(NetworkStatus.CONNECTED, await self.ex.check_network())
            self.assertEqual(1, self.count_requests(mock_api))

            self.now += 30
            self.ex._request_gate.block_key()
            self.assertEqual(NetworkStatus.CONNECTED, await self.ex.check_network())
            self.assertEqual(1, self.count_requests(mock_api))

            # Without a pause an error is an error.
            self.now += 300
            for status in (429, 500):
                mock_api.get(url, status=status)
                self.assertEqual(NetworkStatus.NOT_CONNECTED, await self.ex.check_network())
            mock_api.get(url, payload={})
            self.assertEqual(NetworkStatus.CONNECTED, await self.ex.check_network())
            self.assertEqual(4, self.count_requests(mock_api))

    async def test_the_polling_loop_does_not_ask_for_the_time_in_a_pause(self):
        url = web_utils.public_rest_url(SERVER_TIME)
        offsets = self.ex._time_synchronizer._time_offset_ms
        with aioresponses() as mock_api:
            mock_api.get(url, status=429, headers={"Retry-After": "30"}, payload=error_answer(429))
            for _ in range(2):
                await self.ex._update_time_synchronizer()
            self.assertEqual(1, self.count_requests(mock_api))

            self.now += 30
            self.ex._request_gate.block_key()
            await self.ex._update_time_synchronizer()
            self.assertEqual(1, self.count_requests(mock_api))
            self.assertEqual([0], list(offsets))  # the last known one stays

            self.now += 300
            mock_api.get(url, payload={"serverTime": 1_790_000_000_000})
            await self.ex._update_time_synchronizer()
            self.assertEqual(2, self.count_requests(mock_api))
            self.assertEqual(2, len(offsets))

    async def test_an_answer_with_code_1034_blocks_the_key_of_the_connector(self):
        ex = self.ex
        with aioresponses() as mock_api, self.assertLogs(web_utils.__name__, level="ERROR") as logs:
            mock_api.post(web_utils.private_rest_url(CREATE), status=400, payload=error_answer(1034))
            mock_api.post(web_utils.private_rest_url(CANCEL), payload={"success": True, "id": "EX-1"})

            with self.assertRaises(IOError) as raised:
                await ex._api_post(path_url=CREATE, data={"symbol": SYMBOL}, is_auth_required=True)
            self.assertFalse(ex._is_creation_outcome_unknown(raised.exception))
            with self.assertRaises(web_utils.RequestNotSentError):
                await ex._api_get(path_url=BALANCES, is_auth_required=True)
            answer = await ex._api_post(path_url=CANCEL, data={"id": "EX-1"}, is_auth_required=True)

        self.assertEqual({"success": True, "id": "EX-1"}, answer)
        self.assertEqual(1, len(logs.output))

    def prepare_a_creation(self):
        """Returns a creation of an order for 100 USDT, which is not sent before it is awaited."""
        self.start_connector()
        self.ex._set_current_timestamp(NOW)
        self.ex._trading_rules[PAIR] = TradingRule(
            PAIR, min_price_increment=Decimal("0.01"), min_base_amount_increment=Decimal("0.0001"))
        self.ex._account_available_balances["USDT"] = Decimal("1000")
        return self.ex._create_order(
            trade_type=TradeType.BUY, order_id="c-1", trading_pair=PAIR, amount=Decimal("10"),
            order_type=OrderType.LIMIT, price=Decimal("10"))

    async def test_a_creation_that_waits_for_the_rate_limit_while_the_stream_is_lost(self):
        # HB-8.1: new orders were still allowed when it began to wait. Other requests go on.
        creation = self.prepare_a_creation()
        ex = self.ex
        failed = EventLogger()
        ex.add_listener(MarketEvent.OrderFailure, failed)
        ex._is_network_stopped = True  # so the interruption itself asks for nothing
        with aioresponses() as mock_api:
            mock_api.post(web_utils.private_rest_url(CREATE), payload={"id": "EX-1", "createdAt": 1})
            mock_api.post(web_utils.private_rest_url(CANCEL), payload={"success": True, "id": "EX-2"})
            mock_api.get(web_utils.private_rest_url(BALANCES), payload=[])

            async with ex._throttler._lock:  # the throttler lets no request through
                requests = [asyncio.ensure_future(request) for request in (
                    creation, ex._api_post(path_url=CANCEL, data={"id": "EX-2"}, is_auth_required=True),
                    ex._api_get(path_url=BALANCES, is_auth_required=True))]
                await _UnknownOrdersTestCase.let_the_tracker_finish()
                self.assertIn("c-1", ex._creations_in_progress)
                self.assertLessEqual(ex._account_available_balances["USDT"], Decimal("900"))
                self.assertEqual(0, self.count_requests(mock_api))
                ex._settle_after_reconnect()
            await asyncio.gather(*requests)
            await _UnknownOrdersTestCase.let_the_tracker_finish()

            self.assertEqual({CANCEL, BALANCES}, {f"/{url.name}" for _, url in mock_api.requests})
        self.assertEqual(["c-1"], [event.order_id for event in failed.event_log])
        self.assertEqual(({}, {}, {}), (ex.in_flight_orders, ex._creations_in_progress, ex._creation_holds))
        self.assertEqual(Decimal("1000"), ex._account_available_balances["USDT"])
        self.assertEqual(1, ex._error_counters["order_reject_other"])

    async def assert_creation(self, is_refused, read_error=None, **answer):
        """Creates an order for 100 USDT. The exchange gives this answer, and its text cannot be read if there is a
        `read_error`."""
        creation = self.prepare_a_creation()
        text = aiohttp.ClientResponse.text if read_error is None else AsyncMock(side_effect=read_error)
        with aioresponses() as mock_api, patch.object(aiohttp.ClientResponse, "text", text):
            mock_api.post(web_utils.private_rest_url(CREATE), **answer)
            await creation
            await _UnknownOrdersTestCase.let_the_tracker_finish()
            self.assertEqual(1, self.count_requests(mock_api))
        available = self.ex._account_available_balances["USDT"]
        if is_refused:
            self.assertEqual({}, self.ex.in_flight_orders)
            self.assertEqual({}, self.ex._creation_holds)
            self.assertEqual(Decimal("1000"), available)
        else:
            self.assertEqual(self.ex.UNKNOWN_EXCHANGE_ORDER_ID, self.ex.in_flight_orders["c-1"].exchange_order_id)
            self.assertIn("c-1", self.ex._creation_holds)
            self.assertLessEqual(available, Decimal("900"))

    async def test_the_status_of_an_answer_counts_also_if_its_text_cannot_be_read(self):
        for read_error in (aiohttp.ClientPayloadError("Response payload is not completed"), asyncio.TimeoutError(),
                           UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")):
            for status, is_refused in ((401, True), (200, False), (400, False), (403, False), (500, False)):
                with self.subTest(read_error=read_error, status=status):
                    await self.assert_creation(is_refused, read_error, status=status, payload=error_answer(20001))

            with self.subTest(read_error=read_error, status=429):
                await self.assert_creation(False, read_error, status=429, headers={"Retry-After": "30"})
                self.assertEqual(30, self.ex._request_gate._seconds_paused)

    async def test_the_code_of_an_answer_counts_also_if_its_text_has_html(self):
        # RESTAssistant leaves out a text with HTML in it, and the code with the text.
        for status, code, is_refused in (
                (400, 20001, True), (400, "10001", True), (403, 403, True), (429, 429, True), (400, 1034, True),
                (400, 20002, False), (400, 99999, False), (500, 20001, False)):
            with self.subTest(status=status, code=code):
                await self.assert_creation(
                    is_refused, status=status, payload=error_answer(code, "<html><body>Some text</body></html>"))
                self.assertEqual(code == 1034, self.ex._request_gate.is_key_blocked)

        for status, is_refused in ((400, False), (401, True), (403, False), (502, False)):
            with self.subTest(status=status, page=True):
                await self.assert_creation(is_refused, status=status, body="<html><body>20001</body></html>")

    async def test_an_order_is_not_found_also_if_the_text_has_html(self):
        with aioresponses() as mock_api:
            mock_api.get(web_utils.private_rest_url(f"{ONE_ORDER}/EX-1"), status=400,
                         payload=error_answer(20002, "<html>Order not found</html>"))
            with self.assertRaises(IOError) as raised:
                await self.ex._api_get(path_url=f"{ONE_ORDER}/EX-1", is_auth_required=True, limit_id=ONE_ORDER)
        self.assertTrue(self.ex._is_order_not_found_during_status_update_error(raised.exception))
