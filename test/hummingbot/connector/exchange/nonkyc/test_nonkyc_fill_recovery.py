"""HB-5.1: recovering fills from the trade history of NonKYC.

The connector under test is the real one. Only its two request methods and its clock are replaced: `_FakeNonkyc` answers
/account/trades the way the operator observed it on 2026-12-24 (upgrade/NONKYC_CONTRACT.md): newest first, 80 rows
unless `limit` asks for more, never more than 500, `skip` by rows, `since` in milliseconds.
"""
import asyncio
import json
from collections import deque
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from unittest.mock import AsyncMock, MagicMock, patch

from bidict import bidict

from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utils import TradeFillOrderDetails
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import MarketEvent

PAIR = "XMR-USDT"
SYMBOL = "XMR/USDT"
NOW = 1_790_000_040.0  # a multiple of 120, so that a poll interval begins here
DAY = 86400
OVERLAP = CONSTANTS.ACCOUNT_TRADES_OVERLAP
STATE_KEY = NonkycExchange._PROCESSED_TRADE_IDS_STATE_KEY


class _FakeNonkyc:
    def __init__(self):
        self.trades = []
        self.orders = {}
        self.trade_requests = []
        self.order_requests = []
        self.next_answers = deque()  # an exception or an answer for the next trade requests; None is the normal answer
        self.before_answer = None  # called with the number of the trade request, before it is answered

    async def get(self, path_url, params=None, **kwargs):
        if path_url == CONSTANTS.ACCOUNT_TRADES_PATH_URL:
            return self._account_trades(dict(params))
        if path_url.startswith(f"{CONSTANTS.ORDER_INFO_PATH_URL}/"):
            self.order_requests.append(path_url.rsplit("/", 1)[1])
            order = self.orders.get(self.order_requests[-1])
            if order is None:
                raise IOError("HTTP status is 400. Error: {'code': 20002, 'description': 'Order not found'}")
            return dict(order)
        raise AssertionError(f"unexpected request {path_url}")

    def _account_trades(self, params):
        self.trade_requests.append(params)
        if self.before_answer is not None:
            self.before_answer(len(self.trade_requests))
        answer = self.next_answers.popleft() if self.next_answers else None
        if isinstance(answer, Exception):
            raise answer
        if answer is not None:
            return answer
        rows = sorted(self.trades, key=lambda row: row["timestamp"], reverse=True)
        rows = [row for row in rows if row["timestamp"] >= int(params.get("since", 0))]
        skip = int(params.get("skip", 0))
        return [dict(row) for row in rows[skip:skip + min(int(params.get("limit", 80)), 500)]]


class _FillRecoveryTestCase(IsolatedAsyncioWrapperTestCase):

    def setUp(self):
        super().setUp()
        # The tracker holds back the end of an order that its fills do not cover, and lets it pass after five seconds. A
        # test that is over before that cannot see an order that ends too early, so here it does not wait at all.
        no_wait = patch.object(ClientOrderTracker, "TRADE_FILLS_WAIT_TIMEOUT", 0)
        no_wait.start()
        self.addCleanup(no_wait.stop)
        self.now = NOW
        self.exchange = _FakeNonkyc()
        self.start_connector()

    def start_connector(self, saved_states=None):
        self.ex = NonkycExchange(
            nonkyc_api_key="k", nonkyc_api_secret="s", trading_pairs=[PAIR], trading_required=False)
        self.ex._set_trading_pair_symbol_map(bidict({SYMBOL: PAIR}))
        self.ex._trading_rules[PAIR] = TradingRule(PAIR, min_base_amount_increment=Decimal("0.0001"))
        self.ex._time_synchronizer = MagicMock()
        self.ex._time_synchronizer.time.side_effect = lambda: self.now
        self.ex._set_current_timestamp(self.now)
        self.ex._api_get = self.exchange.get
        self.ex._update_balances = AsyncMock()
        self.filled, self.completed, self.cancelled = EventLogger(), EventLogger(), EventLogger()
        self.ex.add_listener(MarketEvent.OrderFilled, self.filled)
        self.ex.add_listener(MarketEvent.BuyOrderCompleted, self.completed)
        self.ex.add_listener(MarketEvent.OrderCancelled, self.cancelled)
        if saved_states is not None:
            self.ex.restore_tracking_states(json.loads(json.dumps(saved_states)))

    def advance(self, seconds):
        self.now += seconds
        self.ex._set_current_timestamp(self.now)

    def track(self, client_id="c-1", exchange_id="EX-1", amount="1000"):
        self.ex.start_tracking_order(
            order_id=client_id, exchange_order_id=exchange_id, trading_pair=PAIR, order_type=OrderType.LIMIT,
            trade_type=TradeType.BUY, price=Decimal("10"), amount=Decimal(amount))
        return self.ex.in_flight_orders[client_id]

    def row(self, trade_id, order_id="EX-1", age=0.0, quantity="1", **changes):
        row = {
            "id": trade_id, "orderid": order_id, "market": {"id": "m-1", "symbol": SYMBOL}, "side": "Buy",
            "triggeredBy": "sell", "price": "10", "quantity": quantity, "fee": "0.02",
            "timestamp": int((self.now - age) * 1e3), "alternateFeeAsset": None, "alternateFee": None,
        }
        row.update(changes)
        return row

    def add_trades(self, count, prefix="t", **kwargs):
        rows = [self.row(f"{prefix}-{i}", age=i * 0.1, **kwargs) for i in range(count)]
        self.exchange.trades.extend(rows)
        return {row["id"] for row in rows}

    def set_order_status(self, status, executed, client_id="c-1", exchange_id="EX-1"):
        answer = {
            "id": exchange_id, "userProvidedId": client_id, "symbol": SYMBOL, "side": "buy", "status": status,
            "quantity": "10", "price": "10", "executedQuantity": executed, "isActive": status == "Active",
            "updatedAt": int(self.now * 1e3),
        }
        self.exchange.orders[exchange_id] = self.exchange.orders[client_id] = answer

    async def poll(self):
        return await self.ex._update_order_fills_from_trades()

    async def status_cycle(self):
        await self.ex._status_polling_loop_fetch_updates()
        await self.let_the_tracker_finish()

    @staticmethod
    async def let_the_tracker_finish():
        """The tracker processes an order update in a task of its own. It waits for no timer here (see setUp), so a few
        rounds of the event loop are enough."""
        for _ in range(50):
            await asyncio.sleep(0)

    async def receive(self, *messages):
        async def events():
            for message in messages:
                yield message

        with patch.object(self.ex, "_iter_user_event_queue", events):
            await self.ex._user_stream_event_listener()
        await self.let_the_tracker_finish()

    def report(self, status, executed, trade_id=None, quantity="1", client_id="c-1", exchange_id="EX-1"):
        params = {
            "id": exchange_id, "userProvidedId": client_id, "symbol": SYMBOL, "side": "buy", "status": status,
            "quantity": "10", "price": "10", "executedQuantity": executed, "reportType": "canceled",
            "updatedAt": int(self.now * 1e3),
        }
        if trade_id is not None:
            params.update({"reportType": "trade", "tradeId": trade_id, "tradeQuantity": quantity, "tradePrice": "10",
                           "tradeFee": "0.02", "triggeredBy": "sell"})
        return {"method": "report", "params": params}

    def recorded(self):
        return [event.exchange_trade_id for event in self.filled.event_log]

    def assert_recorded_once(self, trade_ids):
        self.assertEqual(sorted(trade_ids), sorted(self.recorded()))


class TestPaging(_FillRecoveryTestCase):

    async def test_81_trades_in_one_interval(self):
        # One more than a page has when no limit is sent.
        order = self.track()
        self.assertTrue(await self.poll())
        self.advance(120)
        trade_ids = self.add_trades(81)

        self.assertTrue(await self.poll())

        self.assert_recorded_once(trade_ids)
        self.assertEqual(Decimal("81"), order.executed_amount_base)
        self.assertEqual(2, len(self.exchange.trade_requests))

    async def test_501_trades_in_one_interval(self):
        self.track()
        await self.poll()
        self.advance(120)
        trade_ids = self.add_trades(501)

        self.assertTrue(await self.poll())

        self.assert_recorded_once(trade_ids)
        first, second = self.exchange.trade_requests[1:]
        self.assertEqual((500, None), (first["limit"], first.get("skip")))
        self.assertEqual((500, 500), (second["limit"], second["skip"]))
        self.assertEqual(first["since"], second["since"])

    async def test_a_trade_that_arrives_while_paging(self):
        self.track()
        await self.poll()
        self.advance(120)
        trade_ids = self.add_trades(501)

        def push_the_rows_down(request_number):
            if request_number == 3:  # the second page of the second poll
                self.exchange.trades.append(self.row("new", age=-1))

        self.exchange.before_answer = push_the_rows_down
        self.assertTrue(await self.poll())
        self.assert_recorded_once(trade_ids)

        self.advance(120)
        self.assertTrue(await self.poll())
        self.assert_recorded_once(trade_ids | {"new"})

    async def test_the_page_bound_continues_in_the_next_cycle(self):
        self.track()
        trade_ids = self.add_trades(8)
        with patch.object(CONSTANTS, "ACCOUNT_TRADES_PAGE_LIMIT", 3), \
                patch.object(CONSTANTS, "ACCOUNT_TRADES_MAX_PAGES_PER_CYCLE", 2):
            self.assertFalse(await self.poll())
            self.assertEqual(6, len(self.recorded()))
            self.assertEqual(0, self.ex._last_trades_poll_nonkyc_timestamp)

            self.advance(5)
            self.exchange.trades.append(self.row("new"))
            self.assertTrue(await self.poll())

        self.assertEqual([None, 3, 6, 9], [request.get("skip") for request in self.exchange.trade_requests])
        self.assert_recorded_once(trade_ids)
        # The watermark is the start of the walk and not its end, so the new trade is not skipped.
        self.assertEqual(NOW, self.ex._last_trades_poll_nonkyc_timestamp)
        self.advance(120)
        self.assertTrue(await self.poll())
        self.assert_recorded_once(trade_ids | {"new"})

    def requested_skips(self):
        """The `skip` of each trade request since the last call."""
        skips = [request.get("skip") for request in self.exchange.trade_requests]
        self.exchange.trade_requests.clear()
        return skips

    async def test_the_per_order_path_pages_and_continues(self):
        self.track()
        self.set_order_status("Active", "1")
        self.add_trades(7, prefix="other", order_id="EX-SOMEONE")
        self.exchange.trades.append(self.row("mine", age=30))
        with patch.object(CONSTANTS, "ACCOUNT_TRADES_PAGE_LIMIT", 3), \
                patch.object(CONSTANTS, "ACCOUNT_TRADES_MAX_PAGES_PER_CYCLE", 3):
            # The first request of each cycle is the one of the bulk poll. It fails.
            self.exchange.next_answers.append(IOError("boom"))
            await self.status_cycle()
            self.assertEqual([None, None, 3], self.requested_skips())
            self.assertEqual([], self.recorded())

            self.advance(10)
            self.exchange.next_answers.append(IOError("boom"))
            await self.status_cycle()
            self.assertEqual([None, 6], self.requested_skips())
        self.assert_recorded_once(["mine"])

    def track_three_orders_with_one_filled(self):
        """Fourteen trades, and the oldest one fills the first order. The others are open."""
        for number in (1, 2, 3):
            self.track(f"c-{number}", f"EX-{number}", amount="10")
            self.set_order_status("Active", "0", client_id=f"c-{number}", exchange_id=f"EX-{number}")
        self.set_order_status("Filled", "10")
        self.add_trades(13, prefix="other", order_id="EX-SOMEONE")
        self.exchange.trades.append(self.row("mine", age=30, quantity="10"))

    async def test_no_order_is_asked_for_alone_after_a_bulk_poll_at_the_page_bound(self):
        self.track_three_orders_with_one_filled()
        with patch.object(CONSTANTS, "ACCOUNT_TRADES_PAGE_LIMIT", 3), \
                patch.object(CONSTANTS, "ACCOUNT_TRADES_MAX_PAGES_PER_CYCLE", 2):
            for expected_skips in ([None, 3], [6, 9]):
                await self.status_cycle()
                self.assertEqual(expected_skips, self.requested_skips())
                # The status of every order is asked for all the same.
                self.assertEqual(["EX-1", "EX-2", "EX-3"], self.exchange.order_requests)
                self.assertIn("c-1", self.ex.in_flight_orders)
                self.exchange.order_requests.clear()
                self.advance(10)

            await self.status_cycle()
            self.assertEqual([12], self.requested_skips())
        self.assert_recorded_once(["mine"])
        self.assertEqual(1, len(self.completed.event_log))
        self.assertEqual(["c-2", "c-3"], list(self.ex.in_flight_orders))

    async def test_the_orders_share_the_pages_that_a_failed_bulk_poll_has_left(self):
        self.track_three_orders_with_one_filled()
        with patch.object(CONSTANTS, "ACCOUNT_TRADES_PAGE_LIMIT", 3), \
                patch.object(CONSTANTS, "ACCOUNT_TRADES_MAX_PAGES_PER_CYCLE", 4):
            self.exchange.next_answers.append(IOError("boom"))
            await self.status_cycle()
            self.assertEqual([None, None, 3, 6], self.requested_skips())
            self.assertEqual(["EX-1", "EX-2", "EX-3"], self.exchange.order_requests)
            self.assertIn("c-1", self.ex.in_flight_orders)

            self.advance(10)
            self.exchange.next_answers.append(IOError("boom"))
            await self.status_cycle()
            # The walk of the first order goes on and finds its trade. The second order gets what is left.
            self.assertEqual([None, 9, 12, None], self.requested_skips())
        self.assert_recorded_once(["mine"])
        self.assertEqual(1, len(self.completed.event_log))

    async def test_the_lost_orders_share_a_page_bound_of_their_own(self):
        self.track_three_orders_with_one_filled()
        for client_id in ("c-1", "c-2", "c-3"):
            for _ in range(self.ex._order_tracker.lost_order_count_limit + 1):
                await self.ex._order_tracker.process_order_not_found(client_id)
        self.assertEqual(3, len(self.ex._order_tracker.lost_orders))

        with patch.object(CONSTANTS, "ACCOUNT_TRADES_PAGE_LIMIT", 3), \
                patch.object(CONSTANTS, "ACCOUNT_TRADES_MAX_PAGES_PER_CYCLE", 4):
            await self.ex._update_lost_orders_status()
            await self.let_the_tracker_finish()
            self.assertEqual([None, 3, 6, 9], self.requested_skips())
            self.assertIn("c-1", self.ex._order_tracker.lost_orders)

            await self.ex._update_lost_orders_status()
            await self.let_the_tracker_finish()
            self.assertEqual(4, len(self.requested_skips()))
        self.assert_recorded_once(["mine"])
        self.assertNotIn("c-1", self.ex._order_tracker.lost_orders)

    async def test_the_minimum_interval_between_two_polls(self):
        self.track()
        await self.poll()
        self.advance(5)
        self.assertTrue(await self.poll())
        self.assertEqual(1, len(self.exchange.trade_requests))
        self.advance(5)
        await self.poll()
        self.assertEqual(2, len(self.exchange.trade_requests))

        # Without an open order the long interval counts.
        self.ex.stop_tracking_order("c-1")
        self.advance(20)
        await self.poll()
        self.assertEqual(2, len(self.exchange.trade_requests))
        self.advance(90)
        await self.poll()
        self.assertEqual(3, len(self.exchange.trade_requests))


class TestFailures(_FillRecoveryTestCase):

    async def _assert_nothing_is_lost(self, bad_answers, trade_count):
        """The failure happens twice, further apart than the overlap: the overlap alone would not repair it."""
        self.track()
        await self.poll()
        self.advance(120)
        trade_ids = self.add_trades(trade_count)
        for _ in range(2):
            self.exchange.next_answers.extend(bad_answers)
            self.assertFalse(await self.poll())
            self.assertEqual(NOW, self.ex._last_trades_poll_nonkyc_timestamp)
            self.advance(2 * OVERLAP)

        self.assertTrue(await self.poll())
        self.assert_recorded_once(trade_ids)

    async def test_a_failed_request(self):
        await self._assert_nothing_is_lost([IOError("boom")], trade_count=2)

    async def test_an_answer_that_is_not_a_list(self):
        await self._assert_nothing_is_lost([{"error": {"code": 500}}], trade_count=2)

    async def test_a_failed_second_page(self):
        await self._assert_nothing_is_lost([None, IOError("boom")], trade_count=501)

    async def test_a_failed_second_page_keeps_the_fills_of_the_first(self):
        self.track()
        self.add_trades(501)
        self.exchange.next_answers.extend([None, IOError("boom")])
        self.assertFalse(await self.poll())
        self.assertEqual(500, len(set(self.recorded())))

    async def test_malformed_rows_between_good_ones(self):
        order = self.track()
        no_quantity = self.row("bad-1", age=2)
        del no_quantity["quantity"]
        malformed = [
            None, "text", {}, no_quantity,
            self.row(None, age=2),
            self.row("bad-2", age=2, quantity="abc"),
            self.row("bad-3", age=2, quantity="NaN"),
            self.row("bad-4", age=2, price="0"),
            self.row("bad-5", age=2, fee=None),
            self.row("bad-6", age=2, timestamp="never"),
            self.row("bad-7", age=2, market={"symbol": "DASH/USDT"}),
            self.row("bad-8", age=2, fee=""),
        ]
        self.ex._set_trading_pair_symbol_map(bidict({SYMBOL: PAIR, "DASH/USDT": "DASH-USDT"}))
        page = [self.row("good-1", age=1), *malformed, self.row("good-2", age=3)]
        self.exchange.next_answers.append(page)

        with self.assertLogs(self.ex.logger(), level="WARNING") as logs:
            self.assertTrue(await self.poll())

        self.assert_recorded_once(["good-1", "good-2"])
        self.assertEqual(Decimal("2"), order.executed_amount_base)
        self.assertEqual(len(malformed), sum("set aside" in line for line in logs.output))
        self.assertEqual(NOW, self.ex._last_trades_poll_nonkyc_timestamp)

        # A row that comes in order later is still recorded.
        self.advance(120)
        self.exchange.trades = [self.row("bad-1", age=122)]
        await self.poll()
        self.assert_recorded_once(["good-1", "good-2", "bad-1"])

    async def test_the_per_order_path_survives_a_malformed_row(self):
        order = self.track()
        self.exchange.next_answers.append(
            [self.row("good-1"), None, self.row("bad", quantity="abc"), self.row("good-2")])
        updates = await self.ex._all_trade_updates_for_order(order)
        self.assertEqual(["good-1", "good-2"], [update.trade_id for update in updates])

    async def test_a_time_that_is_too_large_on_a_full_page(self):
        # A JSON number can be larger than any float. Only a full page is searched for the start of the wanted time.
        order = self.track()
        page = [self.row("good-1", age=1), self.row("bad", age=2, timestamp=10 ** 400), self.row("good-2", age=3)]
        with patch.object(CONSTANTS, "ACCOUNT_TRADES_PAGE_LIMIT", 3):
            self.exchange.next_answers.append(page)
            updates = await self.ex._all_trade_updates_for_order(order)
            self.assertEqual(["good-1", "good-2"], [update.trade_id for update in updates])

            self.exchange.next_answers.append(page)
            self.assertTrue(await self.poll())
        self.assert_recorded_once(["good-1", "good-2"])

    async def test_a_trade_of_another_market_in_the_request_for_one_order(self):
        # The order fills after the bulk request, so its status leads to a request for its own trades.
        self.ex._set_trading_pair_symbol_map(bidict({SYMBOL: PAIR, "DASH/USDT": "DASH-USDT"}))
        order = self.track(amount="10")
        self.set_order_status("Filled", "10")
        trade = self.row("t-1", quantity="10")
        self.exchange.next_answers.extend([[], [{**trade, "market": {"symbol": "DASH/USDT"}}]])
        await self.status_cycle()
        self.assertEqual(2, len(self.exchange.trade_requests))
        self.assertEqual([], self.recorded())
        self.assertTrue(order.is_open)
        self.assertEqual(0, len(self.completed.event_log))

        self.exchange.trades.append(trade)
        self.advance(120)
        await self.status_cycle()
        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.completed.event_log))

    async def test_a_quantity_that_exceeds_the_order(self):
        for path in ("bulk", "order", "stream"):
            with self.subTest(path=path):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                order = self.track(amount="10")
                await self.receive(self.report("Active", "4", trade_id="t-1", quantity="4"))
                if path == "bulk":
                    self.exchange.next_answers.append([self.row("t-2", quantity="100")])
                    self.assertTrue(await self.poll())
                elif path == "order":
                    self.exchange.next_answers.append([self.row("t-2", quantity="100")])
                    self.assertEqual([], await self.ex._all_trade_updates_for_order(order))
                else:
                    await self.receive(self.report("Active", "4", trade_id="t-2", quantity="100"))
                self.assertEqual(Decimal("4"), order.executed_amount_base)

                # Less than the quantity step of 0.0001 above the amount is no excess.
                self.exchange.trades = [self.row("t-1", quantity="4"), self.row("t-2", quantity="6.00001")]
                self.set_order_status("Filled", "10")
                self.advance(120)
                await self.status_cycle()
                self.assert_recorded_once(["t-1", "t-2"])
                self.assertEqual(1, len(self.completed.event_log))

    async def test_fills_that_are_read_together_do_not_exceed_the_order(self):
        order = self.track(amount="10")
        self.exchange.trades += [self.row("t-1", age=1, quantity="4"), self.row("t-2", age=2, quantity="6"),
                                 self.row("t-3", age=3, quantity="1")]
        updates = await self.ex._all_trade_updates_for_order(order)
        self.assertEqual(["t-1", "t-2"], [update.trade_id for update in updates])

    async def test_a_trade_the_order_already_has_is_no_excess(self):
        order = self.track(amount="10")
        self.exchange.trades.append(self.row("t-1", quantity="10"))
        await self.poll()
        self.ex._processed_trade_ids.clear()
        self.advance(120)
        await self.poll()
        await self.ex._update_orders_fills([order])
        self.assert_recorded_once(["t-1"])
        self.assertEqual(set(), self.ex._trade_rows_set_aside)

    async def test_a_market_buy_gives_no_bound(self):
        # The unit of its amount is not verified (upgrade/NONKYC_CONTRACT.md), so a real fill could look too large.
        order = self.track(amount="10")
        order.order_type = OrderType.MARKET
        self.exchange.trades.append(self.row("t-1", quantity="500"))
        await self.poll()
        self.assert_recorded_once(["t-1"])

    async def test_a_trade_report_without_a_fee_is_left_to_the_fill_poll(self):
        for fee in (None, "", "missing"):
            with self.subTest(fee=fee):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                order = self.track(amount="10")
                self.assertTrue(await self.poll())
                self.ex._poll_notifier.clear()
                message = self.report("Active", "4", trade_id="t-1", quantity="4")
                message["params"]["tradeFee"] = fee
                if fee == "missing":
                    del message["params"]["tradeFee"]
                await self.receive(message)
                self.assertEqual([], self.recorded())
                self.assertFalse(self.ex._is_trade_processed("t-1"))
                self.assertTrue(self.ex._poll_notifier.is_set())
                self.assertEqual("EX-1", order.exchange_order_id)

                self.exchange.trades.append(self.row("t-1", quantity="4", fee="0.08"))
                self.advance(120)
                self.assertTrue(await self.poll())
                self.assert_recorded_once(["t-1"])
                self.assertEqual(Decimal("0.08"), self.filled.event_log[0].trade_fee.flat_fees[0].amount)

    async def test_a_trade_report_with_a_fee_of_zero_is_recorded(self):
        for fee in ("0", 0):
            with self.subTest(fee=fee):
                self.start_connector()
                self.track()
                message = self.report("Active", "1", trade_id="t-1")
                message["params"]["tradeFee"] = fee
                await self.receive(message)
                self.assert_recorded_once(["t-1"])
                self.assertEqual(Decimal("0"), self.filled.event_log[0].trade_fee.flat_fees[0].amount)

    async def test_the_per_order_path_works_when_the_bulk_poll_failed(self):
        order = self.track()
        self.set_order_status("Active", "1")
        self.add_trades(1)
        self.exchange.next_answers.append(IOError("boom"))  # only the bulk request

        await self.status_cycle()

        self.assert_recorded_once(["t-0"])
        self.assertEqual(Decimal("1"), order.executed_amount_base)

    async def test_a_complete_bulk_poll_is_the_only_trade_request_of_a_cycle(self):
        self.track()
        self.track("c-2", "EX-2")
        self.set_order_status("Active", "0")
        self.set_order_status("Active", "0", client_id="c-2", exchange_id="EX-2")
        await self.status_cycle()
        self.assertEqual(1, len(self.exchange.trade_requests))


class TestDuplicates(_FillRecoveryTestCase):

    async def test_the_same_trades_delivered_again(self):
        order = self.track()
        trade_ids = self.add_trades(3)
        await self.receive(self.report("Active", "1", trade_id="t-0"))
        for _ in range(3):
            self.assertTrue(await self.poll())
            await self.ex._update_orders_fills([order])
            self.advance(120)
        self.assert_recorded_once(trade_ids)
        self.assertEqual(Decimal("3"), order.executed_amount_base)

    async def test_a_fill_of_the_stream_is_not_recovered_again_after_a_restart(self):
        # The order has finished, and the recorder hands only its newest fills back to the connector.
        self.track(amount="10")
        self.exchange.trades.append(self.row("t-0"))
        await self.receive(self.report("Active", "1", trade_id="t-0"))
        states = self.ex.tracking_states
        states.pop("c-1")

        self.start_connector(states)
        self.ex._exchange_order_ids["EX-1"] = "c-1"
        self.assertTrue(await self.poll())
        self.assertEqual([], self.recorded())

    async def test_a_fill_recovered_for_its_order_alone_is_not_recovered_again_after_a_restart(self):
        # The bulk request fails, so the status poll finds the fill and the order finishes. The tracker has forgotten the
        # order when the next bulk poll reads the trade.
        self.track(amount="10")
        self.exchange.trades.append(self.row("t-0", quantity="10"))
        self.set_order_status("Filled", "10")
        self.exchange.next_answers.append(IOError("boom"))
        await self.status_cycle()
        self.assertEqual({}, self.ex.in_flight_orders)
        self.ex._order_tracker._cached_orders.clear()

        # The recorder tells the connector about each order and each fill that it has stored.
        self.ex.add_exchange_order_ids_from_market_recorder({"EX-1": "c-1"})
        self.ex.add_trade_fills_from_market_recorder({TradeFillOrderDetails(self.ex.display_name, "t-0", PAIR)})
        self.advance(120)
        self.assertTrue(await self.poll())
        self.assert_recorded_once(["t-0"])

        # After the restart the fill is no longer among the newest ones that the recorder hands back.
        self.start_connector(self.ex.tracking_states)
        self.ex.add_exchange_order_ids_from_market_recorder({"EX-1": "c-1"})
        self.assertTrue(await self.poll())
        self.assertEqual([], self.recorded())


class TestWatermark(_FillRecoveryTestCase):

    async def test_it_waits_for_an_order_whose_exchange_id_is_not_known(self):
        for exchange_id in (None, NonkycExchange.UNKNOWN_EXCHANGE_ORDER_ID):
            with self.subTest(exchange_id=exchange_id):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                order = self.track(exchange_id=exchange_id)
                self.advance(10)
                self.exchange.trades.append(self.row("early", age=5))
                self.assertTrue(await self.poll())
                self.advance(2 * OVERLAP)
                self.assertTrue(await self.poll())
                self.assertEqual([], self.recorded())

                order.update_exchange_order_id("EX-1")
                self.advance(120)
                self.assertTrue(await self.poll())
                self.assert_recorded_once(["early"])
                self.assertIn("early", order.order_fills)

    async def test_an_order_that_gets_its_exchange_id_while_paging(self):
        order = self.track(exchange_id=None)
        self.exchange.trades.append(self.row("early"))

        def confirm_the_order(_):
            order.update_exchange_order_id("EX-1")
            self.ex._exchange_order_ids["EX-1"] = "c-1"  # as the recorder does

        self.exchange.before_answer = confirm_the_order
        await self.poll()
        self.assert_recorded_once(["early"])
        self.assertEqual(Decimal("1"), order.executed_amount_base)

    async def test_an_order_that_the_tracker_forgets_while_paging(self):
        self.track()
        self.ex._exchange_order_ids["EX-1"] = "c-1"
        self.exchange.trades.append(self.row("late"))

        def forget_the_order(_):
            self.ex.stop_tracking_order("c-1")
            self.ex._order_tracker._cached_orders.clear()

        self.exchange.before_answer = forget_the_order
        await self.poll()
        self.assert_recorded_once(["late"])
        event = self.filled.event_log[0]
        self.assertEqual(("c-1", PAIR, TradeType.BUY), (event.order_id, event.trading_pair, event.trade_type))
        self.assertEqual("EX-1", event.exchange_order_id)
        self.assertEqual(self.exchange.trades[0]["timestamp"] * 1e-3, event.timestamp)

    async def test_a_trade_of_someone_else_is_left_alone(self):
        self.track()
        self.exchange.trades.append(self.row("foreign", order_id="EX-SOMEONE"))
        self.assertTrue(await self.poll())
        self.assertEqual([], self.recorded())


class TestRestart(_FillRecoveryTestCase):

    def requested_start(self):
        return self.exchange.trade_requests[-1]["since"] / 1e3

    async def test_a_restart_after_five_days(self):
        self.track(amount="10")
        self.assertTrue(await self.poll())
        states = self.ex.tracking_states

        self.advance(3600)
        self.exchange.trades += [self.row("t-1", quantity="4"), self.row("t-2", quantity="5")]
        self.advance(4 * DAY)
        self.exchange.trades.append(self.row("t-3"))
        self.add_trades(700, prefix="other", order_id="EX-SOMEONE")
        self.advance(DAY - 3600)
        self.set_order_status("Filled", "10")

        self.start_connector(states)
        await self.status_cycle()

        self.assert_recorded_once(["t-1", "t-2", "t-3"])
        self.assertEqual(1, len(self.completed.event_log))
        self.assertEqual(Decimal("10"), self.completed.event_log[0].base_asset_amount)
        self.assertEqual({}, self.ex.in_flight_orders)

    async def test_more_trades_than_the_saved_list_can_hold(self):
        # The look back of six days reads trades of finished orders that the list of processed trades has dropped, and
        # the recorder hands back only its newest fills. The saved watermark says that they were recorded.
        with patch.object(NonkycExchange, "_PROCESSED_TRADE_IDS_MAX", 3):
            self.track(amount="8")
            self.set_order_status("Filled", "8")
            trade_ids = self.add_trades(8)
            await self.status_cycle()
            self.assert_recorded_once(trade_ids)
            self.assertEqual({}, self.ex.in_flight_orders)
            self.advance(DAY)
            self.assertTrue(await self.poll())
            states = self.ex.tracking_states

            # Another order of the bot filled while it was down, and nothing but the recorder knows the order.
            self.advance(60)
            self.exchange.trades.append(self.row("late", order_id="EX-2"))
            self.advance(DAY)
            self.start_connector(states)
            self.ex.add_exchange_order_ids_from_market_recorder({"EX-1": "c-1", "EX-2": "c-2"})
            saved_trade_ids = set(self.ex._processed_trade_ids)
            self.assertEqual(3, len(saved_trade_ids))
            self.assertTrue(await self.poll())

        self.assertLess(self.requested_start(), NOW - DAY)
        self.assert_recorded_once(["late"])
        # The old trades have not pushed the newer ones out of the list.
        self.assertEqual(2, len(saved_trade_ids & set(self.ex._processed_trade_ids)))
        self.assertIn("late", self.ex._processed_trade_ids)

    async def test_the_oldest_unfinished_order_is_covered(self):
        self.track()
        states = self.ex.tracking_states  # no poll was complete, so there is no watermark
        self.advance(3600)
        self.exchange.trades.append(self.row("t-1"))
        self.advance(8 * DAY)
        self.start_connector(states)
        self.assertTrue(await self.poll())
        self.assert_recorded_once(["t-1"])
        self.assertLessEqual(self.requested_start(), NOW)

    async def test_an_older_watermark_is_covered(self):
        self.assertTrue(await self.poll())
        states = self.ex.tracking_states
        self.advance(8 * DAY)
        self.start_connector(states)
        await self.poll()
        self.assertEqual(NOW - OVERLAP, self.requested_start())

    async def test_a_recent_watermark_still_looks_back_six_days(self):
        await self.poll()
        states = self.ex.tracking_states
        self.advance(60)
        self.start_connector(states)
        await self.poll()
        self.assertEqual(self.now - 6 * DAY, self.requested_start())

    async def test_an_old_state_without_a_watermark(self):
        self.track()
        states = {**self.ex.tracking_states, STATE_KEY: ["a", "b"]}
        self.start_connector(states)
        self.assertIn("c-1", self.ex.in_flight_orders)
        self.assertEqual(["a", "b"], list(self.ex._processed_trade_ids))
        self.assertTrue(await self.poll())
        self.assertEqual(self.now - 6 * DAY, self.requested_start())

    async def test_an_unreadable_watermark(self):
        with self.assertLogs(self.ex.logger(), level="WARNING"):
            self.start_connector({STATE_KEY: ["fills-watermark:soon", "a"]})
        self.assertEqual(["a"], list(self.ex._processed_trade_ids))
        await self.poll()
        self.assertEqual(self.now - 6 * DAY, self.requested_start())

    async def test_the_build_of_today_can_read_the_saved_state(self):
        # That build takes its one reserved key out of the state, marks every entry of it as a processed trade, and
        # hands all other keys to the order tracker, which reads each of them as an order.
        self.track()
        await self.poll()
        self.ex._mark_trade_processed("a")
        states = json.loads(json.dumps(self.ex.tracking_states))
        self.assertIn(f"fills-watermark:{NOW}", states[STATE_KEY])

        trade_ids = states.pop(STATE_KEY)
        self.assertTrue(all(isinstance(trade_id, str) for trade_id in trade_ids))
        tracker = ClientOrderTracker(connector=self.ex)
        tracker.restore_tracking_states(states)
        self.assertEqual(["c-1"], list(tracker.active_orders))

        # What it saves again still loads here.
        self.start_connector({**states, STATE_KEY: trade_ids + ["b"]})
        self.assertEqual(NOW, self.ex._last_trades_poll_nonkyc_timestamp)
        self.assertEqual(["a", "b"], list(self.ex._processed_trade_ids))


class TestAnOrderIsNotFinishedWhileFillsAreMissing(_FillRecoveryTestCase):

    def assert_open(self, order):
        self.assertIn(order.client_order_id, self.ex.in_flight_orders)
        self.assertTrue(order.is_open)
        self.assertEqual([], list(self.completed.event_log) + list(self.cancelled.event_log))

    async def test_an_order_that_fills_after_the_bulk_request(self):
        order = self.track(amount="10")

        def fill_after_the_first_request(request_number):
            if request_number == 2:
                self.exchange.trades.append(self.row("t-1", quantity="10"))

        self.exchange.before_answer = fill_after_the_first_request
        self.set_order_status("Filled", "10")
        await self.status_cycle()
        self.assert_recorded_once(["t-1"])
        self.assertTrue(order.is_filled)
        self.assertEqual(Decimal("10"), self.completed.event_log[0].base_asset_amount)

    async def test_trades_that_are_listed_late(self):
        for status, executed, finished in (("Filled", "10", "completed"), ("Cancelled", "4", "cancelled")):
            with self.subTest(status=status):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                order = self.track(amount="10")
                self.set_order_status(status, executed)
                for _ in range(5):  # more often than the tracker accepts a missing order
                    await self.status_cycle()
                    self.assert_open(order)
                    self.advance(120)

                self.exchange.trades.append(self.row("t-1", quantity=executed, age=600))
                await self.status_cycle()
                self.assert_recorded_once(["t-1"])
                self.assertEqual(Decimal(executed), order.executed_amount_base)
                self.assertEqual(1, len(getattr(self, finished).event_log))
                self.assertNotIn("c-1", self.ex.in_flight_orders)

    async def test_a_malformed_trade_keeps_its_order_open(self):
        order = self.track(amount="10")
        self.exchange.trades.append(self.row("t-1", quantity="4"))
        self.exchange.trades.append(self.row("t-2", quantity="abc"))
        self.set_order_status("Filled", "10")
        await self.status_cycle()
        self.assert_open(order)
        self.assertEqual(Decimal("4"), order.executed_amount_base)

        # Later than the overlap: the trades of the order are asked for since its creation.
        self.advance(3 * OVERLAP)
        await self.status_cycle()
        self.exchange.trades[1]["quantity"] = "6"
        self.advance(120)
        await self.status_cycle()
        self.assert_recorded_once(["t-1", "t-2"])
        self.assertEqual(1, len(self.completed.event_log))

    async def test_a_cancel_report_of_the_stream_after_a_lost_trade_report(self):
        order = self.track(amount="10")
        self.assertTrue(await self.poll())
        await self.receive(self.report("Active", "1", trade_id="t-1"))
        self.exchange.trades += [self.row("t-1"), self.row("t-2", quantity="2")]
        self.ex._poll_notifier.clear()

        await self.receive(self.report("Cancelled", "3"))
        self.assert_open(order)
        self.assertTrue(self.ex._poll_notifier.is_set())

        self.set_order_status("Cancelled", "3")
        await self.status_cycle()
        self.assert_recorded_once(["t-1", "t-2"])
        self.assertEqual(1, len(self.cancelled.event_log))
        self.assertNotIn("c-1", self.ex.in_flight_orders)

    async def test_reports_that_all_carry_the_final_state(self):
        order = self.track(amount="10")
        await self.receive(self.report("Filled", "10", trade_id="t-1", quantity="4"),
                           self.report("Filled", "10", trade_id="t-2", quantity="5"))
        self.assert_open(order)
        self.assertEqual(OrderState.PARTIALLY_FILLED, order.current_state)
        await self.receive(self.report("Filled", "10", trade_id="t-3", quantity="1"))
        self.assertEqual(1, len(self.completed.event_log))
        self.assertEqual(Decimal("10"), self.completed.event_log[0].base_asset_amount)

    async def test_the_answer_to_a_cancel(self):
        self.ex._api_post = AsyncMock(return_value={"id": "EX-1", "executedQuantity": "2"})
        order = self.track(amount="10")
        self.assertIsNone(await self.ex._execute_cancel(PAIR, "c-1"))
        await self.let_the_tracker_finish()
        self.assert_open(order)

        self.exchange.trades.append(self.row("t-1", quantity="2"))
        self.assertEqual("c-1", await self.ex._execute_cancel(PAIR, "c-1"))
        await self.let_the_tracker_finish()
        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.cancelled.event_log))

    async def test_an_end_that_does_not_repeat_what_was_executed(self):
        # The trade report of two units is lost. The next one says that three were executed, and what ends the order
        # does not say how much.
        for ending in ("answer to a cancel", "stream"):
            with self.subTest(ending=ending):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                self.ex._api_post = AsyncMock(return_value={"id": "EX-1"})
                last_report = self.report("Cancelled", None)
                del last_report["params"]["executedQuantity"]

                async def end_the_order():
                    if ending == "stream":
                        await self.receive(last_report)
                    else:
                        await self.ex._execute_cancel(PAIR, "c-1")
                        await self.let_the_tracker_finish()

                order = self.track(amount="10")
                self.assertTrue(await self.poll())
                await self.receive(self.report("Active", "3", trade_id="t-2"))
                await end_the_order()
                self.assert_open(order)

                self.exchange.trades += [self.row("t-1", quantity="2"), self.row("t-2")]
                self.advance(120)
                self.assertTrue(await self.poll())
                await end_the_order()
                self.assert_recorded_once(["t-1", "t-2"])
                self.assertEqual(1, len(self.cancelled.event_log))
                self.assertNotIn("c-1", self.ex.in_flight_orders)

    async def test_a_reported_quantity_above_the_order_is_not_remembered(self):
        self.ex._api_post = AsyncMock(return_value={"id": "EX-1"})
        self.track(amount="10")
        await self.receive(self.report("Active", "1000"))
        self.assertEqual("c-1", await self.ex._execute_cancel(PAIR, "c-1"))

    async def test_a_cancel_without_missing_fills_asks_for_no_trades(self):
        for answer in ({"id": "EX-1"}, {"id": "EX-1", "executedQuantity": "0"}):
            with self.subTest(answer=answer):
                self.start_connector()
                self.ex._api_post = AsyncMock(return_value=answer)
                self.track()
                self.assertEqual("c-1", await self.ex._execute_cancel(PAIR, "c-1"))
        self.assertEqual([], self.exchange.trade_requests)

    async def test_a_lost_order_is_kept_until_its_fills_are_recorded(self):
        for exchange_id in ("EX-1", None):
            with self.subTest(exchange_id=exchange_id):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                self.track(exchange_id=exchange_id, amount="10")
                for _ in range(self.ex._order_tracker.lost_order_count_limit + 1):
                    await self.ex._order_tracker.process_order_not_found("c-1")
                self.set_order_status("Filled", "10")
                await self.ex._update_lost_orders_status()
                await self.let_the_tracker_finish()
                self.assertIn("c-1", self.ex._order_tracker.lost_orders)

                self.exchange.trades.append(self.row("t-1", quantity="10"))
                await self.ex._update_lost_orders_status()
                await self.let_the_tracker_finish()
                self.assert_recorded_once(["t-1"])
                self.assertNotIn("c-1", self.ex._order_tracker.lost_orders)

    async def test_which_difference_counts(self):
        # (executed according to the exchange, is a fill of 9 enough). The quantity step is 0.0001.
        for executed, finishes in (("9", True), ("9.00009", True), ("9.0001", False), (None, False), ("abc", False)):
            with self.subTest(executed=executed):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                self.track(amount="9.5")
                self.exchange.trades.append(self.row("t-1", quantity="9"))
                self.set_order_status("Filled", executed)
                await self.status_cycle()
                self.assertEqual(finishes, "c-1" not in self.ex.in_flight_orders)
