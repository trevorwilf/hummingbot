"""HB-5.1: recovering fills from the trade history of NonKYC. HB-5.2c: the trades of one order come with its status.

The connector under test is the real one. Only its two request methods and its clock are replaced: `_FakeNonkyc` answers
/account/trades the way the operator observed it on 2026-12-24 (upgrade/NONKYC_CONTRACT.md): newest first, 80 rows
unless `limit` asks for more, never more than 500, `skip` by rows, `since` in milliseconds. For /getorderwithtrades it
has the same trades, all of them and in the form of that endpoint.
"""
import asyncio
import json
from collections import deque
from decimal import Decimal
from test.isolated_asyncio_wrapper_test_case import IsolatedAsyncioWrapperTestCase
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bidict import bidict
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from hummingbot.client.config.client_config_map import MarketDataCollectionConfigMap
from hummingbot.connector.client_order_tracker import ClientOrderTracker
from hummingbot.connector.exchange.nonkyc import nonkyc_constants as CONSTANTS
from hummingbot.connector.exchange.nonkyc.nonkyc_exchange import NonkycExchange
from hummingbot.connector.markets_recorder import MarketsRecorder
from hummingbot.connector.trading_rule import TradingRule
from hummingbot.connector.utils import TradeFillOrderDetails
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.core.data_type.in_flight_order import OrderState
from hummingbot.core.event.event_logger import EventLogger
from hummingbot.core.event.events import MarketEvent
from hummingbot.model import HummingbotBase
from hummingbot.model.trade_fill import TradeFill

PAIR = "XMR-USDT"
SYMBOL = "XMR/USDT"
NOW = 1_790_000_040.0  # a multiple of 120, so that a poll interval begins here
DAY = 86400
OVERLAP = CONSTANTS.ACCOUNT_TRADES_OVERLAP
STATE_KEY = NonkycExchange._PROCESSED_TRADE_IDS_STATE_KEY


def order_not_found():
    """What RESTAssistant raises when the exchange does not find an order."""
    answer = json.dumps({"error": {"code": 20002, "message": "Order not found"}})
    return IOError(f"Error executing request GET https://exchange.test/api/v2/getorderwithtrades/ID. "
                   f"HTTP status is 400. Error: {answer}")


class _FakeNonkyc:
    def __init__(self):
        self.trades = []
        self.orders = {}
        self.active_orders = []
        self.trade_requests = []
        self.order_requests = []
        self.next_answers = deque()  # an exception or an answer for the next trade requests; None is the normal answer
        self.next_order_answers = deque()  # the same for the next requests for one order
        self.before_answer = None  # called with the number of the trade request, before it is answered; can be async
        self.before_order_answer = None  # the same for a request for one order, without a number

    async def get(self, path_url, params=None, **kwargs):
        if path_url == CONSTANTS.ACCOUNT_TRADES_PATH_URL:
            return await self._account_trades(dict(params))
        if path_url == CONSTANTS.ACCOUNT_ORDERS_PATH_URL:
            return [dict(order) for order in self.active_orders]
        if path_url.startswith(f"{CONSTANTS.ORDER_WITH_TRADES_PATH_URL}/"):
            return await self._order_with_trades(path_url.rsplit("/", 1)[1])
        raise AssertionError(f"unexpected request {path_url}")

    async def _order_with_trades(self, order_id):
        self.order_requests.append(order_id)
        if self.before_order_answer is not None:
            meanwhile = self.before_order_answer()
            if meanwhile is not None:
                await meanwhile
        answer = self.next_order_answers.popleft() if self.next_order_answers else None
        if isinstance(answer, Exception):
            raise answer
        if answer is not None:
            return answer
        if order_id not in self.orders:
            raise order_not_found()
        order = self.orders[order_id]
        return {**order, "trades": [self.trade_of_order(row) for row in self.trades if row["orderid"] == order["id"]]}

    @staticmethod
    def trade_of_order(row):
        """A row of /account/trades as /getorderwithtrades has it: without `orderid` and `market`, and `timestamp` is
        called `createdAt`. The other time is far off here, so that a fill with that one is noticed."""
        trade = {field: value for field, value in row.items() if field not in ("orderid", "market", "timestamp")}
        updated_at = int((NOW + 30 * DAY) * 1e3)
        return {**trade, "totalWithFee": "10.02", "createdAt": row["timestamp"], "updatedAt": updated_at}

    async def _account_trades(self, params):
        self.trade_requests.append(params)
        if self.before_answer is not None:
            meanwhile = self.before_answer(len(self.trade_requests))
            if meanwhile is not None:
                await meanwhile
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
        no_recorder = patch.object(MarketsRecorder, "_shared_instance", None)  # another test can have left one
        no_recorder.start()
        self.addCleanup(no_recorder.stop)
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

    def create_database(self):
        """An empty database in memory, for the tests with the real recorder."""
        engine = create_engine("sqlite:///:memory:")
        HummingbotBase.metadata.create_all(engine)
        self.addCleanup(engine.dispose)
        self.sql = SimpleNamespace(get_new_session=lambda: Session(bind=engine))

    def start_recorder(self):
        self.recorder = MarketsRecorder(
            sql=self.sql, markets=[self.ex], config_file_path="fills.yml", strategy_name="fills",
            market_data_collection=MarketDataCollectionConfigMap(market_data_collection_enabled=False))
        self.recorder.start()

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

    def set_order_status(self, status, executed, client_id="c-1", exchange_id="EX-1", amount="10"):
        answer = {
            "id": exchange_id, "userProvidedId": client_id, "market": {"id": "m-1", "symbol": SYMBOL}, "side": "buy",
            "type": "limit", "price": "10", "quantity": amount, "executedQuantity": executed,
            "remainQuantity": str(Decimal(amount) - Decimal(executed)), "status": status, "isActive": status == "Active",
            "createdAt": int(NOW * 1e3), "updatedAt": int(self.now * 1e3),
        }
        self.exchange.orders[exchange_id] = self.exchange.orders[client_id] = answer

    def answer_the_next_order_request_with_trades(self, *rows):
        """The rows are in the form of /account/trades, and are turned into the one of /getorderwithtrades."""
        self.exchange.next_order_answers.append({**self.exchange.orders["EX-1"], "trades": [
            self.exchange.trade_of_order(row) if isinstance(row, dict) else row for row in rows]})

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

    async def receive(self, *messages, drained=True):
        async def events():
            for message in messages:
                yield message

        with patch.object(self.ex, "_iter_user_event_queue", events):
            await self.ex._user_stream_event_listener()
        if drained:
            await self.let_the_tracker_finish()

    async def answer_the_creation(self, order, exchange_id):
        self.ex._api_post = AsyncMock(return_value={"id": exchange_id, "createdAt": int(self.now * 1e3)})
        await self.ex._place_order_and_process_update(order)
        await self.let_the_tracker_finish()

    async def read_the_trades(self, order, path):
        if path == "bulk":
            self.assertTrue(await self.poll())
        else:
            if order.exchange_order_id not in self.exchange.orders:
                self.set_order_status(
                    "Active", "0", client_id=order.client_order_id, exchange_id=order.exchange_order_id)
            await self.ex._request_order_status(order)

    def report(self, status, executed, trade_id=None, quantity="1", client_id="c-1", exchange_id="EX-1"):
        params = {
            "id": exchange_id, "userProvidedId": client_id, "symbol": SYMBOL, "side": "buy", "status": status,
            "quantity": "10", "price": "10", "executedQuantity": executed,
            "reportType": "cancelled" if status == "Cancelled" else "update", "updatedAt": int(self.now * 1e3),
        }
        if trade_id is not None:
            # `tradeTime` is published, but nobody has seen its form (upgrade/NONKYC_CONTRACT.md). It is not used, and it
            # differs from `updatedAt` here so that a change of that is noticed.
            params.update({"reportType": "trade", "tradeId": trade_id, "tradeQuantity": quantity, "tradePrice": "10",
                           "tradeFee": "0.02", "triggeredBy": "sell", "tradeTime": int((self.now - 3) * 1e3)})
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

    async def test_an_order_does_not_wait_for_the_walk_through_the_account(self):
        # Fourteen trades, and the oldest one fills the first order. The others are open. The walk needs three cycles to
        # get to that trade, but it comes with the order at once, also when the walk fails.
        for bulk_answer in (None, IOError("boom")):
            with self.subTest(bulk_answer=bulk_answer):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                for number in (1, 2, 3):
                    self.track(f"c-{number}", f"EX-{number}", amount="10")
                    self.set_order_status("Active", "0", client_id=f"c-{number}", exchange_id=f"EX-{number}")
                self.set_order_status("Filled", "10")
                self.add_trades(13, prefix="other", order_id="EX-SOMEONE")
                self.exchange.trades.append(self.row("mine", age=30, quantity="10"))
                self.exchange.next_answers.append(bulk_answer)
                with patch.object(CONSTANTS, "ACCOUNT_TRADES_PAGE_LIMIT", 3), \
                        patch.object(CONSTANTS, "ACCOUNT_TRADES_MAX_PAGES_PER_CYCLE", 2):
                    await self.status_cycle()
                    # One request for each order, and none through the trades of the account for a single one.
                    self.assertEqual(2 if bulk_answer is None else 1, len(self.exchange.trade_requests))
                    self.assertEqual(["EX-1", "EX-2", "EX-3"], self.exchange.order_requests)
                    self.assert_recorded_once(["mine"])
                    self.assertEqual(1, len(self.completed.event_log))
                    self.assertEqual(["c-2", "c-3"], list(self.ex.in_flight_orders))

                    # The walk gets to the trade too, and does not record it again.
                    for _ in range(3):
                        self.advance(10)
                        await self.status_cycle()
                self.assertFalse(self.ex._fill_recovery_pending)  # it was complete once
                self.assert_recorded_once(["mine"])
                self.assertEqual(Decimal("10"), self.completed.event_log[0].base_asset_amount)

    async def test_all_trades_of_an_order_come_with_one_request(self):
        # Contract: an order with 47 trades came back with 47, in an order that is not to be relied on.
        self.track(amount="47")
        self.set_order_status("Filled", "47", amount="47")
        trade_ids = self.add_trades(47)
        self.exchange.trades = self.exchange.trades[1::2] + self.exchange.trades[::2]
        self.exchange.next_answers.append(IOError("boom"))
        await self.status_cycle()
        self.assertEqual(["EX-1"], self.exchange.order_requests)
        self.assert_recorded_once(trade_ids)
        self.assertEqual(Decimal("47"), self.completed.event_log[0].base_asset_amount)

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
        self.set_order_status("Active", "2")
        self.answer_the_next_order_request_with_trades(
            self.row("good-1"), None, "text", self.row("bad", quantity="abc"), self.row("good-2"))
        updates = await self.ex._all_trade_updates_for_order(order)
        self.assertEqual(["good-1", "good-2"], [update.trade_id for update in updates])

    async def test_an_answer_about_an_order_that_cannot_be_used(self):
        # One field is missing or has a wrong type. Nothing is booked from the answer, also not its good trade, and the
        # next poll asks again.
        missing = object()
        cases = [(field, value) for field, values in (
            ("id", (missing, None, "", [])),
            ("userProvidedId", (missing, None, "", [], "c-2")),
            ("market", ({"id": "m-2", "symbol": "DASH/USDT"}, missing, None, {}, [], SYMBOL, {"id": "m-1"},
                        {"id": "m-1", "symbol": None}, {"id": "m-1", "symbol": ""}, {"id": "m-1", "symbol": [SYMBOL]},
                        {"symbol": SYMBOL}, {"id": None, "symbol": SYMBOL}, {"id": ["m-1"], "symbol": SYMBOL})),
            ("side", (missing, None, "", 7)),
            ("type", (missing, None, "", 7)),
            ("price", (missing, None, "", "abc", True)),
            ("quantity", (missing, None, "abc", [])),
            ("status", (missing, None, 7, ["Filled"])),
            ("isActive", (missing, None, "false", 0)),
            ("executedQuantity", (missing, None, "", "abc", "NaN", True, [])),
            ("remainQuantity", (missing, None, "abc", {})),
            ("createdAt", (missing, None, "yesterday")),
            ("updatedAt", (missing, None, "never")),
            ("trades", (missing, None, {}, "text")),
        ) for value in values]
        cases += [("whole answer", answer) for answer in ([], "text", 5, {"error": {"code": 500, "message": "error"}})]
        for exchange_id in ("EX-1", NonkycExchange.UNKNOWN_EXCHANGE_ORDER_ID):
            for field, value in cases:
                with self.subTest(exchange_id=exchange_id, field=field, value=value):
                    self.exchange = _FakeNonkyc()
                    self.start_connector()
                    self.ex._set_trading_pair_symbol_map(bidict({SYMBOL: PAIR, "DASH/USDT": "DASH-USDT"}))
                    order = self.track(exchange_id=exchange_id, amount="10")
                    self.set_order_status("Filled", "10")
                    trade = self.row("t-1", quantity="10")
                    self.answer_the_next_order_request_with_trades(trade)
                    if field == "whole answer":
                        self.exchange.next_order_answers[0] = value
                    elif value is missing:
                        del self.exchange.next_order_answers[0][field]
                    else:
                        self.exchange.next_order_answers[0][field] = value

                    await self.status_cycle()
                    self.assertEqual(1, len(self.exchange.order_requests))
                    self.assertEqual([], self.recorded())
                    self.assertEqual(Decimal("0"), order.executed_amount_base)
                    self.assertIn("c-1", self.ex.in_flight_orders)
                    self.assertTrue(order.is_open)

                    self.exchange.trades.append(trade)
                    self.advance(120)
                    self.exchange.next_answers.append(IOError("boom"))  # so the trade can come only with the order
                    await self.status_cycle()
                    self.assert_recorded_once(["t-1"])
                    self.assertEqual("EX-1", order.exchange_order_id)
                    self.assertEqual(1, len(self.completed.event_log))

    async def test_a_market_order_needs_no_price(self):
        for price in (None, "10"):
            with self.subTest(price=price):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                self.track(amount="10")
                self.set_order_status("Filled", "10")
                self.exchange.orders["EX-1"].update({"type": "market", "price": price})
                self.exchange.trades.append(self.row("t-1", quantity="10"))
                self.exchange.next_answers.append(IOError("boom"))  # so the trade can come only with the order
                await self.status_cycle()
                self.assert_recorded_once(["t-1"])
                self.assertEqual(1, len(self.completed.event_log))

    async def test_a_trade_of_an_order_that_cannot_be_used(self):
        # The answer about the order has a good trade too, which is recorded. The other one holds back the end of the
        # order until a later answer has it complete. It makes no difference whether its fee was paid in another asset.
        missing = object()
        cases = [(field, value) for field, values in (
            ("side", (missing, None, "", " ", 7, True, ["buy"])),  # it says who was the taker, with the next one
            ("triggeredBy", (missing, None, "", " ", 7, True, ["sell"])),
            ("price", (missing, None, "abc")),
            ("quantity", (missing, None, "abc")),
            ("fee", (missing, None, "", "abc", True, [])),
            ("totalWithFee", (missing, None, "", "abc", True)),
            ("alternateFeeAsset", (missing, 7, " ")),
            ("alternateFee", (missing, "abc", True, [])),
            ("createdAt", (missing, None, "never")),
            ("updatedAt", (missing, None, "never")),
        ) for value in values]
        for alternate_fee in ({}, {"alternateFeeAsset": "NKC", "alternateFee": "0.5"}):
            for field, value in cases:
                with self.subTest(alternate_fee=alternate_fee, field=field, value=value):
                    self.exchange = _FakeNonkyc()
                    self.start_connector()
                    order = self.track(amount="10")
                    self.set_order_status("Filled", "10")
                    good, complete = self.row("t-1", quantity="4"), self.row("t-2", quantity="6", **alternate_fee)
                    self.answer_the_next_order_request_with_trades(good, complete)
                    bad = self.exchange.next_order_answers[0]["trades"][1]
                    if value is missing:
                        del bad[field]
                    else:
                        bad[field] = value

                    await self.status_cycle()
                    self.assert_recorded_once(["t-1"])
                    self.assertFalse(self.ex._is_trade_processed("t-2"))
                    self.assertTrue(order.is_open)

                    self.exchange.trades += [good, complete]
                    self.advance(120)
                    self.exchange.next_answers.append(IOError("boom"))  # so the trade can come only with the order
                    await self.status_cycle()
                    self.assert_recorded_once(["t-1", "t-2"])
                    self.assertFalse(order.order_fills["t-2"].is_taker)
                    fee, = order.order_fills["t-2"].fee.flat_fees
                    self.assertEqual(("NKC", Decimal("0.5")) if alternate_fee else ("USDT", Decimal("0.02")),
                                     (fee.token, fee.amount))
                    self.assertEqual(1, len(self.completed.event_log))

    async def test_a_time_that_is_too_large_on_a_full_page(self):
        # A JSON number can be larger than any float. Only a full page is searched for the start of the wanted time.
        order = self.track()
        page = [self.row("good-1", age=1), self.row("bad", age=2, timestamp=10 ** 400), self.row("good-2", age=3)]
        self.set_order_status("Active", "2")
        self.answer_the_next_order_request_with_trades(*page)
        updates = await self.ex._all_trade_updates_for_order(order)
        self.assertEqual(["good-1", "good-2"], [update.trade_id for update in updates])

        with patch.object(CONSTANTS, "ACCOUNT_TRADES_PAGE_LIMIT", 3):
            self.exchange.next_answers.append(page)
            self.assertTrue(await self.poll())
        self.assert_recorded_once(["good-1", "good-2"])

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
                    self.set_order_status("Active", "4")
                    self.answer_the_next_order_request_with_trades(self.row("t-2", quantity="100"))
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
        self.set_order_status("Filled", "10")
        self.exchange.trades += [self.row("t-1", age=1, quantity="4"), self.row("t-2", age=2, quantity="6"),
                                 self.row("t-3", age=3, quantity="1")]
        updates = await self.ex._all_trade_updates_for_order(order)
        self.assertEqual(["t-1", "t-2"], [update.trade_id for update in updates])

    async def test_a_fill_of_the_stream_while_the_trades_of_its_order_are_read(self):
        # The answer has six units as eight, which would fit if the four of the stream were not there.
        order = self.track(amount="10")
        self.set_order_status("Active", "4")
        self.exchange.trades += [self.row("t-2", age=1, quantity="8"), self.row("t-1", age=3, quantity="4")]

        async def fill_before_the_answer():
            await self.receive(self.report("Active", "4", trade_id="t-1", quantity="4"))

        self.exchange.before_order_answer = fill_before_the_answer
        await self.ex._request_order_status(order)
        self.assertEqual(1, len(self.exchange.order_requests))
        self.assert_recorded_once(["t-1"])
        self.assertEqual(Decimal("4"), order.executed_amount_base)

        self.exchange.before_order_answer = None
        self.exchange.trades[0]["quantity"] = "6"
        self.set_order_status("Filled", "10")
        self.advance(120)
        await self.status_cycle()
        self.assert_recorded_once(["t-1", "t-2"])
        self.assertEqual(Decimal("10"), self.completed.event_log[0].base_asset_amount)

    async def test_an_id_that_is_neither_text_nor_number(self):
        # Python can turn anything into a text, and the same trade would then count once more under it.
        for path in ("bulk", "order", "stream"):
            for bad_id in ([], ["t-1"], {}, {"id": "t-1"}, True, 1.5, " "):
                with self.subTest(path=path, bad_id=bad_id):
                    self.exchange = _FakeNonkyc()
                    self.start_connector()
                    order = self.track(amount="10")
                    await self.receive(self.report("Active", "4", trade_id="t-1", quantity="4"))
                    if path == "bulk":
                        self.exchange.next_answers.append([self.row(bad_id, quantity="4")])
                        self.assertTrue(await self.poll())
                    elif path == "order":
                        self.set_order_status("Active", "4")
                        self.answer_the_next_order_request_with_trades(self.row(bad_id, quantity="4"))
                        self.assertEqual([], await self.ex._all_trade_updates_for_order(order))
                    else:
                        await self.receive(self.report("Active", "4", trade_id=bad_id, quantity="4"))
                    self.assert_recorded_once(["t-1"])
                    self.assertEqual(Decimal("4"), order.executed_amount_base)

    async def test_an_order_id_that_is_neither_text_nor_number(self):
        self.track()
        self.exchange.next_answers.append([self.row("t-1", order_id=["EX-1"]), self.row("t-2")])
        with self.assertLogs(self.ex.logger(), level="WARNING") as logs:
            self.assertTrue(await self.poll())
        self.assertEqual(1, sum("set aside" in line for line in logs.output))
        self.assert_recorded_once(["t-2"])

    async def test_a_trade_the_order_already_has_is_no_excess(self):
        order = self.track(amount="10")
        self.set_order_status("Filled", "10")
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
        for fee in (None, "", [], {}, False, "missing"):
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

    async def test_a_fee_that_is_not_a_number(self):
        # Python takes an empty list, an empty object and False for nothing, and so for a fee of zero.
        bad_fees = [{"fee": fee} for fee in ([], {}, False, True, None, "", "NaN")]
        bad_fees += [{"alternateFeeAsset": "NKC", "alternateFee": fee} for fee in ([], False, None)]
        bad_fees += [{"alternateFeeAsset": asset, "alternateFee": "0.5"} for asset in ([], {}, False, 0, " ", ["NKC"])]
        for path in ("bulk", "order"):
            for bad_fee in bad_fees:
                with self.subTest(path=path, bad_fee=bad_fee):
                    self.exchange = _FakeNonkyc()
                    self.start_connector()
                    order = self.track(amount="10")
                    self.exchange.trades = [self.row("t-1", **bad_fee)]
                    await self.read_the_trades(order, path)
                    self.assertEqual([], self.recorded())
                    self.assertFalse(self.ex._is_trade_processed("t-1"))

                    self.exchange.trades = [self.row("t-1", fee="0.08")]
                    self.advance(120)
                    await self.read_the_trades(order, path)
                    self.assert_recorded_once(["t-1"])
                    self.assertEqual(Decimal("0.08"), self.filled.event_log[0].trade_fee.flat_fees[0].amount)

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
        self.assertEqual(["EX-1", "EX-2"], self.exchange.order_requests)


class TestWhichOrderIsMeant(_FillRecoveryTestCase):

    UNKNOWN = NonkycExchange.UNKNOWN_EXCHANGE_ORDER_ID

    def assert_report_is_ignored(self, order, exchange_id):
        self.assertEqual([], self.recorded())
        self.assertFalse(self.ex._is_trade_processed("t-1"))
        self.assertEqual(exchange_id, order.exchange_order_id)
        self.assertTrue(self.ex._poll_notifier.is_set())

    async def test_a_trade_report_that_names_two_orders(self):
        for exchange_id in ("EX-1", None, self.UNKNOWN):
            with self.subTest(exchange_id=exchange_id):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                order = self.track(exchange_id=exchange_id, amount="10")
                other = self.track("c-2", "EX-2", amount="10")
                self.assertTrue(await self.poll())
                self.ex._poll_notifier.clear()
                await self.receive(self.report("Active", "4", trade_id="t-1", quantity="4", exchange_id="EX-2"))
                self.assert_report_is_ignored(order, exchange_id)

                self.exchange.trades.append(self.row("t-1", order_id="EX-2", quantity="4"))
                self.advance(120)
                self.assertTrue(await self.poll())
                self.assert_recorded_once(["t-1"])
                self.assertEqual((Decimal("0"), Decimal("4")), (order.executed_amount_base, other.executed_amount_base))

    async def test_other_trade_reports_that_cannot_be_about_the_order(self):
        for case, changes in (("an order that only the recorder knows", {"id": "EX-9"}),
                              ("no exchange order id", {"id": None}),
                              ("another market", {"symbol": "DASH/USDT"})):
            with self.subTest(case=case):
                self.start_connector()
                self.ex._set_trading_pair_symbol_map(bidict({SYMBOL: PAIR, "DASH/USDT": "DASH-USDT"}))
                self.ex.add_exchange_order_ids_from_market_recorder({"EX-9": "c-9"})
                order = self.track(exchange_id=None)
                self.ex._poll_notifier.clear()
                message = self.report("Active", "1", trade_id="t-1")
                message["params"].update(changes)
                await self.receive(message)
                self.assert_report_is_ignored(order, None)

                await self.receive(self.report("Active", "1", trade_id="t-1"))
                self.assert_recorded_once(["t-1"])
                self.assertEqual("EX-1", order.exchange_order_id)

    async def test_a_status_of_another_order_ends_nothing(self):
        for source in ("report", "active orders", "status answer"):
            with self.subTest(source=source):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                order = self.track(amount="10")
                self.assertTrue(await self.poll())
                wrong = self.report("Cancelled", "0", exchange_id="EX-2")
                right = self.report("Cancelled", "0")
                if source == "report":
                    await self.receive(wrong)
                elif source == "active orders":
                    wrong = {"method": "activeOrders", "result": [wrong["params"]]}
                    right = {"method": "activeOrders", "result": [right["params"]]}
                    await self.receive(wrong)
                else:
                    self.set_order_status("Cancelled", "0", client_id="c-2", exchange_id="EX-2")
                    self.exchange.orders["EX-1"] = self.exchange.orders["EX-2"]
                    for _ in range(5):  # more often than the tracker accepts a missing order
                        await self.status_cycle()
                self.assertIn("c-1", self.ex.in_flight_orders)
                self.assertTrue(order.is_open)
                self.assertEqual(0, len(self.cancelled.event_log))

                if source == "status answer":
                    self.set_order_status("Cancelled", "0")
                    await self.status_cycle()
                else:
                    await self.receive(right)
                self.assertEqual(1, len(self.cancelled.event_log))

    async def test_an_unknown_id_is_not_taken_from_another_order(self):
        order = self.track(exchange_id=self.UNKNOWN)
        self.set_order_status("Active", "0", client_id="c-2", exchange_id="EX-2")
        self.exchange.orders["c-1"] = self.exchange.orders["c-2"]
        await self.status_cycle()
        self.assertEqual(self.UNKNOWN, order.exchange_order_id)

        self.set_order_status("Active", "0")
        self.advance(120)
        await self.status_cycle()
        self.assertEqual("EX-1", order.exchange_order_id)
        self.assertEqual(["c-1", "c-1"], self.exchange.order_requests)

    async def test_which_id_an_order_has_after_its_creation(self):
        # A message of the stream can come before the answer to the creation. If they name different ids, nobody can say
        # which one is wrong, and with a wrong one every later message about the order would be ignored. "EX-2" belongs
        # to another order. Not drained: the tracker has not processed the message when the answer comes.
        for first_id, answered_id, expected_id in (
                ("EX-WRONG", "EX-1", self.UNKNOWN), ("EX-1", "EX-WRONG", self.UNKNOWN), ("EX-1", "EX-1", "EX-1"),
                ("EX-1", None, "EX-1"), ("EX-1", "EX-2", "EX-1"), (None, "EX-2", self.UNKNOWN),
                (None, None, self.UNKNOWN), (None, "EX-1", "EX-1")):
            for drained in (True, False):
                with self.subTest(first_id=first_id, answered_id=answered_id, drained=drained):
                    self.start_connector()
                    self.track("c-2", "EX-2")
                    order = self.track(exchange_id=None)
                    if first_id is not None:
                        await self.receive(self.report("Active", "0", exchange_id=first_id), drained=drained)
                    self.assertEqual(first_id, order.exchange_order_id)
                    await self.answer_the_creation(order, answered_id)
                    self.assertEqual(expected_id, order.exchange_order_id)
                    self.assertEqual(OrderState.OPEN, order.current_state)

                    await self.receive(self.report("Active", "1", trade_id="t-1"))
                    self.assert_recorded_once(["t-1"])
                    self.assertEqual("EX-1", order.exchange_order_id)

    async def test_a_wrong_id_in_the_answer_to_the_creation(self):
        order = self.track(exchange_id=None)
        await self.answer_the_creation(order, "EX-WRONG")
        self.assertEqual("EX-WRONG", order.exchange_order_id)

        self.exchange.trades.append(self.row("t-1"))
        self.set_order_status("Active", "1")
        self.ex._poll_notifier.clear()
        await self.receive(self.report("Active", "1", trade_id="t-1"))
        self.assert_report_is_ignored(order, self.UNKNOWN)

        await self.status_cycle()
        self.assertEqual(["c-1"], self.exchange.order_requests)
        self.assertEqual("EX-1", order.exchange_order_id)
        self.assert_recorded_once(["t-1"])

    async def test_a_second_id_for_an_order(self):
        for source in ("report", "active orders", "status answer", "list of orders"):
            with self.subTest(source=source):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                order = self.track(amount="10")
                self.set_order_status("Active", "0")
                self.assertTrue(await self.poll())
                wrong = self.report("Cancelled", "0", exchange_id="EX-WRONG")
                if source == "report":
                    await self.receive(wrong)
                elif source == "active orders":
                    await self.receive({"method": "activeOrders", "result": [wrong["params"]]})
                elif source == "status answer":
                    self.exchange.orders["EX-1"] = wrong["params"]
                    await self.status_cycle()
                else:
                    self.exchange.active_orders = [wrong["params"]]
                    await self.ex._reconcile_active_orders_after_reconnect()
                self.assertEqual(self.UNKNOWN, order.exchange_order_id)
                self.assertTrue(order.is_open)

                self.set_order_status("Active", "0")
                self.advance(120)
                await self.status_cycle()
                self.assertEqual("EX-1", order.exchange_order_id)
                self.assertIn("c-1", self.ex.in_flight_orders)

    async def test_an_id_that_is_put_in_doubt_while_the_trades_of_its_order_are_read(self):
        order = self.track(exchange_id="EX-WRONG", amount="10")
        self.exchange.trades += [self.row("foreign", order_id="EX-WRONG"), self.row("t-1", age=1)]
        self.set_order_status("Active", "1", client_id=None, exchange_id="EX-WRONG")  # placed by hand, so it has none

        async def name_the_right_id():
            await self.receive(self.report("Active", "0"))

        self.exchange.before_order_answer = name_the_right_id
        await self.ex._update_orders_fills([order])
        self.assertEqual(["EX-WRONG"], self.exchange.order_requests)
        self.assertEqual([], self.recorded())
        self.assertEqual(self.UNKNOWN, order.exchange_order_id)

        self.exchange.before_order_answer = None
        self.set_order_status("Active", "1")
        self.advance(120)
        await self.status_cycle()
        self.assert_recorded_once(["t-1"])
        self.assertEqual("EX-1", order.exchange_order_id)


class TestRecordedFills(_FillRecoveryTestCase):
    """With the real recorder and a database in memory. The connector knows a finished order only from there."""

    def start_with_an_empty_database(self):
        self.create_database()
        self.exchange = _FakeNonkyc()
        self.start_connector()
        self.start_recorder()

    async def restart_after_a_finished_order(self, with_watermark):
        """Four fills of an order that has finished are recorded, and one of another order came while the bot was down.
        The saved list has room for two trades, and the recorder hands back only its newest fill."""
        self.start_with_an_empty_database()
        self.track(amount="4")
        self.track("c-2", "EX-2", amount="10")
        await self.receive(self.report("Active", "0"), self.report("Active", "0", client_id="c-2", exchange_id="EX-2"))
        trade_ids = self.add_trades(4)
        self.set_order_status("Filled", "4")
        self.set_order_status("Active", "0", client_id="c-2", exchange_id="EX-2")
        await self.status_cycle()
        self.assert_recorded_once(trade_ids)
        self.assertEqual(["c-2"], list(self.ex.in_flight_orders))

        # The build that runs today saves no watermark. Its list has newer trades by now.
        states = self.ex.tracking_states if with_watermark else {STATE_KEY: ["newer-1", "newer-2"]}
        states.pop("c-2", None)
        self.advance(60)
        self.exchange.trades.append(self.row("late", order_id="EX-2"))
        self.start_connector(states)
        self.start_recorder()
        self.assertEqual({"EX-1": "c-1", "EX-2": "c-2"}, self.ex._exchange_order_ids)
        self.assertEqual(1, len(self.ex._current_trade_fills))

    def setUp(self):
        super().setUp()
        get_trades = MarketsRecorder.get_trades_for_config
        for bound in (patch.object(NonkycExchange, "_PROCESSED_TRADE_IDS_MAX", 2),
                      patch.object(MarketsRecorder, "get_trades_for_config",
                                   lambda recorder, path, number_of_rows: get_trades(recorder, path, 1))):
            bound.start()
            self.addCleanup(bound.stop)

    def count_recorded_fills(self):
        with self.sql.get_new_session() as session:
            return session.query(TradeFill).count()

    async def test_a_recorded_fill_is_not_reported_again_after_a_restart(self):
        for with_watermark in (False, True):
            with self.subTest(with_watermark=with_watermark):
                await self.restart_after_a_finished_order(with_watermark)
                for _ in range(2):
                    self.assertTrue(await self.poll())
                    self.assert_recorded_once(["late"])
                    self.advance(120)
                self.assertEqual(5, self.count_recorded_fills())

    async def test_a_database_that_does_not_answer(self):
        # Nobody can say then whether the fill is recorded. It is neither reported on suspicion nor given up.
        await self.restart_after_a_finished_order(with_watermark=False)
        locked = OperationalError("SELECT", {}, Exception("database is locked"))
        with patch.object(self.sql, "get_new_session", side_effect=locked):
            self.assertFalse(await self.poll())
        self.assertEqual([], self.recorded())
        self.assertEqual(0, self.ex._last_trades_poll_nonkyc_timestamp)

        self.advance(2 * OVERLAP)
        self.assertTrue(await self.poll())
        self.assert_recorded_once(["late"])
        self.assertEqual(5, self.count_recorded_fills())

    async def test_a_trade_that_is_recorded_for_another_order(self):
        # After the restart only the database knows that the first order has this trade.
        await self.restart_after_a_finished_order(with_watermark=False)
        handed_back = [fill.exchange_trade_id for fill in self.ex._current_trade_fills]
        late_trade = self.exchange.trades[-1]
        late_trade["id"] = next(trade_id for trade_id in ("t-0", "t-1") if trade_id not in handed_back)
        self.assertTrue(await self.poll())
        self.assertEqual([], self.recorded())
        self.assertEqual(4, self.count_recorded_fills())

        late_trade["id"] = "late"
        self.advance(120)
        self.assertTrue(await self.poll())
        self.assert_recorded_once(["late"])
        self.assertEqual(5, self.count_recorded_fills())

    async def test_a_number_that_the_database_cannot_hold(self):
        # The order would have the fill, and the database would never get it.
        for path in ("bulk", "order", "stream"):
            for field, report_field, value in (("price", "tradePrice", "10000000000000"),
                                               ("timestamp", "updatedAt", 10 ** 19)):
                with self.subTest(path=path, field=field):
                    self.start_with_an_empty_database()
                    order = self.track(amount="10")
                    await self.receive(self.report("Active", "0"))
                    if path == "stream":
                        message = self.report("Active", "1", trade_id="t-1")
                        message["params"][report_field] = value
                        await self.receive(message)
                    else:
                        self.exchange.trades = [self.row("t-1", **{field: value})]
                        await self.read_the_trades(order, path)
                    self.assertEqual([], self.recorded())
                    self.assertEqual(Decimal("0"), order.executed_amount_base)

                    self.exchange.trades = [self.row("t-1")]
                    self.advance(120)
                    self.assertTrue(await self.poll())
                    self.assert_recorded_once(["t-1"])
                    with self.sql.get_new_session() as session:
                        fill = session.query(TradeFill).one()
                        self.assertEqual(("c-1", Decimal("10")), (fill.order_id, fill.price))
                        self.assertAlmostEqual(
                            self.exchange.trades[0]["timestamp"], fill.exchange_timestamp_ms, delta=1)

    async def test_an_id_that_was_put_in_doubt(self):
        # The recorder has told the connector about the order with the wrong id. Later nobody else knows the order.
        self.start_with_an_empty_database()
        order = self.track(exchange_id=None, amount="4")
        await self.receive(self.report("Active", "0", exchange_id="EX-WRONG"))
        self.assertEqual({"EX-WRONG": "c-1"}, self.ex._exchange_order_ids)
        await self.answer_the_creation(order, "EX-1")
        await self.receive(self.report("Active", "1", trade_id="t-1"), self.report("Cancelled", "1"))
        self.assertEqual({}, self.ex.in_flight_orders)
        self.ex._order_tracker._cached_orders.clear()

        self.exchange.trades += [self.row("foreign", order_id="EX-WRONG"), self.row("t-1"), self.row("late")]
        self.assertTrue(await self.poll())
        self.assert_recorded_once(["t-1", "late"])
        self.assertEqual(["c-1", "c-1"], [event.order_id for event in self.filled.event_log])
        self.assertEqual(2, self.count_recorded_fills())


class TestDuplicates(_FillRecoveryTestCase):

    async def test_a_trade_that_another_order_has_already(self):
        # The tracker compares a trade only with the fills of its own order. Either the list of processed trades knows
        # the trade, or an order that is still tracked has it: the list has an end, and the tracker forgets.
        for first_path in ("order", "stream"):
            for path in ("bulk", "order", "stream"):
                for known_from in ("list", "tracker"):
                    with self.subTest(first_path=first_path, path=path, known_from=known_from):
                        self.exchange = _FakeNonkyc()
                        self.start_connector()
                        first = self.track(amount="4")
                        second = self.track("c-2", "EX-2", amount="10")
                        if first_path == "stream":
                            await self.receive(self.report("Active", "4", trade_id="t-1", quantity="4"))
                        else:
                            self.exchange.trades = [self.row("t-1", quantity="4")]
                            await self.read_the_trades(first, "order")
                        self.assertEqual(Decimal("4"), first.executed_amount_base)
                        if known_from == "list":
                            self.ex.stop_tracking_order("c-1")
                            self.ex._order_tracker._cached_orders.clear()
                        else:
                            self.ex._processed_trade_ids.clear()

                        if path == "stream":
                            await self.receive(self.report(
                                "Active", "4", trade_id="t-1", quantity="4", client_id="c-2", exchange_id="EX-2"))
                        else:
                            self.exchange.trades = [self.row("t-1", order_id="EX-2", quantity="4")]
                            await self.read_the_trades(second, path)
                        self.assert_recorded_once(["t-1"])
                        self.assertEqual(Decimal("0"), second.executed_amount_base)

                        self.exchange.trades = [self.row("t-2", order_id="EX-2", quantity="4")]
                        self.advance(120)
                        self.assertTrue(await self.poll())
                        self.assert_recorded_once(["t-1", "t-2"])
                        self.assertEqual(Decimal("4"), second.executed_amount_base)

    async def test_the_same_trades_delivered_again(self):
        order = self.track()
        self.set_order_status("Active", "3")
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
        # The bulk request fails, so the status poll finds the fill and the order finishes. The tracker has forgotten
        # the order when the next bulk poll reads the trade.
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

    async def test_an_id_that_is_put_in_doubt_while_paging(self):
        # The trade is older than the overlap, so only the watermark brings it back.
        order = self.track()
        self.advance(DAY)
        self.exchange.trades.append(self.row("old", age=DAY / 2))

        async def name_another_id(request_number):
            if request_number == 1:
                await self.receive(self.report("Active", "1", exchange_id="EX-WRONG"))

        self.exchange.before_answer = name_another_id
        self.assertTrue(await self.poll())
        self.assertEqual([], self.recorded())
        self.assertEqual(NonkycExchange.UNKNOWN_EXCHANGE_ORDER_ID, order.exchange_order_id)

        await self.receive(self.report("Active", "1"))
        self.assertEqual("EX-1", order.exchange_order_id)
        self.advance(120)
        self.assertTrue(await self.poll())
        self.assert_recorded_once(["old"])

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
        self.exchange.before_order_answer = lambda: self.exchange.trades.append(self.row("t-1", quantity="10"))
        self.set_order_status("Filled", "10")
        await self.status_cycle()
        self.assertEqual((1, 1), (len(self.exchange.trade_requests), len(self.exchange.order_requests)))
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

        # Later than the overlap: the order comes with all its trades, however old they are.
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
        # It says nothing about fills, so the order is asked for before it is finished.
        self.ex._api_post = AsyncMock(return_value={"success": True, "id": "EX-1"})
        order = self.track(amount="10")
        self.set_order_status("Cancelled", "2")
        self.assertIsNone(await self.ex._execute_cancel(PAIR, "c-1"))
        await self.let_the_tracker_finish()
        self.assert_open(order)

        self.exchange.trades.append(self.row("t-1", quantity="2"))
        self.assertEqual("c-1", await self.ex._execute_cancel(PAIR, "c-1"))
        await self.let_the_tracker_finish()
        self.assert_recorded_once(["t-1"])
        self.assertEqual(1, len(self.cancelled.event_log))

    async def test_an_order_that_is_not_cancelled_after_its_cancel(self):
        # It has filled before the cancel arrived, or the exchange still lists it as active for a moment.
        self.ex._api_post = AsyncMock(return_value={"success": True, "id": "EX-1"})
        order = self.track(amount="10")
        self.set_order_status("Active", "0")
        self.ex._poll_notifier.clear()
        self.assertIsNone(await self.ex._execute_cancel(PAIR, "c-1"))
        await self.let_the_tracker_finish()
        self.assert_open(order)
        self.assertTrue(self.ex._poll_notifier.is_set())

        self.exchange.trades.append(self.row("t-1", quantity="10"))
        self.set_order_status("Filled", "10")
        self.assertIsNone(await self.ex._execute_cancel(PAIR, "c-1"))
        await self.let_the_tracker_finish()
        self.assert_recorded_once(["t-1"])
        self.assertEqual((1, 0), (len(self.completed.event_log), len(self.cancelled.event_log)))
        self.assertTrue(order.is_filled)

    async def test_an_end_that_does_not_repeat_what_was_executed(self):
        # The trade report of two units is lost. The next one says that three were executed, and what ends the order
        # does not say how much.
        for ending in ("answer to a cancel", "stream"):
            with self.subTest(ending=ending):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                self.ex._api_post = AsyncMock(return_value={"success": True, "id": "EX-1"})
                self.set_order_status("Cancelled", "3")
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

    async def acknowledge_the_subscription(self, *orders):
        async def messages():
            yield SimpleNamespace(
                data={"id": 7, "jsonrpc": "2.0", "method": "subscribeReports", "result": list(orders)})

        data_source = self.ex._create_user_stream_data_source()
        await data_source._wait_for_subscribe_reports_ack(SimpleNamespace(iter_messages=messages), 7)

    async def assert_the_end_waits_for_the_fills(self, order, recorded):
        """Three units were executed. The report that ends the order does not say so, and at first the order cannot be
        read."""
        last_report = self.report("Cancelled", None)
        del last_report["params"]["executedQuantity"]
        await self.receive(last_report)
        self.assert_open(order)

        self.ex._api_post = AsyncMock(return_value={"success": True, "id": "EX-1"})
        self.set_order_status("Cancelled", "3")
        self.exchange.next_order_answers.append(IOError("boom"))
        self.assertIsNone(await self.ex._execute_cancel(PAIR, "c-1"))
        await self.let_the_tracker_finish()
        self.assert_open(order)

        self.assertEqual("c-1", await self.ex._execute_cancel(PAIR, "c-1"))
        await self.let_the_tracker_finish()
        self.assert_recorded_once(recorded)
        self.assertEqual(Decimal("3"), order.executed_amount_base)
        self.assertEqual(1, len(self.cancelled.event_log))

    async def test_a_list_of_orders_that_shows_missing_fills(self):
        # Two units are executed while the bot is down. The first to say so is a list of the open orders.
        for source in ("subscription", "reconnect", "cancel all"):
            with self.subTest(source=source):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                self.track(amount="10")
                await self.receive(self.report("Active", "1", trade_id="t-1"))
                self.exchange.trades += [self.row("t-1"), self.row("t-2", quantity="2")]
                self.start_connector(self.ex.tracking_states)
                order = self.ex.in_flight_orders["c-1"]
                self.assertEqual(Decimal("1"), order.executed_amount_base)

                listed = self.report("Active", "3")["params"]
                self.exchange.active_orders = [listed]
                if source == "subscription":
                    await self.acknowledge_the_subscription(
                        "text", self.report("Active", "9", client_id="c-9", exchange_id="EX-9")["params"], listed)
                elif source == "reconnect":
                    await self.ex._reconcile_active_orders_after_reconnect()
                else:
                    self.ex._cancel_exchange_orphans = True
                    self.ex._api_post = AsyncMock(return_value=[])
                    await self.ex.cancel_all(timeout_seconds=10)
                await self.assert_the_end_waits_for_the_fills(order, recorded=["t-2"])

    async def test_other_answers_that_show_missing_fills(self):
        for source in ("creation", "status by client id"):
            with self.subTest(source=source):
                self.exchange = _FakeNonkyc()
                self.start_connector()
                if source == "creation":
                    order = self.track(exchange_id=None, amount="10")
                    self.ex._api_post = AsyncMock(
                        return_value={"id": "EX-1", "createdAt": int(self.now * 1e3), "executedQuantity": "3"})
                    await self.ex._place_order_and_process_update(order)
                    await self.let_the_tracker_finish()
                else:
                    order = self.track(exchange_id=NonkycExchange.UNKNOWN_EXCHANGE_ORDER_ID, amount="10")
                    self.set_order_status("Active", "3")
                    await self.status_cycle()
                self.assertEqual("EX-1", order.exchange_order_id)
                self.exchange.trades.append(self.row("t-1", quantity="3"))  # it is listed late
                await self.assert_the_end_waits_for_the_fills(order, recorded=["t-1"])

    async def test_a_reported_quantity_above_the_order_is_not_remembered(self):
        self.ex._api_post = AsyncMock(return_value={"success": True, "id": "EX-1"})
        self.track(amount="10")
        self.set_order_status("Cancelled", "0")
        await self.receive(self.report("Active", "1000"))
        self.assertEqual("c-1", await self.ex._execute_cancel(PAIR, "c-1"))

    async def test_a_cancel_asks_for_its_order_once(self):
        self.ex._api_post = AsyncMock(return_value={"success": True, "id": "EX-1"})
        self.track()
        self.set_order_status("Cancelled", "0")
        self.assertEqual("c-1", await self.ex._execute_cancel(PAIR, "c-1"))
        self.assertEqual(1, self.ex._api_post.await_count)
        self.assertEqual((["EX-1"], []), (self.exchange.order_requests, self.exchange.trade_requests))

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
                self.set_order_status("Filled", "9", amount="9.5")
                self.exchange.orders["EX-1"]["executedQuantity"] = executed
                await self.status_cycle()
                self.assertEqual(finishes, "c-1" not in self.ex.in_flight_orders)
